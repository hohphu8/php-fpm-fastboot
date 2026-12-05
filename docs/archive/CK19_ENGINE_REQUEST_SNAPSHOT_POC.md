# CK19 — Engine-Level Pre-Booted Request Snapshot PoC (PHP 8.4.28 FPM)

**Kết luận ngắn gọn (GO — Đột phá kiến trúc mới):** Đã thiết kế, triển khai và kiểm chứng thành công PoC **Engine-Level Pre-Booted Request Snapshot** trên **PHP 8.4.28 FPM** (`ck19/php84_ck19_snapshot_poc.patch`, built trên nền Auto-Bind v4, kích hoạt độc lập bằng `PAB_SNAPSHOT_BOOT`). Cơ chế này boot ứng dụng PHP **1 lần duy nhất mỗi worker**, chụp ảnh trạng thái sạch của **Zend Memory Manager (`zend_mm_heap`, theo từng trang 4 KiB trong `main_chunk`) + `CG(map_ptr)` + `EG`/`CG`/`SCNG`/`SPL` + bảng ánh xạ `(key → zend_class_entry*)`**, và khôi phục nguyên địa chỉ trong **16,7–18,6 µs** ở pha sau-phản-hồi (*Post-Response Restore*) — đạt **100% cách ly từng request như PHP-FPM chuẩn** (kể cả biến static, global, object bị biến đổi, `ini_set()`, superglobals), **0 leak FD**, **0 tăng trưởng RSS** và **không dính rò rỉ state kiểu Swoole/Octane**.

Trên **Hetzner CPX42** (AMD EPYC-Genoa, 4 FPM workers ghim core `2,3,4,5`, MariaDB + Redis thật, Composer đã tối ưu tối đa `--no-dev -o -a`, Tracing JIT ON, 4 vòng xen kẽ cân bằng):
- **Lab A — Laravel 12 REST API (45,5k rows MariaDB + Redis + Auth + Eloquent + Validation)**:
  - **API Redis-cached (`c=4`)**: **`1.906,8 RPS`** vs Stock `960,0` (**1,99× vs Stock**, **1,88× vs Auto-Bind v4**), **p50 giảm −50,3%** (`3,91 → 1,95 ms`), **FPM CPU giảm −54,7%** (`3,61 → 1,64 ms`), **HW INS giảm −67,6%** (`13,91M → 4,51M`).
  - **Mixed API (`c=4` & bão hòa `c=16`)**: **1,54× / 1,52× RPS** (`620,7 → 953,8` và `674,1 → 1.024,0 RPS`), **p50 giảm −34,9% / −34,3%**, **FPM CPU giảm −40,9%**, **HW INS giảm −52,6%**.
  - **Truy vấn nặng MariaDB (`list`, `orders`)**: **1,47×–1,48× RPS**, **FPM CPU giảm −35,8%..−39,4%**, **HW INS giảm −42,6%..−46,7%**.
  - Bộ nhớ thêm chỉ **`+1,64..+2,01 MiB` PSS/worker** (`snap_pages=213` = `852 KiB`).
- **Lab B — Symfony 7.4 Content Platform (Twig + Doctrine ORM + MariaDB 50k rows + Security + CommonMark)**:
  - Đạt **1,15×–1,20× RPS** (thắng **20/20** vòng vs cả Stock và v4), **p50 giảm −13,1%..−16,2%**, **FPM CPU giảm −14,4%..−17,6%**, **HW INS giảm −10,7%..−18,8%**, PSS chỉ tăng **`+1,21..+1,24 MiB`**.
  - Lý do Symfony trong PoC v1 mới đạt 1,20× (thấp hơn trần CK18 ~2,2×): `Kernel::boot()` của Symfony 7.4 cố tình khởi tạo **lazy** (`532–604 KiB` heap, chỉ `19` object), còn các service nặng như `twig`, `doctrine.orm.default_entity_manager`, `commonmark` là private DI services chỉ khởi tạo khi request thật đi qua. Pre-warm các service stateless + kết nối DB persistent an toàn là dư địa rất lớn cho bước tiếp theo.

---

## 1. Kiến trúc Engine-Level Pre-Booted Request Snapshot

Thay vì giữ ứng dụng sống trong một vòng lặp PHP (như Laravel Octane / FrankenPHP worker / RoadRunner — nơi lập trình viên phải tự dọn static properties, singletons, service state để tránh rò rỉ dữ liệu giữa user), CK19 **hiện thực hóa snapshot ở tầng Zend Engine**:

1. **Pre-Boot 1 lần duy nhất (`php_snapshot_try_capture`)**:
   - Khi worker nhận request đầu tiên (hoặc ngay sau `opcache_reset()`), engine nạp `PAB_SNAPSHOT_BOOT` (ví dụ `laravel_boot.php` gọi `$kernel->bootstrap()` hoặc `symfony_boot.php` gọi `$kernel->boot()`).
   - Xác nhận an toàn trước khi chụp: toàn bộ `zend_mm_heap` nằm gọn trong `1` `main_chunk` (`2 MiB` cố định địa chỉ ảo), không có tài nguyên C/FD ngoại lai đang mở (Laravel 12: `124` object thuần PHP/Closure, `852 KiB`; Symfony 7.4: `19` object, `532–604 KiB`).
   - Chụp nguyên trạng các vùng bất biến/sạch vào buffer `malloc` ngoài Zend MM:
     - **Zend MM Heap**: Page 0 (chunk header + `free_map` + `map[]` + `free_slot[]`) + toàn bộ các trang 4 KiB đang cấp phát theo `c->free_map` (`133–213` trang = `532–852 KiB`). Vì `main_chunk` giữ nguyên địa chỉ ảo cố định, **không cần bất kỳ pointer relocation nào**.
     - **`CG(map_ptr)`**: Lưu `map_ptr_base[0..map_ptr_last]` (toàn bộ static properties, static variables, class runtime cache trong request).
     - **Executor & Compiler & Scanner**: Lưu `EG(objects_store)` (`top`, `size`, snapshot các slot object sống), `EG(symbol_table)`, `EG(included_files)`, `EG(regular_list)` (`nNumUsed`), `CG(arena)`, `CG(loop_var_stack)`, `CG(delayed_oplines_stack)`, `CG(short_circuiting_opnums)`, `CG(open_files)`, `CG(file_context)`, `SCNG(...)`, `SPL` autoload pointers và `BG(user_shutdown_function_names)`.
     - **Persistent Engine Tables (`EG(class_table)`, `EG(function_table)`, `EG(zend_constants)`)**: Lưu bản đồ `(zend_string* key → exact pointer)` tại thời điểm chụp để vừa cắt bỏ các class/function/const sinh ra sau snapshot, vừa **hoàn nguyên mọi bucket bị link tại chỗ (in-place)** (ví dụ RTD anonymous class trong Doctrine `ProxyClassNameResolver@anonymous` được link in-place trong `EG(class_table)` ở request #1).

2. **Thực thi Request (`php_snapshot_request_startup`)**:
   - Worker đã nằm sẵn ở trạng thái snapshot sạch (nhờ *Post-Response Restore*).
   - Chạy `zend_activate_modules()` (khởi tạo lại toàn bộ trạng thái per-request của mọi PHP extension như `ext/date`, `ext/pdo`, `ext/redis`, `ext/session`…), gắn lại SPL autoloader đã chụp, nạp `php_hash_environment()` + `$_SERVER`/`$_REQUEST`/`$_ENV`, rồi chạy thẳng phần xử lý route của ứng dụng.

3. **Dọn dẹp & Khôi phục sau khi đã trả HTTP Response (`php_snapshot_request_shutdown`)**:
   - **Thứ tự sống còn** (phát hiện và kiểm chứng trong quá trình bring-up):
     1. Chạy user shutdown functions & `sapi_deactivate_destroy()` — **đẩy xong toàn bộ HTTP response về Nginx/client trước khi restore heap** để giảm tối đa latency đầu cuối.
     2. Đóng toàn bộ tài nguyên C sinh ra sau snapshot trong `EG(regular_list)` (kết nối PDO/MariaDB, socket Redis, stream file…) và gọi `free_obj` cho toàn bộ C-object sinh ra sau snapshot trong `EG(objects_store)` (**trước** `zend_deactivate_modules()` để tránh dangling stream bucket).
     3. Gọi đầy đủ `zend_deactivate_modules()`, `zend_post_deactivate_modules()` và `zend_ini_deactivate()` (dọn sạch mọi thay đổi `ini_set()` và cache extension như `DATEG(timezone_cache)`).
     4. Unmap mọi `zend_mm_chunk` phụ (> chunk #1) và `huge_list` sinh ra trong request, sau đó `memcpy` khôi phục `133–213` trang 4 KiB vào đúng địa chỉ `main_chunk`, khôi phục `CG(map_ptr)`, `EG`, `CG`/`SCNG`, `SPL`, và cắt/hoàn nguyên `EG(class_table)`/`function_table`/`zend_constants`.
   - **Tự động vô hiệu hóa khi `opcache_reset()`**: Kiểm tra epoch SHM OPcache (bao gồm `ZCSG(restart_pending) || ZCSG(restart_in_progress)`). Nếu OPcache restart, snapshot tự hủy, dọn sạch toàn bộ bảng user (`ck19_purge_all_user_tables`) và tự chụp lại bản sạch mới ở request kế tiếp.

### Các lỗi engine nghiêm trọng đã phát hiện và giải quyết dứt điểm trong CK19

| # | Triệu chứng lúc bring-up | Nguyên nhân gốc | Giải pháp tổng quát trong PoC |
|---|---|---|---|
| 1 | `SIGSEGV` ở `sapi_cgibin_getenv` lúc silent boot | `SG(server_context) == NULL` khi boot trước request | Guard NULL `request` ở 8 FPM SAPI handlers (`fpm_main.c`) |
| 2 | `Undefined global $_SERVER` trong Laravel `Request::capture()` | Class pre-boot từ OPcache không kích lại `ping_auto_globals_mask` | Eager `zend_is_auto_global_str` cho `_SERVER/_REQUEST/_ENV` sau `php_hash_environment()` |
| 3 | `SIGSEGV` trong `tsrm_realpath → _erealloc` đầu Req #2 | `init_request_info()` cấp phát trước `request_startup` khi `main_chunk` còn trỏ tới chunk #2 đã unmap | **Post-Response Restore**: restore heap ngay cuối `request_shutdown` sau khi flush response |
| 4 | `SIGSEGV` trong `ext/date` `get_timezone_info()` | `DATEG(timezone_cache)` trỏ vào vùng `zend_mm_heap` vừa bị ghi đè | Gọi đầy đủ `zend_deactivate_modules()` + `zend_post_deactivate_modules()` / `zend_activate_modules()` |
| 5 | `SIGABRT` `zend_mm_panic` khi `compile_file()` lần đầu | `CG(arena)` và stack compiler/scanner còn trỏ vào bộ nhớ request cũ | Snapshot & restore toàn bộ compiler arena, stacks và `language_scanner_globals` |
| 6 | `SIGSEGV` trong `zend_list_close → php_stream_bucket_delref` | Đóng resource sau khi module `standard` đã `RSHUTDOWN` | Đóng post-snapshot `regular_list` và `objects_store` **trước** `zend_deactivate_modules()` |
| 7 | `opcache_reset()` không invalidate ngay trong cùng chu kỳ | Chỉ đọc `last_restart_time` khi `restart_pending` chưa kịp hoàn tất | Trả `UINT64_MAX` khi `ZCSG(restart_pending) \|\| ZCSG(restart_in_progress)` + purge user tables |
| 8 | `SIGABRT` `zend_alter_ini_entry_ex` & rò rỉ `ini_set()` | Giá trị `ini_set()` cấp bằng `emalloc` không được dọn khi bypass shutdown | Gọi `zend_ini_deactivate()` mỗi teardown |
| 9 | Symfony Req #2 `TypeError` trên `ProxyClassNameResolver@anonymous` | File boot nạp RTD anonymous class chưa link; Req #1 link in-place trong `EG(class_table)` | Lưu `(key → exact zend_class_entry*)` lúc chụp và hoàn nguyên chính xác con trỏ bucket bị thay thế |

---

## 2. Kiểm chứng Tính đúng đắn, Cách ly & Rò rỉ (Part 1 — 5/5 PASS)

Tất cả kiểm chứng chạy trực tiếp qua Unix FastCGI socket trên binary `/opt/pab-lab/php84-snap` (CPX42):

| Bài kiểm tra | Nội dung kiểm chứng | Kết quả | Telemetry / Chi tiết |
|---|---|---|---|
| **1. State & Superglobal Isolation** | Request #1 cố tình đầu độc `static $prop`, `$GLOBALS`, object trong container, `ini_set()`, `$_SERVER`; Request #2 kiểm tra giá trị gốc | **PASS** | 100% hoàn nguyên sạch |
| **2. Live `opcache_reset()` Invalidation** | Gọi `opcache_reset()` giữa luồng và gửi tiếp requests | **PASS** | Epoch đổi → hủy snapshot cũ → tự re-capture sạch, 0 lỗi |
| **3. Laravel 12 Stress (500 req, 1 worker)** | 500 request đa dạng (list, detail, cached, orders, unauth 401) trên 1 worker duy nhất | **PASS (0 errs)** | **FD `7 → 7`** (0 leak), **RSS `57.996 → 58.380 KiB`** (ổn định), `snap_pages=213 (852 KiB)`, `avg_restore_us=27.6 µs`, `post_objs_freed=11.050`, `post_res_closed=97` |
| **4. Symfony 7.4 Stress (300 req, 1 worker)** | 300 request đa dạng (articles, markdown, security auth 200 & unauth 401) trên 1 worker duy nhất | **PASS (0 errs)** | **FD `6 → 6`** (0 leak), **RSS `49.288 → 49.288 KiB` (0 KiB tăng trưởng!)**, `snap_pages=133 (532 KiB)`, `avg_restore_us=32.4 µs`, `post_objs_freed=31.745`, `post_res_closed=6` |
| **5. Benchmark Error Audit** | Toàn bộ 10 kịch bản × 3 mode × 4 vòng (>10.000 HTTP requests) | **PASS (0 errs)** | 100% status code & JSON/HTML body đúng kỳ vọng |

---

## 3. Benchmark 3-Way Production (Part 2 — Stock vs Auto-Bind v4 vs CK19 Snapshot)

- **Thiết lập công bằng & nghiêm ngặt**:
  - Host: **Hetzner CPX42** (AMD EPYC-Genoa, Linux 6.8, ext4, Hardware PMU bật).
  - Cả 3 build đều là **PHP 8.4.28** cùng compiler flags, cùng `opcache.jit=tracing`, cùng `4` FPM workers ghim cứng CPU cores `2,3,4,5`, client FastCGI ghim cores `0,1`, nói chuyện với **MariaDB** và **Redis `6399`** thật.
  - Cả 2 ứng dụng đều đã bật tối ưu deploy mạnh nhất **`composer dump-autoload --no-dev -o -a`** (tức baseline mạnh nhất của PHP production).
  - **4 vòng xen kẽ xoay thứ tự** (`Stock / v4 / Snap`, `v4 / Snap / Stock`, `Snap / Stock / v4`, `Stock / v4 / Snap`) cho từng kịch bản.

### Lab A — Laravel 12 REST API (`-o -a`, 4 workers, MariaDB 45,5k rows + Redis)

> Telemetry worker trong benchmark: `restores=2.944`, `snap_pages=213 (852 KiB)`, **`avg_restore_us=18,6 µs`**, `avg_teardown_us=241,5 µs` (chạy sau khi đã flush response), `post_objs_freed=69.272`, `post_res_closed=274`.

| Kịch bản | Stock RPS | v4 RPS | **SNAP RPS** | **Speedup vs Stock / v4** | p50 (ms) Stock → SNAP | p95 (ms) Stock → SNAP | FPM CPU (ms) Stock → v4 → **SNAP** | HW INS (M) Stock → **SNAP** | HW CYC (M) Stock → **SNAP** | PSS (MiB) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `laravel_cached_c4` | 960,0 | 1.014,1 | **1.906,8** | **1,99× / 1,88×** (4/4) | 3,91 → **1,95** (**−50,3%**) | 4,83 → **2,75** | 3,61 → 3,44 → **1,64** (**−54,7%**) | 13,91 → **4,51** (**−67,6%**) | 10,77 → **4,42** (**−58,9%**) | 14,57 → 16,34 (`+1,77`) |
| `laravel_mixed_c4` | 620,7 | 650,4 | **953,8** | **1,54× / 1,47×** (4/4) | 6,16 → **4,01** (**−34,9%**) | 9,44 → **7,12** | 5,10 → 4,92 → **3,02** (**−40,9%**) | 18,10 → **8,57** (**−52,6%**) | 14,77 → **8,06** (**−45,4%**) | 14,56 → 16,20 (`+1,64`) |
| `laravel_mixed_c16` | 674,1 | 688,9 | **1.024,0** | **1,52× / 1,49×** (4/4) | 23,36 → **15,35** (**−34,3%**) | 28,39 → **19,57** | 4,76 → 4,65 → **2,81** (**−40,9%**) | 17,90 → **8,51** (**−52,5%**) | 13,79 → **7,50** (**−45,6%**) | 14,57 → 16,58 (`+2,01`) |
| `laravel_list_c4` | 497,5 | 538,2 | **738,5** | **1,48× / 1,37×** (4/4) | 7,75 → **5,29** (**−31,9%**) | 10,15 → **6,78** | 6,21 → 5,87 → **3,99** (**−35,8%**) | 22,15 → **12,71** (**−42,6%**) | 17,97 → **10,75** (**−40,2%**) | 14,57 → 16,43 (`+1,86`) |
| `laravel_orders_c4` | 588,2 | 617,7 | **867,4** | **1,47× / 1,40×** (4/4) | 6,03 → **3,80** (**−37,0%**) | 9,38 → **6,97** | 5,51 → 5,17 → **3,34** (**−39,4%**) | 20,21 → **10,78** (**−46,7%**) | 15,96 → **8,96** (**−43,9%**) | 14,57 → 16,48 (`+1,91`) |

### Lab B — Symfony 7.4 Content Platform (`-o -a`, 4 workers, MariaDB 50,2k rows + Twig + Doctrine + CommonMark)

> Telemetry worker trong benchmark: `restores=2.944`, `snap_pages=151 (604 KiB)`, **`avg_restore_us=16,7 µs`**, `avg_teardown_us=198,0 µs`, `post_objs_freed=364.587`, `post_res_closed=2`.

| Kịch bản | Stock RPS | v4 RPS | **SNAP RPS** | **Speedup vs Stock / v4** | p50 (ms) Stock → SNAP | p95 (ms) Stock → SNAP | FPM CPU (ms) Stock → v4 → **SNAP** | HW INS (M) Stock → **SNAP** | HW CYC (M) Stock → **SNAP** | PSS (MiB) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `symfony_mixed_c4` | 1.062,5 | 1.112,0 | **1.278,1** | **1,20× / 1,15×** (4/4) | 3,34 → **2,83** (**−15,0%**) | 5,17 → **4,32** | 3,09 → 2,96 → **2,61** (**−15,4%**) | 9,08 → **7,78** (**−14,3%**) | 9,28 → **7,74** (**−16,6%**) | 12,38 → 13,62 (`+1,24`) |
| `symfony_auth_c4` | 1.235,3 | 1.266,2 | **1.465,9** | **1,19× / 1,16×** (4/4) | 3,08 → **2,58** (**−16,2%**) | 3,88 → **3,37** | 2,66 → 2,55 → **2,21** (**−17,1%**) | 7,40 → **6,01** (**−18,8%**) | 7,77 → **6,31** (**−18,8%**) | 12,41 → 13,62 (`+1,21`) |
| `symfony_markdown_c4` | 843,3 | 918,0 | **999,3** | **1,18× / 1,09×** (4/4) | 4,41 → **3,71** (**−15,9%**) | 6,09 → **4,89** | 3,94 → 3,65 → **3,31** (**−15,9%**) | 11,39 → **10,17** (**−10,7%**) | 12,20 → **10,19** (**−16,5%**) | 12,40 → 13,62 (`+1,22`) |
| `symfony_list_c4` | 1.190,9 | 1.257,5 | **1.399,2** | **1,17× / 1,11×** (4/4) | 3,19 → **2,69** (**−15,6%**) | 4,02 → **3,48** | 2,80 → 2,61 → **2,31** (**−17,6%**) | 8,18 → **6,88** (**−15,9%**) | 8,18 → **6,59** (**−19,4%**) | 12,40 → 13,62 (`+1,22`) |
| `symfony_mixed_c16` | 1.122,4 | 1.189,1 | **1.295,1** | **1,15× / 1,09×** (4/4) | 13,96 → **12,14** (**−13,1%**) | 16,39 → **14,08** | 3,04 → 2,87 → **2,61** (**−14,4%**) | 9,07 → **7,78** (**−14,2%**) | 9,18 → **7,78** (**−15,2%**) | 12,42 → 13,63 (`+1,21`) |

**Tổng kết chiến thắng**: **40/40 vòng thắng tuyệt đối** trước cả Stock lẫn Auto-Bind v4 trên mọi kịch bản Laravel và Symfony, với **0 lỗi**.

---

## 4. Đánh giá công tâm: Điểm mạnh & Các cổng còn lại từ PoC lên Production

### Tại sao hướng này thực sự đột phá?
- **Giải được bài toán tam nan của hệ sinh thái PHP**:
  - PHP-FPM chuẩn: cách ly tuyệt đối, không bao giờ rò rỉ state, nhưng chậm vì phải boot framework mỗi request.
  - Octane / RoadRunner / FrankenPHP worker: nhanh 2×–4×, nhưng phá vỡ mô hình shared-nothing — code cũ, package bên thứ ba, static cache hay WordPress dễ dính bug rò rỉ dữ liệu giữa user.
  - **CK19 Engine-Level Request Snapshot**: giữ **100% mô hình shared-nothing của PHP-FPM** (mọi state người dùng, static, global, INI, FD đều biến mất ở tầng C sau mỗi request) mà chỉ tốn **16,7–18,6 µs** restore và **~1,2–2,0 MiB PSS/worker**, giúp Laravel 12 tăng tốc tới **1,47×–1,99×** ngay trên DB/Redis thật!
- **Hiệu quả cộng hưởng với Auto-Bind v4**: Các class chưa nạp lúc boot (controllers, models, Doctrine entities) vẫn được Auto-Bind v4 nạp trực tiếp từ OPcache SHM.

### Các cổng kỹ thuật còn lại trước khi coi là Production-Ready (hướng CK20)
1. **ASan + UBSan + `ZEND_DEBUG` verification**: Chưa chạy full sanitizer/debug build trên nhánh CK19 (mới kiểm chứng bằng stress 500/300 req + 10k req benchmark trên release build). Đây là cổng bắt buộc để chứng minh 0 use-after-free / 0 double-free trên mọi extension phổ biến.
2. **Hỗ trợ Multi-chunk (> 2 MiB) & WordPress `wp-load.php`**: PoC hiện yêu cầu boot heap nằm gọn trong 1 `main_chunk` (`2 MiB`). Laravel 12 (`852 KiB`) và Symfony 7.4 (`604 KiB`) vừa đẹp, nhưng WordPress với nhiều plugin có thể vượt `2 MiB` hoặc có một vài object C (như `mysqli`/`wpdb`) — cần thêm hỗ trợ chụp nhiều chunk cố định địa chỉ hoặc cơ chế `wp-load.php` tách kết nối DB trước snapshot.
3. **Đẩy trần tốc độ Symfony & Laravel xa hơn nữa (2×–3×)**:
   - Trên Symfony 7.4, hiện mới boot thin kernel (`604 KiB`); nếu thêm pre-warm các stateless services (Twig environment, Doctrine metadata/AST parser, CommonMark converter, router matcher) trước khi chụp snapshot, lợi ích trên Symfony có thể nhảy từ `1,20×` lên gần mức `1,6×–2,2×`.
   - Kết hợp **Safe Persistent PDO/MariaDB (`COM_RESET_CONNECTION`)** ngoài snapshot để cắt thêm `0,46 ms/req` bắt tay TCP+Auth MariaDB (theo đo đạc CK18).
4. **Tích hợp Nginx live + INI directive (`opcache.snapshot_boot` / `fpm` pool config) + Chaos `opcache_reset()` dưới `c=16` + ZTS**: Hoàn thiện trải nghiệm triển khai 1 dòng cấu hình tương tự `opcache.autobind=1`.

---

## 5. Artifacts CK19

- Patch PoC đầy đủ trên PHP 8.4.28: [php84_ck19_snapshot_poc.patch](../ck19/php84_ck19_snapshot_poc.patch) (`36 KB`)
- Script build & inject patch: [build_php84_snap.py](../ck19/build_php84_snap.py)
- Script kiểm chứng & benchmark 3-way: [test_and_bench_snap.py](../ck19/test_and_bench_snap.py)
- Dữ liệu JSON thô đầy đủ (verification + 40 vòng benchmark): [ck19_snap_results.json](../ck19/ck19_snap_results.json)
- X-Ray nền tảng CK18: [CK18_POST_AUTOBIND_XRAY_ATLAS.md](CK18_POST_AUTOBIND_XRAY_ATLAS.md)
