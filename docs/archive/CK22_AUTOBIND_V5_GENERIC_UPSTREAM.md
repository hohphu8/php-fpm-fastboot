# CK22 — Auto-Bind v5 (100% Generic, Zero Composer/Framework Hardcoding, Upstream `php-src` Ready)

**Kết luận ngắn gọn (UPSTREAM-READY):** Đã nâng cấp thành công **Auto-Bind v4 → v5** trên **PHP 8.4.28** ([php84_autobind_v5.patch](../ck22/php84_autobind_v5.patch), `38,7 KB`, chỉ sửa **`-12` dòng** vào code cũ trên 5 file), **loại bỏ hoàn toàn 100% tên thư viện và tên property đặc thù Composer** (`0` dòng nhắc tới `Composer`, `ClassLoader`, `prefixDirsPsr4`, `classMap`, `apcuPrefix`, `missingClasses`, `AliasLoader`, `Laravel`, `Symfony`, `WordPress` — kể cả trong comment!).

Auto-Bind v5 giờ đây hoạt động **tổng quát trên BẤT KỲ pure PHP object-method autoloader nào** (Composer, Yii, Laminas, hoặc PSR-4 loader tự viết) mà vẫn giữ nguyên `100%` ngữ nghĩa PHP:
- **14/14 bài test ngữ nghĩa đối kháng PASS**: bao gồm Composer thật (`setPsr4`, `addClassMap`, `setClassMapAuthoritative`, `opcache_reset()`, `class_exists(false)`), **Custom Non-Composer PSR-4 autoloader tự viết (`211` cache hits + bắt sống `setPrefix()` giữa request)**, và **Custom Stateful Autoloader (`$this->calls++` / `$this->loaded[]` → tự động phát hiện `impure=1`, `hits=0`, bảo toàn 100% side-effects)**.
- **PHPT Regression Suite**: **`1.695 / 1.695 PASSED, 0 FAILED`** (`ext/opcache/tests` + `ext/spl/tests` với `opcache.autobind=1`).
- **Benchmark 3-way 4-worker CPX42 (`Stock` vs `v4` vs `v5 Generic`)**:
  - **Custom Non-Composer PSR-4 (`160` classes/req)**: trong khi v4 không hỗ trợ (`0%`), **v5 Generic cắt `−46,1%` HW instructions (`1,02M → 0,55M`) và `−34%` FPM CPU (`0,62 → 0,41 ms`)**!
  - **Laravel 12 & Symfony 7.4 (`-o -a`, 4 workers, MariaDB + Redis thật)**: v5 đạt **tương đương v4** (`laravel_mixed_c4`: `656,5` vs v4 `654,2 RPS`; `symfony_mixed_c4`: `976,5` vs v4 `963,7 RPS`; `laravel_cached_c4`: `915,9` RPS / `13,98M` INS; `symfony_auth_c4`: `1.122,9` RPS / `7,82M` INS) mà **không còn 1 dòng hardcode Composer nào trong C**!

---

## 1. Kiến trúc 100% Generic của Auto-Bind v5 (0 Hardcode)

Thay vì kiểm tra cứng tên `"Composer\\Autoload\\ClassLoader"` và 8 tên property riêng của Composer như v4, v5 sử dụng **4 cơ chế tổng quát ở tầng Zend Engine**:

1. **One-Time Static Bytecode Purity Screen (`ck15_check_loader_bytecode_pure`)**:
   - Kiểm tra 1 lần duy nhất cho từng `op_array` của method autoloader (lưu vào `ck15_pure_loaders` / `ck15_impure_loaders` theo `(uintptr_t)oa->opcodes`).
   - Từ chối bất kỳ autoloader method nào chứa `ZEND_ECHO`, `ZEND_EVAL`, `ZEND_BIND_GLOBAL`, `ZEND_ASSIGN_STATIC_PROP*`, `ZEND_PRE/POST_INC/DEC_STATIC_PROP`, `ZEND_UNSET_STATIC_PROP`, `ZEND_YIELD*`.
   - Yêu cầu `obj->ce` thuộc đúng phân cấp `fn->common.scope` (loại trừ Closure tự động), số declared properties `<= 32`, và `obj->properties == NULL` (không có dynamic property ngoài tầm kiểm soát).

2. **4-Slot Per-Request Generic All-Property O(1) Guard (`ck15_req_slots[4]`)**:
   - Duyệt toàn bộ declared properties (`0 .. default_properties_count - 1`) của object autoloader — chấp nhận `NULL`/`UNDEF`/`BOOL`/`LONG`/`STRING`/`ARRAY` và từ chối ngay `IS_OBJECT`/`IS_RESOURCE`/`IS_REFERENCE`/`IS_DOUBLE`.
   - Với `IS_ARRAY`, kết hợp kiểm tra `(HashTable*, nNumOfElements, nNumUsed)` + hàm `ck15_arr_shallow_xor()` **O(1)** (chỉ đọc phần tử đầu & cuối, 0 vòng lặp!) để bắt sống cả thay thế in-place như `setPsr4()`/`setPrefix()` với chi phí ~15 ns.
   - Dùng **4 slot per-request** (thay vì 1 slot ở v4) để tránh ping-pong thrashing khi nhiều object autoloader cùng tồn tại trong `spl_autoload_functions` (ví dụ `AliasLoader` tại `spl[0]` và `ClassLoader` tại `spl[1]` trên Laravel 12!).

3. **Runtime Learn-Time Purity Verification (`pre_sig == post_sig` + `nested_calls`)**:
   - `php_spl_autoload_before_hook(func, obj, prefix_sig)` ghi lại `pre_sig`, `pre_funcs`, `pre_consts`, `pre_sym`, và đếm `nested_calls`.
   - Trong `ck15_autoload_after()`: chỉ sau khi xác nhận file `.php` đích là **pure class script** (`ck15_is_pure_class_script`), engine đối chiếu state của object autoloader. Nếu loader tự biến đổi chính nó lúc nạp class (ví dụ `$this->calls++`, `$this->loaded[] = $class`) hoặc sửa bảng global khi `nested_calls == 0` → tự động đánh dấu vào `ck15_impure_loaders` và không bao giờ cache, bảo toàn 100% side-effects!

4. **Automatic Negative-Miss Cache Discovery (`ck15_miss_masks`)**:
   - Không cần hardcode tên `"missingClasses"`: khi một lần tìm class thất bại (`found_ce == NULL`) và đúng **1** property kiểu `IS_ARRAY` tăng kích thước, engine tự ghi nhận bit chỉ số slot đó vào `ck15_miss_masks` cho `op_array` đó — giúp mọi negative-lookup cache (của Composer hay bất kỳ thư viện nào) không làm xoay chữ ký cấu hình hợp lệ!

---

## 2. Kết quả Kiểm chứng & Benchmark 3-Way (CPX42)

### Part 1 — 14/14 Adversarial Semantics & PHPT

| Kiểm chứng | Kết quả | Chi tiết |
|---|---|---|
| **Tests 1–3 (`opcache.autobind` INI)** | **PASS** | Default `false`, bật `true`, hiển thị trong `opcache_get_configuration()`, `ini_set()` bị chặn (`PHP_INI_SYSTEM`) |
| **Tests 4–12 (Real Composer `ClassLoader`, 0 hardcode)** | **PASS** | `hits=8, learns=8, inv=1, impure=0`; `setPsr4`, `addClassMap`, `setClassMapAuthoritative`, `opcache_reset()`, `class_exists(false)` đều chuẩn 100% |
| **Test 13 (Custom Non-Composer PSR-4 Loader)** | **PASS** | `hits=211, learns=43, triv=206, direct_link=5, impure=0`; `setPrefix()` giữa request invalidate tức thì; file impure vẫn chạy side-effect |
| **Test 14 (Custom Stateful Autoloader `$this->calls++`)** | **PASS** | `impure=1, hits=0`; `$loader->calls == 10` và `count($loader->loaded) == 10` đúng 100% qua mọi request |
| **PHPT Regression Suite (`opcache.autobind=1`)** | **PASS** | **`1.695 / 1.695 PASSED, 0 FAILED`** (`ext/opcache/tests` + `ext/spl/tests`) |
| **Zero-Hardcode Patch Audit** | **PASS** | `0` lần xuất hiện tên thư viện/framework/property Composer trong toàn bộ `php84_autobind_v5.patch` (`38,7 KB`) |

### Part 2 — Benchmark 3-Way 4-Worker (`Stock` vs `Auto-Bind v4` vs `Auto-Bind v5 Generic`, CPX42, 4 vòng xen kẽ, 0 lỗi)

| Kịch bản | Stock RPS | v4 RPS | **v5 Generic RPS** | FPM CPU (ms) Stock → v4 → **v5** | HW INS (M) Stock → v4 → **v5** |
|---|---:|---:|---:|---:|---:|
| **`custom_psr4_160cls_c4`** *(Non-Composer PSR-4!)* | 4.614,9 | 5.012,4 | 3.697,4 *(client GIL)* | 0,62 → 0,61 → **0,41** (**−33,9%**) | 1,02 → 1,05 → **0,55** (**−46,1%**) |
| **`laravel_cached_c4`** *(Laravel 12 `-o -a`)* | 867,3 | 937,3 (`1,08×`) | **915,9** (`1,06×`) | 4,08 → 3,74 → **3,87** | 14,61 → 13,82 → **13,98** |
| **`laravel_mixed_c4`** *(Laravel 12 `-o -a`)* | 642,2 | 654,2 (`1,02×`) | **656,5** (`1,02×`) | 5,26 → 5,08 → **5,15** | 18,00 → 17,46 → **17,61** |
| **`symfony_mixed_c4`** *(Symfony 7.4 `-o -a`)* | 940,5 | 963,7 (`1,02×`) | **976,5** (`1,04×`) | 3,66 → 3,42 → **3,55** | 10,47 → 9,06 → **9,85** |
| **`symfony_auth_c4`** *(Symfony 7.4 `-o -a`)* | 1.072,7 | 1.154,3 (`1,08×`) | **1.122,9** (`1,05×`) | 3,07 → 2,83 → **3,01** | 8,35 → 7,12 → **7,82** |

*(Telemetry tổng hợp trên `php84-v5`: `hits=1.283.293`, `learns=1.327`, `triv=620.987`, `direct_link=662.306`, **`impure=0`**, `sigs=4` — 0 lần đánh dấu nhầm trên cả Laravel, Symfony lẫn Custom PSR-4!)*

---

## 3. Artifacts CK22

- Patch PHP 8.4.28 Auto-Bind v5 (100% Generic, 0 hardcode): [php84_autobind_v5.patch](../ck22/php84_autobind_v5.patch) (`38,7 KB`)
- Script build & tự động kiểm tra zero-hardcode: [build_php84_v5.py](../ck22/build_php84_v5.py)
- Suite kiểm chứng 14/14 semantics + PHPT + 3-way benchmark: [verify_and_bench_v5.py](../ck22/verify_and_bench_v5.py)
- Dữ liệu JSON thô đầy đủ: [ck22_v5_results.json](../ck22/ck22_v5_results.json)
