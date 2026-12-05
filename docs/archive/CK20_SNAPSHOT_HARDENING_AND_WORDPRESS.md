# CK20 — Production Hardening: Engine-Level Multi-Chunk Request Snapshot v2, ASan+UBSan+`ZEND_DEBUG`, WordPress 7.1.5 & Nginx `c=16` Chaos

**Kết luận ngắn gọn (PRODUCTION-HARDENED GO):** Nâng cấp thành công PoC CK19 lên **Engine-Level Pre-Booted Request Snapshot v2** trên **PHP 8.4.28 FPM** ([php84_ck20_snapshot_v2.patch](../ck20/php84_ck20_snapshot_v2.patch), `44,6 KB`) với đầy đủ các cổng chất lượng production:
1. **INI directive chuẩn `opcache.snapshot_boot`** (`PHP_INI_SYSTEM`, mặc định `""`, hỗ trợ `php.ini` lẫn `php_admin_value[opcache.snapshot_boot]` từng pool FPM, hiển thị trong `opcache_get_configuration()['directives']['opcache.snapshot_boot']`, chặn `ini_set()`).
2. **Hỗ trợ Multi-Chunk (`1..16` chunks = tới `32 MiB` pre-boot heap)** với cơ chế **Pinned Snapshot Chunks** trong `zend_mm_free_pages_ex()` và `zend_mm_gc()` (zero pointer relocation, miễn nhiễm ngay cả khi request chạy `unset()` + `gc_mem_caches()` làm trống toàn bộ chunk phụ).
3. **Vá dứt điểm race-condition `opcache_reset()` đa-worker (`c=16`)**: phát hiện và sửa triệt để 2 lỗi đồng thời lúc chaos (lưu sạch `EG(modified_ini_directives) == NULL` trước khi chụp & sau invalidation; sao lưu bảng internal post-MINIT để hoàn nguyên `EG(class_table)` / `function_table` / `zend_constants` mà không bao giờ đọc vào vùng OPcache SHM đã bị worker khác xóa).
4. **Kiểm chứng toàn diện 5/5 Suites PASS (0 lỗi, 0 leak, 0 sanitizer error)**:
   - **Suite A (INI + Multi-Chunk Adversarial)**: 3 chunks (`5,8 MiB`), 20 vòng `unset()` + `gc_mem_caches()` + `opcache_reset()` → **PASS** (`20,0 µs` restore trên Release).
   - **Suite B (`--enable-debug` + AddressSanitizer + UndefinedBehaviorSanitizer)** trên `zend_mm_heap` thật (`USE_ZEND_ALLOC=1`): **0 lỗi ASan, 0 lỗi UBSan, 0 `ZEND_ASSERT` fail** trên cả **Laravel 12** (`872 KiB`, 1 chunk, 40 mixed reqs + 401), **Symfony 7.4** (`560 KiB`, 1 chunk, 40 mixed reqs + Security 200/401), **WordPress 7.1.5** (**3 chunks / `5.800 KiB` / `1.230` objects**, 30 reqs), và bài test phá hoại Multi-Chunk!
   - **Suite C (PHPT Regression)**: **`1.695 / 1.695 PASS, 0 FAILED`** (`ext/opcache/tests` + `ext/spl/tests` với `opcache.autobind=1`).
   - **Suite D (WordPress 7.1.5 Multi-Chunk — Hệ sinh thái thứ 3)**: Stress 200 req **0 lỗi, FD `6 → 6`, RSS phẳng (`81.516 → 81.688 KiB`), `avg_restore = 31,1 µs`**. Benchmark 3-way 4-worker: thắng **24/24 vòng** trước cả Stock lẫn Auto-Bind v4 (**1,13×–1,27× RPS**, REST API **`121,5 → 154,0 RPS`, p50 −22,3%, cắt `48,9–50,9 triệu` HW instructions/req**).
   - **Suite E (Nginx 1.30.7 thật + `c=16` Chaos `opcache_reset()` — 3 lần reset giữa luồng mỗi app)**: **Laravel 12 (`800` reqs)**, **Symfony 7.4 (`800` reqs)** và **WordPress 7.1.5 (`480` reqs)** đều đạt **`0` lỗi HTTP, `4/4` PID worker nguyên vẹn, `4/4` lần chụp lại snapshot sạch**!

---

## 1. Các nâng cấp kiến trúc trong CK20 Snapshot v2

### 1.1 First-Class `opcache.snapshot_boot` (`PHP_INI_SYSTEM`)
- Đăng ký trong `ext/opcache/ZendAccelerator.h` + `zend_accelerator_module.c` (`STD_PHP_INI_ENTRY("opcache.snapshot_boot", "", PHP_INI_SYSTEM, ...)`), hiển thị qua `opcache_get_configuration()['directives']['opcache.snapshot_boot']`.
- Cấu hình gọn 1 dòng trong `php.ini` hoặc per-pool trong `php-fpm.conf`:
  ```ini
  php_admin_value[opcache.autobind] = 1
  php_admin_value[opcache.snapshot_boot] = /path/to/app_boot.php
  ```
- Hoàn toàn không thể bị ghi đè bởi code userland (`ini_set('opcache.snapshot_boot', ...)` trả `false`), giữ tương thích ngược với biến môi trường `PAB_SNAPSHOT_BOOT` nếu INI để trống.

### 1.2 Multi-Chunk Snapshot (`1..16` chunks = tới `32 MiB`) + Pinned Chunks
- Trong CK19 PoC, snapshot bị giới hạn ở 1 `main_chunk` (`2 MiB`). Khi thử trên **WordPress 7.1.5** (`527` file, `520` class, `3.351` hàm, `1.230` object), heap sau `wp-load.php` chiếm **`~4,84 MiB` trải trên `3` `zend_mm_chunk`s** (và tới `5,8 MiB` dưới `--enable-debug`).
- Giải pháp trong `Zend/zend_alloc.c`:
  - Duyệt vòng tròn `main_chunk → next` và chụp trang 0 + mọi trang 4 KiB có bit bật trong `free_map` của **tất cả** `1..16` chunk.
  - **Pinned-Chunk Guard**: Khi `chunks_count > 1`, lưu địa chỉ ảo của các chunk thuộc snapshot vào mảng nhỏ `g_ck20_pinned_chunks[16]` và thêm kiểm tra inline `!zend_mm_is_pinned_snap_chunk(chunk)` tại 2 điểm duy nhất có thể xóa chunk (`zend_mm_free_pages_ex` và `zend_mm_gc`). Khi `chunks_count == 1` hoặc tắt snapshot, `g_ck20_pinned_chunks_count == 0` nên chi phí nhánh gần bằng 0.
  - Nhờ giữ cố định địa chỉ ảo của tất cả các chunk thuộc snapshot (và chỉ `munmap` các chunk phát sinh *sau* snapshot lúc teardown), toàn bộ con trỏ chéo giữa các chunk giữ nguyên hợp lệ mà **không cần bất kỳ pointer relocation nào**.

### 1.3 Sửa dứt điểm lỗi đồng thời `opcache_reset()` đa-worker (`c=16`)
Khi đưa lên Nginx 1.30.7 chạy `c=16` trên 4 worker và bắn `opcache_reset()` giữa luồng, kiểm thử chaos + ASan stacktrace phát hiện **2 nguyên nhân gốc**:
1. **`EG(modified_ini_directives)` dangling sau invalidation**: Khi `laravel_boot.php` gọi `error_reporting(...)` / `ini_set(...)`, `EG(modified_ini_directives)` khác `NULL` bị chụp vào snapshot; sau `opcache_reset()` + `shutdown_memory_manager(1, 0)`, con trỏ này vẫn trỏ vào vùng heap đã xóa → toán tử `@` (`ZEND_BEGIN_SILENCE`) đầu tiên ở Pass 1 re-capture lập tức crash trong `zend_hash_add_ptr()`. **Fix**: gọi `zend_ini_deactivate()` + đặt `EG(modified_ini_directives) = NULL; EG(error_reporting_ini_entry) = NULL;` **trước** khi chụp snapshot và ngay lúc invalidate.
2. **Đọc vào OPcache SHM đã bị worker khác xóa khi `opcache_reset()` đồng thời**: Dưới `c=16`, worker #1 thực hiện SHM restart trước khi worker #2/#3/#4 kịp hủy snapshot, khiến các bucket user trong `EG(class_table)` / `function_table` / `zend_constants` trỏ vào SHM đã bị ghi đè. **Fix**: chụp sẵn 1 lần bản sao persistent của 3 bảng internal sạch ngay sau `php_request_startup()` đầu tiên (`ck20_save_internal_base_tables_once`); lúc invalidate, reset header bảng và nạp lại đúng các mục internal từ bản sao persistent **mà không bao giờ dereference bất kỳ con trỏ SHM nào**.

---

## 2. Kết quả Kiểm chứng Suites A, B, C & E

### Suites A, B, C — INI, Multi-Chunk, ASan+UBSan+`ZEND_DEBUG`, PHPT

| Suite / Bài test | Cấu hình | Kết quả | Telemetry / Chi tiết |
|---|---|---|---|
| **Suite A (Release)** | `opcache.snapshot_boot` INI + 3 chunks (`5,77 MiB`) + 20 vòng `unset()` + `gc_mem_caches()` + `opcache_reset()` | **PASS (0 errs)** | `snap_chunks=3, snap_pages=1443 (5772 KiB), captures=2, avg_restore=20,0 µs`, `ini_set()` bị chặn |
| **Suite B — Adversarial (ASan+UBSan+`ZEND_DEBUG`)** | Same Multi-Chunk adversarial trên build `--enable-debug -fsanitize=address,undefined` (`USE_ZEND_ALLOC=1`) | **PASS (0 errs)** | `snap_chunks=3, snap_pages=1453 (5812 KiB), captures=2`, 0 ASan/UBSan/Assert |
| **Suite B — Laravel 12 (ASan+UBSan+`ZEND_DEBUG`)** | 40 mixed requests (MariaDB + Redis `phpredis` debug + Auth 401 isolation) | **PASS (0 errs)** | `snap_chunks=1, snap_kib=872`, 0 ASan/UBSan/Assert |
| **Suite B — Symfony 7.4 (ASan+UBSan+`ZEND_DEBUG`)** | 40 mixed requests (MariaDB + Twig + CommonMark + Security 200/401) | **PASS (0 errs)** | `snap_chunks=1, snap_kib=560`, 0 ASan/UBSan/Assert |
| **Suite B — WordPress 7.1.5 (ASan+UBSan+`ZEND_DEBUG`)** | 30 requests (Home, Single Post, Search, REST JSON) — **Multi-Chunk 3 chunks** | **PASS (0 errs)** | `snap_chunks=3, snap_pages=1450 (5800 KiB), obj_top=1230`, 0 ASan/UBSan/Assert |
| **Suite C — PHPT Regression** | `ext/opcache/tests` + `ext/spl/tests` với `opcache.autobind=1` | **PASS (0 fail)** | **`1.695 PASSED, 0 FAILED, 34 SKIPPED`** (khớp 100% v4 & Stock) |

### Suite E — Nginx 1.30.7 thật (`127.0.0.1:18080`, 4 workers) + `c=16` Live `opcache_reset()` Chaos

| Ứng dụng | Tải & Chaos | Lỗi HTTP | PID 4 workers | Captures | Telemetry worker |
|---|---|---:|---|---:|---|
| **Laravel 12** | `800` reqs @ `c=16`, **3/3 `opcache_reset()` giữa luồng** | **0** | **4/4 nguyên vẹn** | 4 | `avg_restore=25,2 µs`, `post_objs_freed=4.778` |
| **Symfony 7.4** | `800` reqs @ `c=16`, **3/3 `opcache_reset()` giữa luồng** | **0** | **4/4 nguyên vẹn** | 4 | `avg_restore=22,8 µs`, `post_objs_freed=22.470` |
| **WordPress 7.1.5** | `480` reqs @ `c=16`, **3/3 `opcache_reset()` giữa luồng** | **0** | **4/4 nguyên vẹn** | 4 | `snap_chunks=3 (4.860 KiB)`, `avg_restore=31,0 µs` |

---

## 3. Suite D — WordPress 7.1.5 (Multi-Chunk, Hệ sinh thái thứ 3 độc lập)

- **Thiết lập Lab C**: WordPress **7.1.5** chính thức (`527` file PHP, `520` class, `3.351` user functions, theme chuẩn `twentytwentyfive`, **250 bài viết + 10 chuyên mục + 150 bình luận**, dùng plugin chính thức `sqlite-database-integration`, **không sửa 1 dòng core WordPress**).
- `wp_boot.php` chỉ gọi `require 'wp-load.php'` rồi `$wpdb->close(); $wpdb->dbh = null; $wpdb->result = null;` để đóng duy nhất 1 handle DB trước snapshot (còn lại `972` object thuần PHP / `Closure` / `stdClass`, **0** object C không an toàn); `wp_entry.php` gọi `$wpdb->db_connect(); wp(); require_once ABSPATH . WPINC . '/template-loader.php';`.
- **Single-worker 200-req stress**: **0 lỗi**, **FD `6 → 6`** (0 leak), **RSS `81.516 → 81.688 KiB`** (phẳng), **`snap_chunks=3`, `snap_pages=1.220` (`4.880 KiB`), `avg_restore_us=31,1 µs`**.

### Benchmark 3-Way 4-Worker WordPress 7.1.5 (CPX42, 4 vòng xen kẽ, Tracing JIT ON, 24/24 vòng thắng, 0 lỗi)

> Telemetry worker trong benchmark: `restores=960`, `snap_chunks=3`, `snap_pages=1.211 (4.844 KiB)`, **`avg_restore_us=33,7 µs`**, `obj_top=1.230`.

| Kịch bản WordPress 7.1.5 | Stock RPS | Auto-Bind v4 RPS | **CK20 SNAP RPS** | **Speedup vs Stock (Wins)** | p50 (ms) Stock → SNAP | FPM CPU (ms) Stock → SNAP | HW INS (M) Stock → SNAP (Cắt giảm) | PSS (MiB) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `wp_rest_c4` (`/wp-json/wp/v2/posts`) | 121,5 | 120,3 | **154,0** | **1,27×** (4/4) | 31,89 → **24,77** (**−22,3%**) | 32,41 → **25,61** (**−21,0%**) | 194,47 → **143,55** (**−26,2%**, `−50,9M`) | 23,37 → 28,39 (`+5,02`) |
| `wp_mixed_c16` (bão hòa) | 78,7 | 80,1 | **94,3** | **1,20×** (4/4) | 200,22 → **168,84** (**−15,7%**) | 49,81 → **41,91** (**−15,9%**) | 274,02 → **224,47** (**−18,1%**, `−49,5M`) | 23,31 → 28,48 (`+5,17`) |
| `wp_mixed_c4` | 79,5 | 80,4 | **94,1** | **1,18×** (4/4) | 51,17 → **44,03** (**−14,0%**) | 49,12 → **41,95** (**−14,6%**) | 274,02 → **224,48** (**−18,1%**, `−49,5M`) | 23,46 → 28,45 (`+4,98`) |
| `wp_search_c4` | 64,7 | 67,1 | **76,2** | **1,18×** (4/4) | 59,04 → **50,33** (**−14,8%**) | 59,71 → **51,38** (**−14,0%**) | 325,17 → **275,80** (**−15,2%**, `−49,4M`) | 25,02 → 28,39 (`+3,36`) |
| `wp_home_c4` | 73,1 | 74,3 | **85,5** | **1,17×** (4/4) | 52,36 → **44,83** (**−14,4%**) | 53,04 → **45,69** (**−13,9%**) | 286,21 → **236,69** (**−17,3%**, `−49,5M`) | 24,12 → 27,51 (`+3,39`) |
| `wp_post_c4` | 74,8 | 73,8 | **84,3** | **1,13×** (4/4) | 51,44 → **45,77** (**−11,0%**) | 52,31 → **46,69** (**−10,8%**) | 293,80 → **244,94** (**−16,6%**, `−48,9M`) | 24,92 → 28,34 (`+3,41`) |

**Nhận xét kỹ thuật trung thực về WordPress**:
- Trong khi Auto-Bind v4 gần như trung tính trên WordPress (`~1,00×` vì WordPress không dùng Composer PSR-4), **CK20 Multi-Chunk Snapshot cắt đều đặn `48,9–50,9 triệu` HW instructions mỗi request** (toàn bộ `wp-load.php` gồm `527` file và `3.351` hàm!) và giữ **100% cách ly globals WordPress** (`$wp_query`, `$post`, `$wp_filter`, `$wp_object_cache`) — điều mà worker mode PHP userland (Octane / FrankenPHP worker) không làm được trên WordPress chuẩn.
- Lưu ý minh bạch: trong Lab C này, plugin `sqlite-database-integration` phải dịch SQL MySQL→SQLite bằng PHP userland (tốn thêm ~100M+ INS/req) cùng block theme `twentytwentyfive`, nên mẫu số lớn (`194M–325M INS`); trên WordPress chạy MariaDB native (không tốn PHP SQL parser), tỷ trọng `~50M INS` của `wp-load.php` sẽ còn cao hơn đáng kể (đặc biệt trên REST API / WooCommerce API).

---

## 4. Artifacts CK20

- Patch Production-Hardened v2 trên PHP 8.4.28: [php84_ck20_snapshot_v2.patch](../ck20/php84_ck20_snapshot_v2.patch) (`44,6 KB`)
- Script build Release + ASan/UBSan/`ZEND_DEBUG`: [build_php84_snap_v2.py](../ck20/build_php84_snap_v2.py)
- Script dựng Lab C WordPress 7.1.5: [setup_lab_c_wordpress.py](../ck20/setup_lab_c_wordpress.py)
- Suite kiểm chứng & benchmark CK20 (Suites A–E): [verify_and_bench_ck20.py](../ck20/verify_and_bench_ck20.py)
- Dữ liệu JSON đầy đủ toàn bộ 5 Suites: [ck20_hardening_results.json](../ck20/ck20_hardening_results.json)
