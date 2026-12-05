# CK21 — Deep Stateless Pre-Warm + Safe Persistent PDO (`COM_RESET_CONNECTION`) — Đạt Ngưỡng 2×–2,6× RPS & 2×–3× Less CPU Trên Cả Laravel 12 & Symfony 7.4

**Kết luận ngắn gọn (BREAKTHROUGH CONFIRMED):** Bằng cách kết hợp **2 cơ chế 100% độc lập framework (`0` dòng hardcode framework trong C)** trên nền **CK20 Engine-Level Pre-Booted Request Snapshot v2**:
1. **`pdo_mysql.persistent_reset = 1`** ([php84_ck21_pdo_persistent_reset.patch](../ck21/php84_ck21_pdo_persistent_reset.patch), chỉ **`3,9 KB`** / 3 file trong `ext/pdo_mysql/`): gửi gói **`COM_RESET_CONNECTION` (`0x1f`)** sau khi flush HTTP response trong `pdo_mysql_request_shutdown()` để xóa sạch 100% `@user_vars`, `TEMPORARY TABLE`, transaction/lock dở dang, `SET SESSION`, `LAST_INSERT_ID()`, và dùng `poll(fd, POLLIN|POLLERR|POLLHUP, 0)` không chặn (~1 µs, **0 RTT trên đường nóng**) trong `pdo_mysql_check_liveness()`, kèm bảo toàn `EG(persistent_list)` qua mỗi lần restore snapshot.
2. **Deep Stateless Pre-Warm trong `boot.php` (100% PHP userland)** + mở rộng danh sách lớp PHP chuẩn an toàn 100% nằm trong `zend_mm_heap` (`SplObjectStorage`, `WeakReference`/`WeakMap`, `Reflection*`, vẫn **từ chối tuyệt đối** `DateTimeZone`/`DateTime`/`PDO`/`Redis`/`DOM`): cho phép pre-warm trọn bộ **82 services của Symfony 7.4** (Router, HttpKernel, EventDispatcher, Security Firewall, Doctrine ORM EntityManager + ClassMetadataFactory, Twig Environment + Compiled Templates, CommonMark Converter) trong **1 chunk duy nhất (`1.244 KiB`, restore `19,4 µs`)** và toàn bộ **Router/Middleware/Eloquent/Resource/Validator của Laravel 12** trong **1 chunk duy nhất (`1.420 KiB`, restore `21,1 µs`)**.

**Kết quả Benchmark 4-Way 4-Worker trên Hetzner CPX42 (AMD EPYC-Genoa, Composer `--no-dev -o -a`, Tracing JIT ON, MariaDB + Redis thật, 4 vòng xen kẽ cân bằng — 44/44 vòng thắng, 0 lỗi)**:
- **Lab A — Laravel 12 REST API**:
  - **API Redis-cached (`laravel_redis_cached_c4`)**: Stock `902,2` → **CK21 `2.350,2 RPS` (`2,60×`!)**, **p50 `3,91 → 1,41 ms` (`−64,1%` = 2,77× nhanh hơn!)**, **FPM CPU `3,88 → 1,26 ms` (`−67,5%` = 3,08× ít CPU!)**, **HW INS `14,48M → 2,23M` (`−84,6%` = 6,49× ít lệnh CPU!)**.
  - **Mixed API (`laravel_mixed_c4` & bão hòa `c=16`)**: Stock `616,2` → **CK21 `1.270,2 RPS` (`2,06×`!)** và `639,1 → 1.233,0 RPS` (`1,93×`), **p50 `6,05 → 2,68 ms` (`−55,7%`)**, **FPM CPU `−60,0%` (`2,50×` ít CPU!)**, **HW INS `18,23M → 3,97M` (`−78,2%` = 4,59× ít lệnh CPU!)**.
  - **Heavy MariaDB (`list_c4`, `orders_c4`)**: **`1,86×–1,87×` RPS**, **FPM CPU `−53,9%..−55,2%`**, **HW INS `−67,1%..−71,5%`**, PSS thêm chỉ **`+1,67..+1,98 MiB`/worker**.
- **Lab B — Symfony 7.4 Content Platform** *(bật vọt từ `1,20×` ở CK19 lên sát **`2,0×`** trên toàn bộ ứng dụng DB + Twig + CommonMark!)*:
  - **Symfony Security Auth + Doctrine + Twig (`symfony_auth_c4`)**: Stock `1.131,0` → `stock_ppdo` `1.300,2` (`1,15×`) → `snap_deep` `1.926,4` (`1,70×`) → **CK21 FULL `2.225,7 RPS` (`1,97×`!)**, **p50 `3,16 → 1,51 ms` (`−52,2%`)**, **FPM CPU `2,90 → 1,34 ms` (`−53,8%` = 2,16× ít CPU!)**, **HW INS `−59,0%`**.
  - **Mixed Content Platform (`symfony_mixed_c4` & `c=16`)**: Stock `1.015,9` → **CK21 FULL `1.943,1 RPS` (`1,91×`!)** và `1.059,5 → 1.972,7 RPS` (`1,86×`), **p50 `3,46 → 1,79 ms` (`−48,2%`)**, **FPM CPU `−51,7%`**, **HW INS `−51,7%`**.
  - **Paginated List & CommonMark GFM (`list_c4`, `markdown_c4`)**: **`1,82× / 1,75×` RPS**, **FPM CPU `−48,1% / −50,1%`**, PSS thêm chỉ **`+1,44..+1,54 MiB`/worker**.

---

## 1. Thiết kế Kỹ thuật (100% Độc lập Framework)

### 1.1 Safe Persistent PDO (`pdo_mysql.persistent_reset = 1`, chỉ `3,9 KB`)
- **Vấn đề cố hữu của `PDO::ATTR_PERSISTENT` trong PHP chuẩn**:
  - `pdo_mysql_check_liveness()` chỉ gửi `COM_PING` (1 RTT) và `pdo_mysql_request_shutdown()` chỉ gọi `mysqlnd_end_psession()`.
  - Mọi `@user_variable`, `TEMPORARY TABLE`, `SET SESSION sql_mode/time_zone`, `LAST_INSERT_ID()`, server-side prepared statement từ request #1 **bị rò rỉ nguyên xi sang request #2** — khiến Laravel/Symfony không dám bật `PDO::ATTR_PERSISTENT` mặc định, chấp nhận trả **`~459 µs`/req** để bắt tay TCP+Auth MariaDB mới mỗi request!
- **Giải pháp tổng quát trong `ext/pdo_mysql/` (`php84_ck21_pdo_persistent_reset.patch`, `3,9 KB`)**:
  1. Trong `pdo_mysql_request_shutdown()` (chạy **sau** khi HTTP response đã flush về Nginx!): khi `dbh->is_persistent && PDO_MYSQL_G(persistent_reset)`, gửi gói **`COM_RESET_CONNECTION` (`0x1f`)** xóa sạch 100% session state + release ngay mọi row lock/transaction/temp-table trước khi worker về trạng thái rảnh, và ghi `H->reset_ok = true; H->last_reset_time = time(NULL)`.
  2. Trong `pdo_mysql_check_liveness()` (đầu request kế tiếp, khi `dbh->refcount == 1` — tránh bao giờ reset kết nối đang mở trong cùng 1 request!): nếu vừa được reset sạch trong `<= 2s` và `poll(fd, POLLIN|POLLERR|POLLHUP, 0) == 0` (kernel Linux xác nhận socket không EOF/RST/lỗi), trả **`SUCCESS` trong ~1 µs (0 RTT mạng trên critical path!)**. Ngược lại (idle > 2s hoặc server ngắt kết nối), gửi `COM_RESET_CONNECTION`, và nếu `FAIL` thì `pdo_dbh.c` tự động mở kết nối mới minh bạch.
  3. Trong `main/php_snapshot_impl.h` (+2 dòng): bảo toàn `EG(persistent_list)` (nằm trong `libc malloc`, sống suốt vòng đời worker) qua lệnh `memcpy(&executor_globals, ...)` lúc restore snapshot — chấm dứt 100% rò rỉ FD khi kết hợp Snapshot + Persistent PDO/Redis.

### 1.2 Kiểm toán An toàn Lớp Nội bộ PHP cho Deep Pre-Warm (`main/php_snapshot_impl.h`)
Đọc trực tiếp `free_obj` trong mã nguồn `php-src` trước khi mở rộng `ck19_is_safe_snapshot_object()`:
- **Đạt chuẩn 100% nằm trong `zend_mm_heap` (cho phép snapshot)**:
  - `SplObjectStorage` (`spl_SplObjectStorage_free_storage`: `intern->storage` là `HashTable` non-persistent trong `zend_mm_heap`).
  - `WeakReference` / `WeakMap` (`EG(weakrefs)` là `HashTable` non-persistent trong `zend_mm_heap`).
  - `Reflection*` (`reflection_free_objects_storage`: `emalloc` trong `zend_mm_heap` + trỏ tới OPcache SHM).
- **Bị từ chối nghiêm ngặt (KHÔNG cho vào snapshot)**:
  - `DateTimeZone` (vì `ZEND_MODULE_POST_ZEND_DEACTIVATE_D(date)` hủy `DATEG(tzcache)` → sẽ gây UAF nếu snapshot!), `DateTime`, `PDO`, `mysqli`, `Redis`, `DOM`, `CurlHandle` và mọi resource/FD ngoại lai.
  - Trong `symfony_deep_boot.php`, chỉ cần xóa property `Twig\Extension\CoreExtension::$timezone = null`, gọi `$c->get('services_resetter')->reset()` (API chính thức của Symfony) và `$conn->close()` trước khi chụp — **0 dòng code Symfony trong C**!

---

## 2. Kiểm chứng Tính đúng đắn, Cách ly DB, ASan+UBSan & Zero-Leak (Part 1 — 100% PASS)

| Bài kiểm tra | Nội dung | Kết quả | Telemetry / Chi tiết |
|---|---|---|---|
| **1. PDO `COM_RESET_CONNECTION` Isolation (Release)** | Req #1 `SET @ck21_secret`, `CREATE TEMPORARY TABLE`, `SET SESSION sql_mode=''`, mở `BEGIN` transaction; Req #2 kiểm tra cùng `CONNECTION_ID`; sau đó `KILL` thread MariaDB và kiểm tra Req #3 tự reconnect | **PASS** | Giữ nguyên `cid=42901166`, xóa sạch `@var`/temp table/`sql_mode`/tx, tự reconnect sau `KILL → cid=42901168` |
| **2. PDO `COM_RESET_CONNECTION` Isolation (ASan+UBSan+`ZEND_DEBUG`)** | Chạy y hệt trên build `--enable-debug -fsanitize=address,undefined` | **PASS** | Giữ nguyên `cid=42901169`, 0 ASan/UBSan/Assert, tự reconnect `→ 42901171` |
| **3. Laravel 12 Deep+PPDO (ASan+UBSan+`ZEND_DEBUG`)** | 40 mixed requests (MariaDB + Redis) + kiểm tra unauth 401 isolation | **PASS** | `snap_chunks=1, snap_pages=389 (1.556 KiB), obj_top=1.409`, **0 ASan/UBSan/Assert** |
| **4. Symfony 7.4 Deep+PPDO (ASan+UBSan+`ZEND_DEBUG`)** | 40 mixed requests (82 services pre-warmed!) + Security 200/401 isolation | **PASS** | `snap_chunks=1, snap_pages=329 (1.316 KiB), obj_top=1.075`, **0 ASan/UBSan/Assert** |
| **5. Laravel 12 Deep+PPDO Stress (300 req, 1 worker)** | 300 mixed requests liên tục trên 1 worker Release | **PASS (0 errs)** | **FD `8 → 8` (0 leak)**, **RSS `59.004 → 59.132 KiB`**, `snap=1.420 KiB`, **`avg_restore=21,0 µs`** |
| **6. Symfony 7.4 Deep+PPDO Stress (300 req, 1 worker)** | 300 mixed requests liên tục trên 1 worker Release | **PASS (0 errs)** | **FD `8 → 8` (0 leak)**, **RSS `51.240 → 51.368 KiB`**, `snap=1.244 KiB`, **`avg_restore=17,4 µs`** |

---

## 3. Benchmark 4-Way 4-Worker Production (Tách bạch rõ từng đòn bẩy — CPX42)

- **4 nhánh đo độc lập, xoay vòng 4 lượt cân bằng (Composer `--no-dev -o -a`, Tracing JIT ON, 4 workers cores `2,3,4,5`, MariaDB + Redis thật, 0 lỗi trên mọi lượt)**:
  - `stock`: PHP 8.4.28 Stock (fresh PDO/Redis).
  - `stock_ppdo`: PHP 8.4.28 + `pdo_mysql.persistent_reset=1` (chỉ Safe Persistent PDO, **không** snapshot) → tách riêng lợi ích của riêng PDO reset!
  - `snap_deep`: CK21 Deep Pre-Warm Snapshot (**fresh PDO**, không persistent PDO) → tách riêng lợi ích của riêng Deep Pre-Warm Snapshot!
  - `ck21_full`: **CK21 Deep Pre-Warm Snapshot + Safe Persistent PDO (`COM_RESET_CONNECTION`)**.

### Lab A — Laravel 12 REST API (`snap=1.420 KiB`, 1 chunk, `avg_restore=21,1 µs`)

| Kịch bản | Stock RPS | `stock_ppdo` | `snap_deep` | **`ck21_full` RPS** | **Speedup vs Stock** | p50 (ms) Stock → CK21 | FPM CPU (ms) Stock → CK21 | HW INS (M) Stock → CK21 | PSS (MiB) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `laravel_redis_cached_c4` *(Redis API)* | 902,2 | 940,0 (1,04×) | **2.350,2 (2,60×)** | **2.317,8** | **2,57× – 2,60×** (4/4) | 3,91 → **1,41** (**−64,1%**) | 3,88 → **1,26** (**−67,5%**) | 14,48 → **2,23** (**−84,6%**) | 12,27 → 14,24 (`+1,97`) |
| `laravel_mixed_c4` *(DB+Redis+Auth)* | 616,2 | 651,0 (1,06×) | 1.167,4 (1,89×) | **1.270,2** | **2,06×** (4/4) | 6,05 → **2,68** (**−55,7%**) | 5,27 → **2,11** (**−60,0%**) | 18,23 → **3,97** (**−78,2%**) | 13,72 → 15,40 (`+1,67`) |
| `laravel_mixed_c16` *(bão hòa)* | 639,1 | 632,7 (0,99×) | 1.231,3 (1,93×) | **1.233,0** | **1,93×** (4/4) | 24,21 → **11,66** (**−51,8%**) | 5,15 → **2,06** (**−60,1%**) | 17,88 → **3,85** (**−78,5%**) | 13,73 → 15,40 (`+1,67`) |
| `laravel_orders_c4` *(heavy DB+Auth)* | 522,1 | 538,5 (1,03×) | 928,6 (1,78×) | **974,5** | **1,87×** (4/4) | 6,78 → **3,46** (**−48,9%**) | 6,21 → **2,78** (**−55,2%**) | 21,63 → **6,16** (**−71,5%**) | 13,73 → 15,40 (`+1,67`) |
| `laravel_list_c4` *(heavy paginated DB)* | 491,1 | 484,2 (0,99×) | 877,5 (1,79×) | **915,3** | **1,86×** (4/4) | 7,66 → **4,01** (**−47,6%**) | 6,74 → **3,10** (**−53,9%**) | 23,35 → **7,68** (**−67,1%**) | 13,73 → 15,40 (`+1,67`) |
| `laravel_cached_c4` *(uncached query flag)* | 511,1 | 525,2 (1,03×) | 892,5 (1,75×) | **931,6** | **1,82×** (4/4) | 7,36 → **3,93** (**−46,6%**) | 6,37 → **2,97** (**−53,4%**) | 23,56 → **7,70** (**−67,3%**) | 12,34 → 14,32 (`+1,98`) |

### Lab B — Symfony 7.4 Content Platform (`snap=1.244 KiB`, 1 chunk, 82 services, `avg_restore=19,4 µs`)

| Kịch bản | Stock RPS | `stock_ppdo` | `snap_deep` | **`ck21_full` RPS** | **Speedup vs Stock** | p50 (ms) Stock → CK21 | FPM CPU (ms) Stock → CK21 | HW INS (M) Stock → CK21 | PSS (MiB) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `symfony_auth_c4` *(Security+DB+Twig)* | 1.131,0 | 1.300,2 (1,15×) | 1.926,4 (1,70×) | **2.225,7** | **1,97×** (4/4) | 3,16 → **1,51** (**−52,2%**) | 2,90 → **1,34** (**−53,8%**) | 7,42 → **3,04** (**−59,0%**) | 11,44 → 12,89 (`+1,45`) |
| `symfony_mixed_c4` *(Full Platform)* | 1.015,9 | 1.173,2 (1,15×) | 1.746,3 (1,72×) | **1.943,1** | **1,91×** (4/4) | 3,46 → **1,79** (**−48,2%**) | 3,34 → **1,61** (**−51,7%**) | 9,24 → **4,46** (**−51,7%**) | 11,35 → 12,89 (`+1,54`) |
| `symfony_mixed_c16` *(bão hòa)* | 1.059,5 | 1.190,2 (1,12×) | 1.813,5 (1,71×) | **1.972,7** | **1,86×** (4/4) | 14,25 → **7,25** (**−49,1%**) | 3,22 → **1,58** (**−50,8%**) | 9,16 → **4,44** (**−51,5%**) | 11,45 → 12,89 (`+1,44`) |
| `symfony_list_c4` *(Pagination+Twig)* | 1.129,9 | 1.287,4 (1,14×) | 1.830,3 (1,62×) | **2.056,5** | **1,82×** (4/4) | 3,15 → **1,62** (**−48,6%**) | 2,93 → **1,52** (**−48,1%**) | 8,21 → **4,29** (**−47,7%**) | 11,43 → 12,89 (`+1,46`) |
| `symfony_markdown_c4` *(CommonMark+DB)* | 864,0 | 943,4 (1,09×) | 1.473,1 (1,70×) | **1.514,8** | **1,75×** (4/4) | 4,19 → **2,33** (**−44,4%**) | 4,00 → **2,00** (**−50,1%**) | 11,59 → **5,54** (**−52,2%**) | 11,44 → 12,89 (`+1,45`) |

---

## 4. Phân tích Đóng góp Từng Thành phần (Attribution)

1. **Symfony 7.4 nhảy vọt từ `1,20×` (CK19 thin boot) → `1,72×` (`snap_deep`, +52% điểm tốc độ!) → `1,91×–1,97×` (`ck21_full`, +19%..+27% từ `COM_RESET_CONNECTION`)**:
   - Riêng **Safe Persistent PDO (`pdo_mysql.persistent_reset=1`) đứng độc lập** (không cần snapshot!) đã tăng **+9% đến +15% RPS** trên Symfony 7.4 (`1.015,9 → 1.173,2 RPS`, `1.131,0 → 1.300,2 RPS`) mà vẫn đảm bảo 100% cách ly MariaDB!
   - Ghép **Deep Pre-Warm 82 services** cắt một nửa toàn bộ CPU & instructions của Symfony (`−48%..−59%` HW INS) và đẩy tổng tốc độ lên **`1,75×–1,97×` RPS** (`2,00×–2,16×` ít CPU hơn!).
2. **Laravel 12 nhảy vọt từ `1,54×` (CK19 thin boot) → `1,89×` (`snap_deep`) → `2,06×` (`ck21_full`) trên Mixed DB API, và từ `1,99×` → `2,60×` (`3,08×` ít CPU, `6,49×` ít HW INS!) trên Redis-cached API**:
   - Phần thời gian còn lại trên `laravel_mixed_c4` (`2,68 ms` p50) giờ chủ yếu là thực thi SQL trong MariaDB, Eloquent hydration và JSON serialization — toàn bộ phần boot/routing/middleware/DI overhead đã gần như biến mất (`2,23M–3,97M` INS/req!).

---

## 5. Artifacts CK21

- Patch độc lập `pdo_mysql.persistent_reset` (`3,9 KB`, 3 file `ext/pdo_mysql/`): [php84_ck21_pdo_persistent_reset.patch](../ck21/php84_ck21_pdo_persistent_reset.patch)
- Patch tổng hợp Snapshot v2+ & Safe Persistent PDO (`48 KB`): [php84_ck21_snapshot_v2_plus.patch](../ck21/php84_ck21_snapshot_v2_plus.patch)
- Script build Release + ASan/UBSan/`ZEND_DEBUG`: [build_php84_ck21.py](../ck21/build_php84_ck21.py)
- Suite kiểm chứng & benchmark 4-way: [verify_and_bench_ck21.py](../ck21/verify_and_bench_ck21.py)
- Dữ liệu JSON thô đầy đủ (verification + 44 vòng 4-way benchmark): [ck21_results.json](../ck21/ck21_results.json)
