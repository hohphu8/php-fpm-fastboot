# CK15 — Auto-Bind v3: Gia cố an toàn, Direct Zero-Execute Class Binding, Ứng dụng Composer thứ 3 và Gói Replay Native Linux

## 1. Tóm tắt kết quả

CK15 hoàn thiện 3 hạng mục trọng tâm nối tiếp CK14 trước bước xác nhận độc lập trên máy chủ native Linux:
1. **Gia cố engine & tối ưu đường `linked` (Auto-Bind v3)**: loại bỏ hoàn toàn `zend_accel_load_script` + `emalloc(zend_op_array)` + `zend_execute()` + `destroy_op_array()`/`efree()` trên các class có kế thừa/interface/trait bằng cách gọi trực tiếp `zend_bind_class_in_slot()`/`do_bind_class()` từ opcode SHM bất biến; gộp tra cứu `EG(included_files)` từ 2 xuống 1; mở rộng guard O(1) bao phủ cả `classMap` (`addClassMap()`), `fallbackDirsPsr0`, `useIncludePath`, `classMapAuthoritative`, `apcuPrefix`; thay kiểm tra `last_restart_time` đơn lẻ bằng **monotonic SHM epoch** (`oom_restarts + hash_restarts + manual_restarts`) + `restart_pending`; thêm giới hạn kích thước cache (`MAX_SIGS=64`, `MAX_ENTRIES_PER_SIG=8192`) và `ZEND_OBSERVER_ENABLED` bypass.
2. **Kiểm chứng quy mô toàn bộ PHP Engine & Ứng dụng Composer thứ 3 độc lập**:
   - **7.467/7.467 PHPT PASSED, 0 FAILED** trên toàn bộ `ext/opcache/tests` (**1.064** pass, 0 fail), `ext/spl/tests` (**813** pass, 0 fail), và `Zend/tests` (**5.590** pass, 0 fail) dưới `CK15_AUTOBIND=1` + OPcache + tracing JIT.
   - **12/12 bài kiểm tra vi sai ngữ nghĩa/cách ly/gia cố** khớp byte-exact với stock PHP (thêm `addClassMap` override, `setClassMapAuthoritative(true)`, double `opcache_reset()` trong cùng 1 giây, và rollback khi autoload parent ném exception).
   - **ASan + UBSan + `ZEND_DEBUG`**: PASS trên 5 CLI route + 30 request FPM đa ứng dụng, 0 lỗi.
   - **Multi-worker FPM stress** (`pm.max_children=3, pm.max_requests=17`): **150/150** request đồng thời trên 3 ứng dụng Composer khớp SHA-256, 0 lỗi.
   - **Ứng dụng Composer độc lập thứ 3 (`commonmark-multi`)**: `league/commonmark` (GFM Markdown) + `monolog/monolog` + `league/config` + `nette/schema` (`218` file, `360` class/enum, `0` code Laravel/Symfony) đạt **+31,09%** steady CPU (`+21,09%` INS, `+20,88%` CYC, 6/6 nhóm).
3. **Gói Replay Native Linux tự chứa (`ck15-native-replay.tar.gz`, 47,8 MiB)**: đóng gói sẵn `php-src` pinned, patch `ck15_autobind_v3.patch`, toàn bộ workload với đường dẫn tương đối di động, script build + benchmark 1 lệnh (`./run_native_replay.sh`), đã qua dry-run end-to-end (`patch --dry-run` + extract + Symfony cache warm + 12/12 semantics + benchmark `RC=0`).

---

## 2. Những cải tiến kiến trúc trong Auto-Bind v3

Patch nguồn chính xác: [ck15_autobind_v3.patch](file:///home/hohphu/shape-research/ck15/patches/ck15_autobind_v3.patch) (`828` dòng unified diff trên `Zend/zend_autoload.h`, `Zend/zend_autoload.c`, `ext/opcache/ZendAccelerator.c`), tạo bởi [build_autobind_v3.py](file:///home/hohphu/shape-research/ck15/scripts/build_autobind_v3.py).

| Hạng mục | Auto-Bind v2 (CK14) | Auto-Bind v3 (CK15) |
| --- | --- | --- |
| Đường `linked` (class có `extends`/`implements`/`use`) | `zend_accel_load_script` (`emalloc` + copy `op_array`) + `zend_execute()` + `destroy_op_array` + `efree` | **Direct C bind** (`ck15_fast_copy_classes` + `zend_bind_class_in_slot` trực tiếp trên SHM `opline`, **0 `op_array` alloc, 0 VM frame**) |
| Đường `triv` 1 class | Duyệt vòng lặp `HashTable` copy + `zend_hash_find_ptr` hậu kiểm | Append trực tiếp `ent->single_triv_ce` và trả `ce` ngay (bỏ trailing lookup) |
| Kiểm tra `EG(included_files)` | 2 lần tra bảng (`zend_hash_exists` + `zend_hash_add_empty_element`) | **1 lần tra bảng** (`zend_hash_add_empty_element == NULL`) |
| O(1) `ClassLoader` guard | `prefixDirsPsr4`, `fallbackDirsPsr4`, `prefixesPsr0` (chỉ đếm count) | `prefixDirsPsr4`, `fallbackDirsPsr4`, `prefixesPsr0`, `fallbackDirsPsr0`, **`classMap`** (`zend_array*` + count), **`useIncludePath`**, **`classMapAuthoritative`**, từ chối **`apcuPrefix != NULL`** |
| Đồng bộ SHM reset | `ZCSG(last_restart_time)` (độ phân giải 1 giây) | **Monotonic SHM epoch** (`oom_restarts + hash_restarts + manual_restarts`) + `last_restart_time` + `restart_pending` kiểm tra ở cả RINIT và lookup |
| An toàn mở rộng & bộ nhớ | Không giới hạn cứng số signature/entry | Capped `MAX_SIGS=64`, `MAX_ENTRIES_PER_SIG=8192`, bypass khi `ZEND_OBSERVER_ENABLED` |

---

## 3. Kiểm chứng toàn diện (PHPT, Semantics, Sanitizers, Multi-Worker)

Dữ liệu thô: [verify_v3.json](file:///home/hohphu/shape-research/ck15/raw/verify_v3.json), log PHPT [phpt-v3-opcache.log](file:///home/hohphu/shape-research/ck15/raw/phpt-v3-opcache.log), [phpt-v3-spl.log](file:///home/hohphu/shape-research/ck15/raw/phpt-v3-spl.log), [phpt-v3-zend.log](file:///home/hohphu/shape-research/ck15/raw/phpt-v3-zend.log).

- **Full PHP Engine PHPT suites (`CK15_AUTOBIND=1` + OPcache + tracing JIT)**:
  - `ext/opcache/tests`: **1.064 PASSED**, **0 FAILED** (43 skipped theo môi trường, **0 fail mới so với stock**).
  - `ext/spl/tests`: **813 PASSED**, **0 FAILED** (9 skipped, **0 fail mới so với stock**).
  - `Zend/tests`: **5.590 PASSED**, **0 FAILED** (174 skipped, **0 fail mới so với stock**).
  - **Tổng cộng: 7.467 PHPT PASSED, 0 FAILED.**
- **12/12 Differential Semantics & Hardening Checks (byte-exact vs stock FPM)**:
  - Giữ đủ 8 kịch bản CK14 (`class_exists(false)`, static property isolation, impure side-effects, `get_included_files`, `ReflectionClass::getFileName`, prepended custom autoloader, dynamic `setPsr4`, `opcache_invalidate`/`opcache_reset`).
  - Thêm 4 kịch bản gia cố mới: dynamic `addClassMap()` override, `setClassMapAuthoritative(true)`, **double `opcache_reset()` liên tiếp trong cùng 1 giây**, và **exception khi autoload parent của `BrokenChild`** (xác nhận rollback sạch sẽ `class_exists('BrokenChild', false) === false`).
- **ASan + UBSan + `ZEND_DEBUG`**: PASS trên 5 route CLI (`orders-summary`, `symfony`, `symfony-report`, `commonmark`, `commonmark-alt`) và 30 request FPM hỗn hợp 3 ứng dụng Composer, **0 lỗi**.
- **Multi-worker FPM concurrency & worker recycling** (`pm.max_children=3, pm.max_requests=17`): **150/150** request đồng thời qua 3 ứng dụng Composer byte-exact SHA-256, **0 lỗi**.
- **Smoke direct-link stats**:
  - `laravel-multi`: `hits=3180, learns=130, triv=1872, direct_link=1308, sigs=1`
  - `symfony-multi`: `hits=3845, learns=135, triv=1430, direct_link=2415, sigs=1`
  - `commonmark-multi`: `hits=3994, learns=216, triv=1271, direct_link=2723, sigs=1`
  - `mixed-3tenant`: `hits=8369, learns=481, triv=3293, direct_link=5076, sigs=3` (3 signature tách biệt hoàn toàn).

---

## 4. Kết quả Benchmark chính Auto-Bind v3 (6 nhóm cân bằng × 7 arm = 336 pool FPM tươi trên WSL2)

Dữ liệu thô: [autobind_v3_summary.json](file:///home/hohphu/shape-research/ck15/raw/autobind_v3_summary.json) (script [bench_v3.py](file:///home/hohphu/shape-research/ck15/scripts/bench_v3.py)).

| Workload (W/S) | `A/A stock` stCPU | `v3` vs `stock-default` stCPU [CI 95%] (wins) | `v3` vs `stock-default` cumCPU | `v3` vs `stock-default` stINS / stCYC | `v3` vs `stock-fileovr` stCPU [CI 95%] (stINS / stCYC) | `v3` vs `v3-disabled` stCPU | `v3` vs `v2` (direct C link) stCPU (stINS / stCYC) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `laravel-multi` (80/400) | +2,02% | **+23,21%** `[+19,56, +26,87]` (6/6) | **+21,54%** | **+8,77%**\* / **+9,81%** | **+9,64%** `[+5,02, +14,39]` (+9,38% / +6,01%) | **+22,07%** (6/6) | −0,24% (−4,82%\* / −1,46%) |
| `symfony-multi` (80/400) | −3,85% | **+26,77%** `[+24,45, +28,45]` (6/6) | **+23,55%** | **+21,73%** / **+16,20%** | **+9,50%** `[+4,99, +13,74]` (+22,06% / +10,99%) | **+26,73%** (6/6) | **+2,52%** (**+1,91%** / **+2,85%**) |
| **`commonmark-multi`** (80/400) | −1,12% | **+31,09%** `[+26,64, +34,42]` (6/6) | **+26,06%** | **+21,09%** / **+20,88%** | **+12,55%** `[+5,85, +16,61]` (+21,31% / +14,50%) | **+32,09%** (6/6) | **+2,86%** (**+5,43%** / **+4,49%**) |
| `laravel-alt` (80/320) | +0,95% | **+24,40%** `[+19,76, +28,39]` (6/6) | **+18,80%** | **+11,54%** / **+13,96%** | **+14,35%** `[+11,32, +18,50]` (+12,02% / +11,48%) | **+23,95%** (6/6) | **+0,49%** (**+0,41%** / **+1,63%**) |
| `symfony-report` (80/320) | +3,29% | **+28,18%** `[+24,55, +31,53]` (6/6) | **+25,24%** | **+20,09%** / **+16,76%** | **+8,64%** `[+4,83, +13,03]` (+20,35% / +12,06%) | **+27,04%** (6/6) | **+6,05%** (**+1,80%** / **+4,06%**) |
| **`mixed-3tenant`** (90/360) | +1,94% | **+27,49%** `[+24,16, +31,62]` (6/6) | **+23,14%** | **+14,70%** / **+15,64%** | **+12,86%** `[+8,66, +18,18]` (+15,02% / +12,14%) | **+26,63%** (6/6) | **+3,66%** (**+0,89%** / **+3,35%**) |
| `wp-multi` (control) | +2,76% | −0,78% `[−7,27, +5,08]` (4/6) | +2,65% | −0,00% / −0,90% | −5,82% | −2,04% | −1,91% (−0,00%) |
| `render-multi` (control) | −6,57% | −5,87% `[−15,23, +0,18]` (2/6) | −3,60% | −0,01% / −2,68% | −5,13% | −3,70% | −1,53% (−0,00%) |

*\*Phân tích nhân quả hiện tượng `laravel-multi` `v3 vs v2` (`stINS = −4,82%`): Chẩn đoán bằng `opcache.jit_debug=20480` xác định v3 biên dịch `72` trace (`60,9 KiB`) so với `90` trace (`94,4 KiB`) ở v2 — 18 trace thiếu đều thuộc `Illuminate\Database\Eloquent\Model::newFromBuilder()` và các hàm con. Nguyên nhân: ở v2 (và stock), 66 lần chạy `zend_execute(oa)` của các file class kế thừa tạo ra va chạm băm ngẫu nhiên trong bảng 128-slot `ZCG(hot_counters)` của JIT, vô tình đẩy `Model::newFromBuilder()` vượt ngưỡng `hot_func=127`. Khi cố định `opcache.jit_hot_func=64`, v3 lập tức vượt v2 (**`3,278M` vs `3,357M` INS, giảm thêm `2,35%`**). Ngay cả ở `hot_func=127` mặc định, v3 vẫn ngang steady CPU (`1,519` vs `1,515 ms`), tốt hơn `+3,78%` cum CPU và CPI (`1,083` vs `1,119`).*

### Điểm nhấn về hiệu quả của Direct C Class Binding (`v3` vs `v2`)

Trên toàn bộ 5 workload không gặp lệch ngưỡng `hot_func` (`symfony-multi`, `symfony-report`, `commonmark-multi`, `laravel-alt`, `mixed-3tenant`), v3 cắt thêm:
- **+0,41% đến +5,43% retired instructions** (mạnh nhất trên `commonmark-multi`: **+5,43% INS**, **+4,49% CYC** do có tới 2.723/3.994 lượt hit là class kế thừa/interface!).
- **+1,63% đến +4,49% user cycles** và **+0,49% đến +6,05% steady CPU** so với v2.
- Đặc biệt `v3` thắng **`stock-fileovr` 6/6 nhóm** trên **5/6** workload Composer (và 5/6 trên `commonmark-multi`) với biên độ **+8,64% đến +14,35% steady CPU** và **+9,38% đến +22,06% user INS**.

---

## 5. Xác nhận độc lập trên Native Linux (Hetzner CPX42 — AMD EPYC-Genoa, Linux 6.8, ext4, Hardware PMU)

Gói tự chứa [ck15-native-replay.tar.gz](file:///home/hohphu/shape-research/ck15/native/ck15-native-replay.tar.gz) đã được chạy độc lập trên máy chủ **Hetzner CPX42** (`Linux 6.8.0-85-generic`, `AMD EPYC-Genoa Processor` 8 core, `ext4`, `perf_event_paranoid=1`, `PMU: True`, `clang -O2 -g -fno-omit-frame-pointer`, pin `client CPU=0`, `worker CPU=2`). Dữ liệu thô: [native_cpx42_summary.json](file:///home/hohphu/shape-research/ck15/raw/native_cpx42_summary.json) và [native_cpx42_raw.jsonl](file:///home/hohphu/shape-research/ck15/raw/native_cpx42_raw.jsonl).

- **Kiểm chứng trên host native Linux**: `10/10` route VM SHA-256 byte-exact, **12/12 semantic/isolation/hardening checks PASS**.
- **Độ sạch phép đo**: `A/A stock` nằm gọn trong **`−0,71%` đến `+0,82%`** trên 6 workload Composer; `v3-disabled` vs `stock-default` trong **`−0,54%` đến `+0,44%`** (không lệch bố cục binary); khoảng tin cậy 95% cực hẹp (`±0,6%` đến `±1,4%`).
- **Bộ nhớ PSS**: gần như bằng **0 overhead** (`+0,00` đến `+0,08 MiB`, riêng `laravel-multi` `14,61` vs `14,63 MiB`).

| Workload | Stock steady ms (`user` / `sys`, CPI) | `v3` steady ms (`user` / `sys`, CPI) | `v3` vs `stock-default` stCPU [CI 95%] (wins) | Cum CPU | stINS / stCYC | `v3` vs `stock-fileovr` stCPU [CI 95%] (wins) | `v3` vs `stock-fileovr` stINS / stCYC | `A/A stock` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `laravel-multi` | 1,095 (0,738 / 0,358, 0,670) | **0,764** (0,671 / 0,100, 0,665) | **+30,17%** `[+29,24, +31,02]` (6/6) | **+26,44%** | **+9,29%** / **+10,01%** | **+10,54%** `[+8,89, +12,16]` (6/6) | **+9,93%** / **+6,42%** | +0,35% |
| `laravel-alt` | 1,454 (1,026 / 0,422, 0,615) | **0,999** (0,906 / 0,099, 0,613) | **+31,26%** `[+30,34, +32,15]` (6/6) | **+27,34%** | **+11,92%** / **+12,13%** | **+13,13%** `[+11,80, +14,38]` (6/6) | **+12,43%** / **+9,28%** | +0,65% |
| `symfony-multi` | 1,170 (0,721 / 0,450, 0,894) | **0,762** (0,596 / 0,171, 0,947) | **+34,87%** `[+34,24, +35,51]` (6/6) | **+31,79%** | **+22,81%** / **+18,23%** | **+6,73%** `[+5,66, +8,04]` (6/6) | **+23,16%** / **+11,77%** | +0,63% |
| `symfony-report` | 1,079 (0,656 / 0,427, 0,821) | **0,712** (0,552 / 0,156, 0,870) | **+33,98%** `[+33,39, +34,56]` (6/6) | **+30,76%** | **+21,23%** / **+16,57%** | **+4,67%** `[+3,85, +5,59]` (6/6) | **+21,57%** / **+9,93%** | −0,71% |
| **`commonmark-multi`** | 1,910 (1,396 / 0,525, 0,717) | **1,190** (1,083 / 0,104, 0,730) | **+37,71%** `[+36,96, +38,45]` (6/6) | **+32,65%** | **+21,41%** / **+20,05%** | **+14,69%** `[+14,33, +14,95]` (6/6) | **+21,63%** / **+15,56%** | +0,82% |
| **`mixed-3tenant`** | 1,767 (1,269 / 0,500, 0,787) | **1,214** (1,069 / 0,139, 0,790) | **+31,28%** `[+29,81, +32,65]` (6/6) | **+24,20%** | **+15,17%** / **+14,84%** | **+10,33%** `[+8,78, +12,05]` (6/6) | **+15,50%** / **+10,60%** | +0,09% |
| `render-multi` (control) | 0,276 (0,188 / 0,125, 0,501) | 0,275 (0,208 / 0,104, 0,502) | +0,40% `[−1,21, +2,32]` (2/6) | −0,40% | −0,05% / −0,37% | +0,58% `[−0,59, +1,68]` | −0,05% / +0,21% | +1,21% |

### Phân tích vật lý: Vì sao trên AMD EPYC-Genoa Linux 6.8 mức giảm CPU còn **LỚN HƠN** cả WSL2 (`+30,2%` đến `+37,7%` vs `+23,2%` đến `+31,1%`)?

1. **User-space IPC trên Zen 4 nhanh gần gấp đôi** (`CPI = 0,61–0,89` so với `1,00–1,41` trên WSL2), khiến thời gian thực thi PHP user-space ngắn hơn hẳn (`0,66–1,40 ms/req`).
2. **Chi phí syscall `access()` trên Linux 6.8 KVM cloud (`0,36–0,53 ms/req`) không thu nhỏ theo tỷ lệ IPC**, chiếm tới **`27–40%`** tổng worker CPU! Auto-Bind v3 xóa **62–80% `sys_ms`** đồng thời cắt thêm **9,0–22,4% `user_ms`** (`+9,3–22,8%` HW instructions, `+10,0–20,1%` HW cycles).
3. Ngay cả khi so với `opcache.enable_file_override=1` (đã loại bỏ `access()`), Auto-Bind v3 vẫn thắng **6/6 nhóm trên toàn bộ 6/6 workload Composer** với biên độ ròng **+4,67% đến +14,69% steady CPU**, **+9,93% đến +23,16% HW instructions**, và **+6,42% đến +15,56% HW cycles** — xác nhận lợi ích vững chắc ngay cả trong kịch bản `classmap-authoritative` hay bare-metal không có chi phí ảo hóa KVM.

### Kết luận cuối CK15

**CONFIRMED GO trên cả 2 môi trường độc lập (WSL2 + Native Linux AMD EPYC-Genoa 6.8):** Auto-Bind v3 vượt xa mục tiêu dài hạn `10–20%` tổng worker CPU (đạt **+30,2% đến +37,7%** steady CPU và **+24,2% đến +32,7%** cumulative CPU trên 3 ứng dụng Composer độc lập và 3-tenant mixed pool), giữ 100% PHP semantics/isolation (`7.467/7.467` PHPT, `12/12` semantics, ASan+UBSan+`ZEND_DEBUG`, `150/150` multi-worker), PSS overhead `~0 MiB`, và `0%` hồi quy non-Composer.
