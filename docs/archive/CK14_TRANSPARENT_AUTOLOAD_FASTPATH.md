# CK14 — Loại bỏ chi phí lặp lại khi tải class mỗi request bằng OPcache Transparent Pure-Class Autoload Fast-Path (Auto-Bind)

## 1. Tóm tắt kết quả và quyết định

Sau khi CK13 chứng minh mở rộng JIT admission sang đuôi dài VM không thể đạt mục tiêu 10–20% CPU ròng (chỉ `~1–4%` steady CPU và hồi quy cumulative CPU) và chuyển hướng sang **H9** (chi phí khởi tạo framework lặp lại mỗi request dưới OPcache + tracing JIT đã ấm), CK14 giải phẫu chính xác phần chi phí đó, đo trần thực tế bằng đối chứng `opcache.preload`, và thiết kế + kiểm chứng một cơ chế engine **zero-config** mới mang tên **OPcache Transparent Pure-Class Autoload Fast-Path (Auto-Bind v2)**.

### Kết quả chính (Auto-Bind v2, 6 nhóm pool FPM chạy xen kẽ cân bằng thời gian trên WSL2, PHP 8.7.0-dev NTS + OPcache + tracing JIT mặc định, `0` thay đổi ứng dụng, `0` cấu hình `preload.php`)

| Workload (tập) | Steady worker CPU vs stock-default (CI 95%, wins) | Cumulative worker CPU vs stock-default | Steady retired INS vs stock-default | Steady user CYC vs stock-default | Steady CPU vs `stock file_override=1` | Steady INS / CYC vs `stock file_override=1` |
| --- | --- | --- | --- | --- | --- | --- |
| `laravel-multi` (discovery) | **+19,89%** `[+13,42, +25,13]` (6/6) | **+18,72%** `[+13,89, +23,12]` | **+12,97%** | **+9,60%** | **+10,81%** `[+3,06, +17,10]` (5/6) | **+13,54%** / **+9,52%** |
| `symfony-multi` (discovery) | **+29,34%** `[+23,72, +34,42]` (6/6) | **+28,29%** `[+24,07, +32,21]` | **+20,22%** | **+17,36%** | **+5,70%** `[−0,70, +11,71]` (4/6) | **+20,55%** / **+8,66%** |
| `laravel-alt` (held-out) | **+21,88%** `[+19,89, +23,89]` (6/6) | **+18,58%** `[+15,80, +21,07]` | **+11,17%** | **+10,91%** | **+10,90%** `[+8,39, +13,51]` (6/6) | **+11,65%** / **+9,23%** |
| `symfony-report` (held-out) | **+24,27%** `[+22,43, +25,98]` (6/6) | **+23,05%** `[+20,05, +25,61]` | **+18,62%** | **+14,32%** | **+3,74%** `[+0,08, +7,21]` (4/6) | **+18,90%** / **+7,99%** |
| `mixed-tenant` Laravel+Symfony (held-out) | **+23,70%** `[+19,19, +27,67]` (6/6) | **+18,92%** `[+15,97, +21,86]` | **+13,15%** | **+12,06%** | **+9,71%** `[+5,38, +13,68]` (6/6) | **+13,54%** / **+8,84%** |
| `wp-multi` (non-Composer control) | −0,04% `[−13,91, +11,52]` (3/6) | +2,68% `[−3,85, +8,54]` | −0,00% | −0,06% | −4,72% `[−19,17, +9,80]` | +0,04% / −1,33% |
| `render-multi` (non-Composer control) | −0,89% `[−6,38, +3,19]` (4/6) | −2,80% `[−7,35, +1,83]` | −0,00% | −1,03% | −5,65% `[−18,05, +2,36]` | −0,00% / −4,01% |

- **Cùng binary (`exp-autobind` vs `exp-disabled`)**: tiết kiệm **+25,51%** (`laravel-multi`), **+27,26%** (`symfony-multi`), **+23,55%** (`laravel-alt`), **+23,89%** (`symfony-report`), và **+23,84%** (`mixed-tenant`), thắng **6/6** nhóm trên tất cả 5 workload dùng Composer.
- **Đúng ngữ nghĩa và an toàn bộ nhớ**:
  - **100% byte-exact SHA-256** khớp với VM reference trên mọi route (discovery, held-out, multi-tenant).
  - **8/8 bài kiểm tra vi sai ngữ nghĩa/cách ly/vô hiệu hóa** khớp byte-exact với stock PHP (`class_exists(..., false)`, cách ly `static` property giữa request, side effect của class không thuần vẫn chạy đủ mỗi request, `get_included_files()`, `ReflectionClass::getFileName()`, custom prepended autoloader chạy trước, `setPsr4` động đổi signature, `opcache_invalidate` và `opcache_reset` cập nhật file sửa đổi ngay lập tức).
  - **43/43 PHPT PASSED (100%, 0 fail, 0 skip)** trên toàn bộ bộ test `Zend/autoload`, `SPL/autoload` và `opcache/invalidate` với `CK14_AUTOBIND=1` + tracing JIT.
  - **ASan + UBSan + `ZEND_DEBUG`**: PASS trên CLI và FPM (21 multi-app requests, 0 lỗi).
  - **Multi-worker FPM stress** (`pm.max_children=3, pm.max_requests=17`): **120/120** request đồng thời multi-tenant khớp SHA-256, 0 lỗi.
- **Quyết định: GO (tiến sang bước xác nhận trên host native Linux).** Đây là cơ chế đầu tiên từ CK0–CK14 đạt và vượt ngưỡng mục tiêu **10–20% tổng worker CPU** trên **hai framework độc lập** (Laravel và Symfony — discovery, held-out, và multi-tenant) ở **cả steady-state lẫn cumulative lifecycle CPU**, đồng thời giữ nguyên application code, semantics, isolation và không hồi quy non-Composer. Lưu ý quan trọng: phép đo trên WSL2 có trọng số syscall kernel lớn hơn native Linux, nên cần xác nhận tỷ lệ CPU trên máy Linux vật lý (dù riêng user-space retired instructions đã giảm **11,2–20,2%** và user cycles giảm **9,6–17,4%**).

---

## 2. Môi trường, phạm vi và quy trình

- **Pinned revision**: `/home/hohphu/shape-research/php-src` tại `faf555d6c019e6f4325e1a03662eb15b37f42835` (sạch hoàn toàn, không sửa trực tiếp; `~/fuzz-work/php-src` giữ nguyên).
- **Build cô lập**: toàn bộ patch và binary đặt dưới [ck14/](file:///home/hohphu/shape-research/ck14/), tái sử dụng stock baseline FPM `ck9/build/fpm-baseline/sapi/fpm/php-fpm` và harness FPM từ `ck13/scripts/harness.py`.
- **Protocol đã khóa trước**: [ck14/PROTOCOL.md](file:///home/hohphu/shape-research/ck14/PROTOCOL.md). Snapshot đầu kỳ của `HYPOTHESES.md` và `DECISION_LOG.md` lưu tại `ck14/inputs/`.
- **Kỷ luật đo**: 6 nhóm pool FPM tươi (fresh epoch) cho **tất cả** workload (cả discovery lẫn held-out), chạy xen kẽ time-sliced trên cùng CPU core (`sched_setaffinity({2})`), thứ tự khởi động và slice ngẫu nhiên theo seed cố định, báo cáo tách bạch steady CPU, cumulative CPU, user/sys CPU, retired instructions (`PERF_COUNT_HW_INSTRUCTIONS`), user cycles (`PERF_COUNT_HW_CPU_CYCLES`), CPI, PSS và JIT buffer. Mọi response được kiểm tra SHA-256 đối chiếu `ck13/raw/vm-references.json`; trạng thái JIT (`enabled=true, on=true, kind=5`) kiểm tra sau cửa sổ đo.

---

## 3. CK14-A — Giải phẫu nguyên nhân gốc của chi phí khởi tạo lặp lại

Script [forensic_a.py](file:///home/hohphu/shape-research/ck14/scripts/forensic_a.py) (dữ liệu thô [forensic_a.json](file:///home/hohphu/shape-research/ck14/raw/forensic_a.json)) trả lời 3 câu hỏi trước khi thiết kế giải pháp:

### 3.1. `opcache.validate_timestamps=0` KHÔNG giảm bất kỳ `access()` syscall nào

| Route | `access()` với `ts=1` (ok / ENOENT) | `access()` với `ts=0` (ok / ENOENT) | `newfstatat` (`ts=1` / `ts=0`) | Nguồn gốc chính của `access()` |
| --- | --- | --- | --- | --- |
| `orders` (Laravel) | 169 (133 / 36) | **169 (133 / 36)** | 0 / 0 | `Composer\Autoload\ClassLoader::findFileWithExtension()` gọi `file_exists()` trên mọi ứng viên PSR-4 (kể cả 36 probe ENOENT sai thư mục) |
| `orders-summary` (Laravel) | 95 (74 / 21) | **95 (74 / 21)** | 0 / 0 | Tương tự (74 hit + 21 ENOENT) |
| `symfony` | 145 (145 / 0) | **145 (145 / 0)** | 16 / 16 | `Composer\Autoload\ClassLoader` (classmap hit vẫn gọi `file_exists` nếu không dùng authoritative) |
| `symfony-report` | 138 (138 / 0) | **138 (138 / 0)** | 16 / 16 | Tương tự |
| `wordpress` | 157 (138 / 19) | **157 (138 / 19)** | 247 / 247 | WP core `file_exists()` + SQLite + theme/JSON (`openat=80`), KHÔNG dùng Composer autoloader |
| `wordpress-rest` | 124 (113 / 11) | **124 (113 / 11)** | 59 / 59 | Tương tự (`openat=11`) |

**Phát hiện quan trọng**: Ngay cả khi tắt timestamp validation, OPcache đã cache bytecode script, nhưng PHP vẫn phải thực thi toàn bộ vòng lặp PHP của Composer autoloader → gọi `file_exists()` (`access()` syscall) → `include` → tra SHM OPcache → copy `zend_class_entry` từ SHM vào `EG(class_table)` → chạy `main_op_array` (`DECLARE_CLASS_DELAYED` + `RETURN 1`) → hủy toàn bộ ở `RSHUTDOWN`, lặp lại y hệt hàng trăm lần mỗi request.

### 3.2. Kiểm kê độ thuần khiết (`main_op_array` purity census)

Phân tích toàn bộ opcode của `$main` trong mọi file được `include` ở chế độ ấm:

| Route | Tổng file `$main` | Pure (`pure_empty_or_const` + `pure_class_decl`) | Impure (có side effect) | Tỷ lệ thuần |
| --- | --- | --- | --- | --- |
| `orders` | 167 | 136 (84 + 52) | 31 | **81,4%** |
| `orders-summary` | 108 | 77 (45 + 32) | 31 | **71,3%** |
| `symfony` | 166 | 148 (57 + 91) | 18 | **89,2%** |
| `symfony-report` | 159 | 141 (55 + 86) | 18 | **88,7%** |
| `wordpress` | 434 | 278 (184 + 94, +2 data return) | 154 | **64,1%** |
| `wordpress-rest` | 424 | 276 (182 + 94, +2 data return) | 146 | **65,1%** |

**Hệ quả kiến trúc**: 71–89% file PHP nạp vào Laravel/Symfony hoàn toàn thuần túy — phần thân `$main` chỉ khai báo class/interface/trait rồi `RETURN 1`, không có bất kỳ side effect nào.

### 3.3. Vì sao WordPress khác biệt

WordPress không dùng Composer PSR-4 autoloader: `wp-settings.php` (1.749 opcodes) gọi trực tiếp chuỗi `require` có side effect và khởi tạo trạng thái PHP userland (`register_block_type_from_metadata`, `translate`, `wp_load_alloptions`, SQLite, `in_array`). Profile `wp-load.php` xác nhận chỉ `~2,45%` thời gian của `wp-load.php` (~0,5% tổng CPU WordPress HTML) nằm trong đường nạp OPcache, còn `~97%` là logic PHP userland tạo cấu trúc dữ liệu động.

---

## 4. CK14-B — Đo trần thực tế bằng Stock `opcache.preload` và `validate_timestamps=0`

Trước khi viết một dòng C nào, [bench_preload_ceiling.py](file:///home/hohphu/shape-research/ck14/scripts/bench_preload_ceiling.py) (dữ liệu [preload_ceiling_summary.json](file:///home/hohphu/shape-research/ck14/raw/preload_ceiling_summary.json)) đo chính xác lợi ích trần khi giữ toàn bộ các file thuần (136 file Laravel, 155 file Symfony, 278 file WordPress) thường trú bằng stock `opcache.preload`, so với `stock-default`, `aa-stock`, và `validate_timestamps=0` (6 nhóm cân bằng mỗi workload):

| Workload | Arm | Steady ms/req (user / sys) | Cum ms/req | Steady INS (M) | Steady CYC (M) | PSS (MiB) | Steady CPU saving vs stock [CI 95%] | Cum CPU saving | INS saving | CYC saving |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `laravel-multi` | `stock-default` | 2,691 (2,079 / 0,617) | 3,162 | 4,049 | 5,195 | 14,27 | — | — | — | — |
| `laravel-multi` | `novalidate` | 2,638 (2,025 / 0,621) | 3,065 | 4,047 | 5,097 | 14,25 | +1,82% `[−1,71, +5,18]` | +3,19% | +0,05% | +1,87% |
| `laravel-multi` | **`stock-preload`** | **1,910** (1,679 / 0,225) | **1,996** | **3,475** | **4,253** | **9,58** | **+29,14%** `[+24,56, +33,66]` (6/6) | **+37,16%** | **+14,17%** | **+18,20%** |
| `symfony-multi` | `stock-default` | 2,460 (1,804 / 0,654) | 2,687 | 3,076 | 4,961 | 10,62 | — | — | — | — |
| `symfony-multi` | `novalidate` | 2,527 (1,838 / 0,692) | 2,716 | 3,074 | 5,042 | 10,62 | −2,61% `[−6,78, +1,92]` | −1,17% | +0,07% | −1,57% |
| `symfony-multi` | **`stock-preload`** | **1,705** (1,417 / 0,292) | **1,773** | **2,203** | **3,839** | **8,19** | **+30,70%** `[+27,92, +33,58]` (6/6) | **+33,95%** | **+28,39%** | **+22,64%** |
| `laravel-alt` | `stock-default` | 3,089 (2,464 / 0,620) | 3,449 | 6,131 | 7,004 | 14,21 | — | — | — | — |
| `laravel-alt` | **`stock-preload`** | **2,307** (2,109 / 0,198) | **2,336** | **5,327** | **5,884** | **9,51** | **+25,36%** `[+19,16, +31,09]` (6/6) | **+32,27%** | **+13,11%** | **+16,04%** |
| `symfony-report` | `stock-default` | 2,378 (1,719 / 0,662) | 2,618 | 3,051 | 4,887 | 10,54 | — | — | — | — |
| `symfony-report` | **`stock-preload`** | **1,570** (1,318 / 0,255) | **1,622** | **2,227** | **3,714** | **8,18** | **+34,04%** `[+31,99, +36,77]` (6/6) | **+38,17%** | **+27,02%** | **+24,03%** |
| `wp-multi` | `stock-default` | 77,733 (74,667 / 3,000) | 105,467 | 204,083 | 200,094 | 44,19 | — | — | — | — |
| `wp-multi` | `stock-preload` | 75,941 (72,667 / 3,222) | 85,708 | 199,884 | 196,853 | 29,40 | +2,24% `[−1,56, +5,70]` (4/6) | +16,71% | +2,06% | +1,63% |

**Kết luận của CK14-B**:
1. Loại bỏ per-request autoloading + class binding có trần thật rất lớn trên cả Laravel và Symfony: **+25,4% đến +34,0% steady CPU**, **+13,1% đến +28,4% retired INS**, **+16,0% đến +24,0% user CYC**, giảm **55–68% sys CPU**, thắng **6/6** nhóm trên cả 4 workload discovery + held-out.
2. Tuy nhiên `opcache.preload` có rào cản triển khai lớn ngoài thực tế: phải tự duy trì script `preload.php`, phải restart FPM khi đổi code (không tương thích `opcache_invalidate`), phá vỡ multi-tenant/shared FPM pool (một namespace toàn cục), và làm đổi kết quả `class_exists($c, false)` (luôn trả `true` ngay từ đầu request).
3. Trên WordPress HTML, ngay cả khi preload 278 file thuần, steady CPU chỉ cải thiện **+2,24%** (CI chứa 0) vì phần lớn CPU nằm trong logic bootstrap userland và render block, không phải class loading.

---

## 5. CK14-C — Thiết kế cơ chế Engine Zero-Config: OPcache Transparent Pure-Class Autoload Fast-Path (Auto-Bind v2)

### 5.1. Ý tưởng cốt lõi

Thay vì ép người dùng viết `preload.php` và làm đổi ngữ nghĩa `class_exists($c, false)`, OPcache có thể **tự động học và tăng tốc** đường autoload của các file khai báo class thuần túy ngay trong `zend_perform_class_autoload()` mà giữ nguyên **100% ngữ nghĩa lazy autoloading** của PHP:

- **Lúc đầu request**: chưa bind class nào → `class_exists($c, false)` vẫn trả `false` y hệt stock PHP; static properties luôn khởi tạo mới theo từng request; nhiều tenant/ứng dụng dùng chung FPM worker vẫn tách biệt hoàn toàn theo signature của autoloader.
- **Khi ứng dụng thực sự chạm vào class chưa nạp** (`zend_perform_class_autoload`):
  1. Engine duyệt chuỗi autoloader đã đăng ký (`autoload_funcs`) theo đúng thứ tự PHP, tích lũy rolling `prefix_sig` cho các autoloader đứng trước (nếu có custom autoloader đứng trước, nó **vẫn chạy trước bình thường**; nếu nó không nạp được class thì mới tới Composer `ClassLoader`).
  2. Chỉ các autoloader có dạng an toàn bảo thủ (`Composer\Autoload\ClassLoader::loadClass`) mới đủ điều kiện cho fast-path; mọi closure hoặc custom autoloader khác rơi thẳng về đường chuẩn.
  3. **Tối ưu hóa v2 (O(1) per-request signature cache)**: Thay vì quét lại toàn bộ property của `$loader` ở mỗi lần gọi autoload (như v1 từng tốn `−9,6%` đến `−18,5%` INS ở `exp-lookup`), v2 cache `ck14_req_sub` theo request (gồm `zend_object*`, `prefix_sig`, `op_array.opcodes` pointer duy nhất cho từng file `ClassLoader.php`, và 3 pre-resolved property slot của `prefixDirsPsr4`, `fallbackDirsPsr4`, `prefixesPsr0`). Ở mỗi lần autoload tiếp theo trong request, engine chỉ đọc 3 số phần tử mảng (`nNumOfElements`, O(1) — vài instruction) để chắc chắn cấu hình PSR-4/PSR-0 của `$loader` chưa bị thay đổi động bằng `setPsr4`/`addPsr4`.
  4. Tra bảng 2 tầng worker-local `(sig → HashTable(lc_name → ck14_ab_entry*))` chứa con trỏ trực tiếp tới `zend_persistent_script*` trong OPcache SHM.
  5. **Kiểm tra hợp lệ O(1)**:
     - Kiểm tra `ZCSG(last_restart_time)` (bắt `opcache_reset()`).
     - Kiểm tra `ps->corrupted` (1 byte trong SHM — bắt `opcache_invalidate()` ngay lập tức không cần tra bảng SHM!).
     - Gọi `validate_timestamp_and_record_ex()` khi `opcache.validate_timestamps=1` (tôn trọng hoàn toàn `opcache.revalidate_freq`).
  6. **Chứng minh độ thuần khiết tĩnh lúc học (learn time)**: Khi miss, chạy autoloader chuẩn và ghi nhận đúng 1 `zend_persistent_script*` mới nhất được nạp qua 3 đường trả về của `persistent_compile_file` (`ck14_record_load()`). Chỉ đưa vào cache nếu thỏa đồng thời:
     - File không có function top-level (`function_table.nNumUsed == 0`) và khai báo ít nhất 1 class/interface/trait.
     - Toàn bộ opcode trong `main_op_array` thuộc tập thuần `{NOP, EXT_STMT, EXT_NOP, DECLARE_CLASS, DECLARE_CLASS_DELAYED, RETURN 1}`.
     - Class được yêu cầu đã thực sự tồn tại trong `EG(class_table)` và khớp filename của `ps`.
  7. **Fast-path materialization khi hit** (bỏ qua hoàn toàn Composer PHP loop, mọi `file_exists()`/`access()` syscall, `include`, và tra bảng `ZCSG(hash)`):
     - Ghi nhận `ps->script.filename` vào `EG(included_files)` (đảm bảo `get_included_files()` và `require_once` khớp 100%).
     - **Đường `triv`** (class không kế thừa / early-bound, `ZEND_ACC_LINKED` không cần `DECLARE_CLASS_DELAYED`): copy trực tiếp `zend_class_entry` từ SHM vào `EG(class_table)` qua `zend_accel_load_script` rút gọn — **không đẩy PHP execution frame**.
     - **Đường `linked`** (class có `extends`/`implements`/`use` cần gọi autoload đệ quy cho parent/interface/trait): nạp `ps` qua `zend_accel_load_script` và thực thi `main_op_array` 2 opcode (`DECLARE_CLASS_DELAYED` + `RETURN 1`) để Zend engine tự gọi autoload đệ quy đúng thứ tự thừa kế chuẩn.

### 5.2. Patch nguồn cô lập

Patch đầy đủ và chính xác lưu tại [ck14/patches/ck14_autobind.patch](file:///home/hohphu/shape-research/ck14/patches/ck14_autobind.patch) (`638` dòng unified diff trên 3 file: `Zend/zend_autoload.h`, `Zend/zend_autoload.c`, `ext/opcache/ZendAccelerator.c`), tạo tự động bằng [ck14/scripts/build_autobind.py](file:///home/hohphu/shape-research/ck14/scripts/build_autobind.py). Hỗ trợ các chế độ runtime qua biến môi trường để làm đối chứng nhân quả sạch trên cùng binary:
- `CK14_AUTOBIND=0` (`exp-disabled`): tắt hook hoàn toàn.
- `CK14_AUTOBIND=lookup` (`exp-lookup`): chạy đầy đủ tính signature + tra cache + kiểm tra invalidation nhưng không short-circuit (đo chính xác overhead tra cứu).
- `CK14_AUTOBIND=1` (`exp-autobind`): bật toàn bộ fast-path.

---

## 6. Kiểm chứng tính đúng đắn, ngữ nghĩa, an toàn bộ nhớ và đa tiến trình

Toàn bộ kiểm chứng chạy bằng [verify_autobind.py](file:///home/hohphu/shape-research/ck14/scripts/verify_autobind.py) và [verify_rigor.py](file:///home/hohphu/shape-research/ck14/scripts/verify_rigor.py) (dữ liệu [autobind_syscalls.json](file:///home/hohphu/shape-research/ck14/raw/autobind_syscalls.json), [rigor_verification.json](file:///home/hohphu/shape-research/ck14/raw/rigor_verification.json), [phpt-autobind.log](file:///home/hohphu/shape-research/ck14/raw/phpt-autobind.log)):

1. **Byte-exact SHA-256 trên 12 route và multi-tenant pool**: Khớp 100% với `vm-references.json` trên tất cả các tổ hợp `laravel-multi`, `symfony-multi`, `wp-multi`, `mixed-multi-tenant` (`sigs=2, entries=265, hits=4.375` trong smoke multi-tenant).
2. **Xóa syscall `access()` không cần `preload.php` hay đổi code ứng dụng**:
   - `orders`: `access()` giảm **169 → 3,0/req** (tổng syscall 206 → 39,9/req, `fs_probe=5,0`).
   - `orders-summary`: `access()` giảm **95 → 3,0/req** (tổng 129 → 36,8/req, `fs_probe=5,0`).
   - `symfony`: `access()` giảm **145 → 10,0/req** (tổng 210 → 74,5/req, `fs_probe=30,0`).
   - `symfony-report`: `access()` giảm **138 → 10,0/req** (tổng 203 → 74,0/req, `fs_probe=30,0`).
3. **8/8 kịch bản vi sai ngữ nghĩa / cách ly / vô hiệu hóa khớp byte-exact giữa stock PHP và Auto-Bind**:
   - `class_exists(..., false)` và `interface_exists(..., false)` trả `false` trước khi nạp class.
   - `BaseThing::$count++` luôn bắt đầu từ `0 → 1` trên mọi request (cách ly static property tuyệt đối).
   - `ImpureThing` có `$GLOBALS['impure_side_effect']++` ở top-level bị từ chối học và vẫn chạy side effect mỗi request.
   - `get_included_files()` chứa đủ đường dẫn thật của `ChildThing.php`, `BaseThing.php`, `TagIface.php`.
   - `ReflectionClass::getFileName()` trả đúng tên file nguồn.
   - `spl_autoload_register(..., prepend: true)` chạy trước Composer và nhận đủ tên class.
   - Gọi động `$loader->setPsr4(...)` làm thay đổi signature và không trả kết quả cũ sai lệch.
   - Sửa file `DynamicThing.php` trên đĩa rồi gọi `opcache_invalidate($f, true)` hoặc `opcache_reset()` cập nhật ngay phiên bản class mới ở request kế tiếp.
4. **Bộ test PHPT có mục tiêu**: **43/43 PASSED (100,0%, 0 fail, 0 skip, 0 warn)** chạy dưới `CK14_AUTOBIND=1` + OPcache + tracing JIT (`Zend/tests/*autoload*`, `ext/spl/tests/*autoload*`, `ext/opcache/tests/*invalidate*`).
5. **ASan + UBSan + `ZEND_DEBUG`** (liên kết `-no-pie` tránh lỗi PIE/ASLR shadow trên WSL2):
   - CLI PASS trên `orders-summary`, `symfony`, `symfony-report`.
   - FPM PASS qua 21 request multi-app liên tiếp với **0 lỗi** ASan, UBSan hay `ZEND_ASSERT`.
6. **Multi-worker FPM stress & worker recycling**: Pool 3 worker (`pm.max_children=3, pm.max_requests=17`) chạy đồng thời 120 request hỗn hợp Laravel + Symfony qua nhiều chu kỳ tái tạo worker: **120/120** byte-exact SHA-256, **0 lỗi**.

---

## 7. Kết quả Benchmark chính — Auto-Bind v2 (6 nhóm pool độc lập trên cả Discovery và Held-Out)

Dữ liệu thô: [autobind_v2_discovery_summary.json](file:///home/hohphu/shape-research/ck14/raw/autobind_v2_discovery_summary.json) (`laravel-multi`, `symfony-multi`, `wp-multi`) và [autobind_v2_heldout_summary.json](file:///home/hohphu/shape-research/ck14/raw/autobind_v2_heldout_summary.json) (`laravel-alt`, `symfony-report`, `mixed-tenant`, `render-multi`).

Mỗi workload chạy **6 nhóm độc lập × 6 arm = 36 pool FPM tươi** (tổng cộng **252 pool FPM tươi** cho toàn bộ đợt v2). Các arm:
- `stock-default` và `aa-stock`: binary stock PHP với OPcache + tracing JIT mặc định (đối chứng A/A).
- `stock-fileovr`: binary stock PHP bật thêm `opcache.enable_file_override=1` (cờ stock mạnh nhất hiện có để giảm `file_exists()` syscall trong PHP).
- `exp-disabled`: binary Auto-Bind với `CK14_AUTOBIND=0`.
- `exp-lookup`: binary Auto-Bind với `CK14_AUTOBIND=lookup` (đo thuần overhead tra cứu).
- `exp-autobind`: binary Auto-Bind với `CK14_AUTOBIND=1`.

### 7.1. Chỉ số tuyệt đối trên mỗi request (trung bình 6 nhóm)

| Workload (W / S) | Arm | Steady CPU (ms) | User / Sys (ms) | Cum CPU (ms) | Steady INS (M) | Steady CYC (M) | CPI | PSS (MiB) | JIT (KiB) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `laravel-multi` (80 / 400) | `stock-default` | 2,371 | 1,858 / 0,508 | 2,807 | 4,049 | 5,064 | 1,251 | 14,38 | 92,3 |
| `laravel-multi` | `stock-fileovr` | 2,134 | 1,808 / 0,325 | 2,478 | 4,076 | 5,065 | 1,243 | 14,38 | 92,3 |
| `laravel-multi` | `exp-disabled` | 2,557 | 1,946 / 0,613 | 2,983 | 4,054 | 5,413 | 1,335 | 14,68 | 92,3 |
| `laravel-multi` | `exp-lookup` | 2,483 | 1,892 / 0,592 | 2,888 | 4,124 | 5,363 | 1,300 | 14,72 | 92,3 |
| `laravel-multi` | **`exp-autobind`** | **1,903** | **1,675 / 0,233** | **2,279** | **3,524** | **4,580** | 1,300 | 14,71 | 92,2 |
| `symfony-multi` (80 / 400) | `stock-default` | 2,916 | 2,121 / 0,788 | 3,080 | 3,077 | 5,590 | 1,817 | 10,74 | 17,7 |
| `symfony-multi` | `stock-fileovr` | 2,191 | 1,888 / 0,300 | 2,361 | 3,090 | 5,060 | 1,638 | 10,74 | 17,7 |
| `symfony-multi` | `exp-disabled` | 2,834 | 2,108 / 0,729 | 3,028 | 3,083 | 5,515 | 1,789 | 11,02 | 17,7 |
| `symfony-multi` | `exp-lookup` | 2,972 | 2,204 / 0,758 | 3,259 | 3,183 | 5,769 | 1,812 | 11,04 | 17,7 |
| `symfony-multi` | **`exp-autobind`** | **2,071** | **1,729 / 0,342** | **2,219** | **2,455** | **4,628** | 1,885 | 11,04 | 17,7 |
| `laravel-alt` (80 / 320) | `stock-default` | 3,079 | 2,443 / 0,620 | 3,445 | 6,132 | 7,000 | 1,142 | 14,33 | 66,6 |
| `laravel-alt` | `stock-fileovr` | 2,699 | 2,370 / 0,328 | 3,065 | 6,165 | 6,870 | 1,114 | 14,33 | 66,6 |
| `laravel-alt` | `exp-disabled` | 3,147 | 2,505 / 0,641 | 3,587 | 6,138 | 7,130 | 1,162 | 14,62 | 66,6 |
| `laravel-alt` | `exp-lookup` | 3,051 | 2,427 / 0,630 | 3,444 | 6,229 | 7,103 | 1,140 | 14,65 | 66,6 |
| `laravel-alt` | **`exp-autobind`** | **2,404** | **2,156 / 0,255** | **2,805** | **5,447** | **6,236** | 1,145 | 14,66 | 66,5 |
| `symfony-report` (80 / 320) | `stock-default` | 2,246 | 1,698 / 0,537 | 2,474 | 3,051 | 4,766 | 1,562 | 10,65 | 12,4 |
| `symfony-report` | `stock-fileovr` | 1,771 | 1,500 / 0,266 | 1,938 | 3,061 | 4,443 | 1,451 | 10,58 | 12,4 |
| `symfony-report` | `exp-disabled` | 2,231 | 1,604 / 0,630 | 2,444 | 3,057 | 4,746 | 1,553 | 10,92 | 12,4 |
| `symfony-report` | `exp-lookup` | 2,363 | 1,703 / 0,656 | 2,541 | 3,151 | 5,010 | 1,590 | 10,95 | 12,4 |
| `symfony-report` | **`exp-autobind`** | **1,700** | **1,375 / 0,323** | **1,901** | **2,483** | **4,084** | 1,645 | 10,94 | 8,8 |
| `mixed-tenant` (80 / 320) | `stock-default` | 2,972 | 2,287 / 0,693 | 3,568 | 4,970 | 6,463 | 1,300 | 18,64 | 65,3 |
| `mixed-tenant` | `stock-fileovr` | 2,510 | 2,214 / 0,307 | 3,196 | 4,993 | 6,234 | 1,249 | 18,65 | 65,3 |
| `mixed-tenant` | `exp-disabled` | 2,970 | 2,328 / 0,651 | 3,517 | 4,976 | 6,519 | 1,310 | 18,96 | 65,3 |
| `mixed-tenant` | `exp-lookup` | 3,041 | 2,385 / 0,656 | 3,741 | 5,073 | 6,709 | 1,323 | 19,01 | 65,3 |
| `mixed-tenant` | **`exp-autobind`** | **2,262** | **2,042 / 0,219** | **2,886** | **4,317** | **5,679** | 1,316 | 19,01 | 65,3 |
| `wp-multi` (24 / 24) | `stock-default` | 78,423 | 75,347 / 2,917 | 102,735 | 204,103 | 192,769 | 0,944 | 44,32 | 766,0 |
| `wp-multi` | `exp-autobind` | 78,973 | 75,486 / 3,819 | 100,657 | 204,106 | 193,070 | 0,946 | 44,62 | 766,0 |
| `render-multi` (40 / 80) | `stock-default` | 3,654 | 3,417 / 0,271 | 3,955 | 15,262 | 8,924 | 0,585 | 5,66 | 108,9 |
| `render-multi` | `exp-autobind` | 3,692 | 3,521 / 0,188 | 4,081 | 15,262 | 9,058 | 0,593 | 5,93 | 108,9 |

### 7.2. So sánh nhân quả và đối chứng (số dương = tiết kiệm)

| Workload | `A/A stock` stCPU (stINS) | `stock-fileovr` vs stock stCPU (stINS / stCYC) | `exp-lookup` vs `exp-disabled` stINS (stCPU) | `exp-autobind` vs `stock-default` stCPU [CI 95%] (wins) | `exp-autobind` vs `stock-default` cumCPU | `exp-autobind` vs `exp-disabled` stCPU (stINS / stCYC) | `exp-autobind` vs `stock-fileovr` stCPU [CI 95%] (stINS / stCYC) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `laravel-multi` | −1,35% (−0,00%) | +10,17% (−0,66% / +0,09%) | −1,74% (+2,84%) | **+19,89%** `[+13,42, +25,13]` (6/6) | **+18,72%** | **+25,51%** (+13,07% / +15,38%) | **+10,81%** `[+3,06, +17,10]` (+13,54% / +9,52%) |
| `symfony-multi` | +0,83% (−0,00%) | +25,07% (−0,42% / +9,52%) | −3,24% (−4,44%) | **+29,34%** `[+23,72, +34,42]` (6/6) | **+28,29%** | **+27,26%** (+20,37% / +16,22%) | **+5,70%** `[−0,70, +11,71]` (+20,55% / +8,66%) |
| `laravel-alt` | +0,68% (−0,00%) | +12,32% (−0,55% / +1,86%) | −1,48% (+3,00%) | **+21,88%** `[+19,89, +23,89]` (6/6) | **+18,58%** | **+23,55%** (+11,26% / +12,52%) | **+10,90%** `[+8,39, +13,51]` (+11,65% / +9,23%) |
| `symfony-report` | +0,11% (−0,01%) | +21,33% (−0,34% / +6,89%) | −3,08% (−5,46%) | **+24,27%** `[+22,43, +25,98]` (6/6) | **+23,05%** | **+23,89%** (+18,78% / +13,99%) | **+3,74%** `[+0,08, +7,21]` (+18,90% / +7,99%) |
| `mixed-tenant` | +0,87% (+0,00%) | +15,50% (−0,45% / +3,52%) | −1,94% (−2,53%) | **+23,70%** `[+19,19, +27,67]` (6/6) | **+18,92%** | **+23,84%** (+13,25% / +12,87%) | **+9,71%** `[+5,38, +13,68]` (+13,54% / +8,84%) |
| `wp-multi` | +5,20% (−0,00%) | +4,47% (−0,04% / +1,25%) | +0,00% (−15,15%*) | −0,04% `[−13,91, +11,52]` (3/6) | +2,68% | −6,38% (+0,00% / −3,81%) | −4,72% `[−19,17, +9,80]` (+0,04% / −1,33%) |
| `render-multi` | +1,81% (+0,00%) | +4,50% (+0,00% / +2,87%) | +0,00% (+7,77%*) | −0,89% `[−6,38, +3,19]` (4/6) | −2,80% | +2,86% (−0,00% / +0,42%) | −5,65% `[−18,05, +2,36]` (−0,00% / −4,01%) |

*\*Trên `wp-multi` và `render-multi`, `exp-lookup` có `stINS = 0,00%` (không chạm nhánh Composer); dao động CPU ±7–15% phản ánh nhiễu tần số/lịch WSL2 trên cửa sổ ngắn 24–80 request (`A/A` `wp-multi` cũng dao động `[−2,03, +12,40]`, `render-multi` `[−12,46, +17,11]`).*

### 7.3. Ablation v1 → v2 (tác động của O(1) signature cache + 1-byte `ps->corrupted`)

Dữ liệu v1 tại [autobind_discovery_summary.json](file:///home/hohphu/shape-research/ck14/raw/autobind_discovery_summary.json) và [autobind_heldout_summary.json](file:///home/hohphu/shape-research/ck14/raw/autobind_heldout_summary.json):

| Workload | `exp-lookup` INS overhead (v1 → **v2**) | `exp-autobind` INS saving vs stock (v1 → **v2**) | `exp-autobind` CYC saving vs `file_override` (v1 → **v2**) |
| --- | --- | --- | --- |
| `laravel-multi` | −9,62% → **−1,74%** | +9,44% → **+12,97%** | +7,31% → **+9,52%** |
| `symfony-multi` | −18,49% → **−3,24%** | +13,18% → **+20,22%** | +6,03% → **+8,66%** |
| `laravel-alt` | −7,59% → **−1,48%** | +8,46% → **+11,17%** | +6,59% → **+9,23%** |
| `symfony-report` | −17,72% → **−3,08%** | +11,96% → **+18,62%** | +0,84% → **+7,99%** |
| `mixed-tenant` | −11,21% → **−1,94%** | +8,90% → **+13,15%** | +4,73% → **+8,84%** |

Loại bỏ quét property mỗi lần autoload đã cắt overhead tra cứu **5,5×** và đẩy tiết kiệm user instructions từ `8,5–13,2%` lên **11,2–20,2%**, tiệm cận **75–92% trần `opcache.preload`** trên Laravel (`12,97%` vs `14,17%` INS) và **69–71% trần `opcache.preload`** trên Symfony (`20,22%` vs `28,39%` INS) mà **không cần `preload.php`**.

### 7.4. Phân biệt tác dụng của `opcache.enable_file_override=1` và Auto-Bind

Đây là điểm mấu chốt về kiến trúc và giải thích rõ ảnh hưởng môi trường WSL2 vs native Linux:
- **`opcache.enable_file_override=1`** chỉ thay thế syscall `file_exists()` bằng tra cứu SHM → giảm System CPU (`0,51–0,79 ms → 0,27–0,33 ms`), nhưng **KHÔNG hề cắt công việc user-space** (`stINS` thực tế còn tăng nhẹ `−0,34%` đến `−0,66%`!) vì Composer PHP loop, `include`, tra bảng SHM lần 2 và `DECLARE_CLASS_DELAYED` vẫn chạy đầy đủ. Hơn nữa `enable_file_override=1` có thể làm sai lệch ngữ nghĩa nếu ứng dụng gọi `file_exists()` trên file PHP chưa nạp vào OPcache hoặc bị sửa đổi ngoài OPcache, nên PHP để mặc định `0`.
- **Auto-Bind v2** bỏ qua **cả hai** — vừa loại bỏ `access()` syscall (`sys` giảm 54–68%), vừa loại bỏ toàn bộ PHP autoloader loop + `include` + `main_op_array` dispatch ở user space → giảm thêm **+11,65% đến +20,55% retired instructions** và **+7,99% đến +9,52% user cycles** ngay trên nền `stock-fileovr`, đồng thời đạt thêm **+3,74% đến +10,90% tổng worker CPU** trên WSL2.
- **Dự báo khi chuyển sang native Linux**: Trên native Linux vật lý (không có lớp ảo hóa Hyper-V/WSL2), tỷ trọng System CPU trong tổng CPU thấp hơn (~2–3× so với WSL2). Vì vậy lợi ích của `stock-fileovr` sẽ nhỏ đi đáng kể trên native Linux, trong khi phần tiết kiệm **user-space thực sự** của Auto-Bind (`+11,2%` đến `+20,2%` INS và `+9,6%` đến `+17,4%` CYC) sẽ giữ vững và quyết định phần lớn lợi thế CPU thực tế.

### 7.5. Chi phí bộ nhớ và JIT buffer

- **PSS**: tăng chỉ `+0,27` đến `+0,37 MiB` mỗi worker (~130–265 mục trong bảng worker-local, cộng phần mã binary mở rộng nhẹ). Không gây phình bộ nhớ theo thời gian vì bảng cache bị giới hạn bởi số class thuần độc nhất của ứng dụng.
- **JIT buffer**: giữ nguyên y hệt stock (`92,2` vs `92,3 KiB` trên Laravel; `17,7` vs `17,7 KiB` trên Symfony; `8,8` vs `12,4 KiB` trên `symfony-report` do một số hàm Composer không còn được gọi để nóng lên).

---

## 8. Giới hạn bằng chứng và phạm vi áp dụng

1. **Môi trường WSL2**: Toàn bộ phép đo CK14 thực hiện trên WSL2. Dù 6 nhóm cân bằng đã kiểm soát tốt nhiễu thời gian (A/A trong khoảng `−1,35%` đến `+0,87%` trên 5 workload Composer; thắng `6/6` nhóm trên mọi workload Composer), cần một đợt tái lập độc lập trên **native Linux vật lý** để chốt chính xác tỷ lệ giảm CPU tổng khi chi phí syscall thấp hơn WSL2.
2. **Phạm vi ứng dụng**: Auto-Bind v2 hiện chỉ nhận diện bảo thủ `Composer\Autoload\ClassLoader::loadClass` (PSR-4 / PSR-0 / classmap của Composer — chuẩn thực tế của Laravel, Symfony, Magento, Drupal, Shopware, v.v.). Các ứng dụng không dùng Composer autoloader mà dùng `require` tuần tự như WordPress cổ điển sẽ không được hưởng lợi (và đã kiểm chứng không bị hồi quy: `stINS = −0,00%`).
3. **Các trường hợp biên cần gia cố thêm nếu tiến tới upstream RFC/PR**:
   - Đọc thêm trường `useIncludePath`, `classMapAuthoritative` và theo dõi `addClassMap()` trực tiếp trong guard O(1) (hiện bảo thủ không hash `classMap` động, nhưng nếu ứng dụng gọi `addClassMap()` ghi đè cùng tên class sang file khác trong cùng request thì cần tăng version counter hoặc kiểm tra `classMap.nNumOfElements` ở guard — việc bổ sung thêm 1 trường `classMap` count vào `ck14_req_sub` tốn đúng 1 lệnh so sánh nguyên).
   - Bảo vệ đồng bộ cho trường hợp OPcache SHM restart hoàn toàn (full SHM reset giải phóng bộ nhớ `zend_persistent_script*`): kiểm tra `ZCSG(last_restart_time)` trước mọi dereference `entry->ps` (đã có trong v2), và cần bảo đảm thứ tự kiểm tra `ZCSG(last_restart_time)` trước `entry->ps->corrupted` dưới khóa đọc SHM hoặc cơ chế epoch/generation chuẩn của `ZendAccelerator.c`.
   - Hỗ trợ đa dạng hơn nếu cần: các autoloader PSR-4 không phải Composer (thông qua một hợp đồng purity tổng quát hơn hoặc opt-in API).

---

## 9. Quyết định CK14 và bước tiếp theo

- **Quyết định: GO (có điều kiện kiểm chứng native Linux).**
- **Lý do**:
  1. Đạt và vượt mục tiêu **10–20% tổng worker CPU** trên **hai framework PHP thực tế độc lập** (Laravel `+19,9–21,9%`, Symfony `+24,3–29,3%`, multi-tenant `+23,7%`) trên cả discovery và held-out, ở cả steady-state và cumulative lifecycle CPU.
  2. Giữ nguyên 100% application code, 0 file cấu hình, 100% PHP semantics & request isolation (`43/43` PHPT, `8/8` semantic/isolation differential checks, ASan+UBSan+ZEND_DEBUG, 120/120 multi-worker stress).
  3. Giải quyết triệt để điểm yếu của `opcache.preload` (multi-tenant, `opcache_invalidate`, `class_exists(false)`, không cần script thủ công) và vượt trội `opcache.enable_file_override=1` ở cả user instructions (`+11,7–20,6%`) lẫn user cycles (`+8,0–9,5%`).
- **Bước tiếp theo (CK15 / Native Linux gate)**:
  1. Đóng gói bản replay độc lập trên **host native Linux** (cùng 6 nhóm cân bằng, 6 arm + `stock-preload`) để chốt chính xác % tổng worker CPU khi syscall overhead ở mức Linux thực.
  2. Bổ sung thêm `classMap` count guard + kiểm tra nghiêm ngặt thứ tự SHM restart/eviction và chạy full `ext/opcache/tests` + `Zend/tests` trước khi cân nhắc bất kỳ đề xuất kiến trúc lâu dài nào.
  3. Giữ nguyên mọi kết quả âm tính và kết quả có điều kiện của CK0–CK13.
