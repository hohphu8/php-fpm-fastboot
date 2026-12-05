# CK13 · Phần CPU còn lại sau khi PHP tracing JIT đã ấm và trần khởi tạo framework theo request

**Quyết định chính: DỪNG mở rộng JIT admission (STOP) và chuyển trọng tâm sang chi phí khởi tạo framework lặp lại mỗi request.**

Sau khi OPcache và stock tracing JIT (`faf555d6c019e6f4325e1a03662eb15b37f42835`) đã hoàn toàn ấm (`0,00 ms` compiler CPU trong steady-state trên cả ba ứng dụng), phần `vm_handler` còn lại chiếm **22,76%** tổng worker CPU trên WordPress (`wp-multi`), **17,89%** trên Laravel (`laravel-multi`) và **16,21%** trên Symfony (`symfony-multi`), cộng thêm **2,15–5,47%** trong `zend_jit_func_trace_helper`. Can thiệp nhân quả 6 nhóm pool ghép cặp theo thời gian trên tập discovery và 4 nhóm trên tập held-out cho thấy:

1. **Mở rộng tracing JIT sang toàn bộ đuôi dài VM chưa biên dịch (`G2: S1_never_hot + S2a`)** giảm **4,6–15,4%** retired instructions trên cả 6 workload (3 discovery + 3 held-out), nhưng **CPI xấu đi +4,7% đến +12,0%** trên Laravel và Symfony do code footprint phình 5–20× (`92 → 493 KiB` Laravel, `18 → 343 KiB` Symfony, `766 → 3.281 KiB` WordPress). Cộng với **18–27% System CPU** và **14–22% native C extensions/builtins** ngoài tầm JIT, mức tiết kiệm steady-state worker CPU ròng chỉ khoảng **1–4%** (phần lớn CI chứa 0 hoặc trùng nhiễu A/A; discovery `laravel-multi` còn hồi quy **−3,47%** ở so sánh allow vs block cùng binary), còn **cumulative lifecycle CPU hồi quy −1,1% đến −31,6%** vì chi phí biên dịch.
2. **Tắt hot-counter helpers sau warm-up (`C1: g1-stop-only`)** có cơ chế thật và không phình code, khắc phục luôn lỗi engine không tắt counter khi cạn `max_exit_counters` trên WordPress, nhưng **trần cứng chỉ 2,2–5,5% tổng worker CPU** và mức tiết kiệm đo được ở cycles/CPU (`0–3,7%` Laravel/Symfony; ~`5%` ròng trên WP) không đủ cho mục tiêu 10–20%.
3. **Hướng chuyển đổi (Phase D — khởi tạo framework lặp lại mỗi request dù OPcache đã ấm)** có **trần CPU lớn hơn hẳn** trên cả ba framework: **17,2–20,0%** tổng CPU trên WordPress HTML/Search (`wp-load.php`, nạp lại 424 file / 429 class / 3.097 hàm), **56,6–93%** trên WordPress REST, **62,5–89,4%** tổng CPU (`56,6–74,5%` INS, `99–100%` System CPU) trên Laravel và **69,6–88,8%** tổng CPU (`66,0–71,4%` INS, `91,5–100%` System CPU) trên Symfony. Riêng các lệnh gọi hệ thống dò file (`access`/`newfstatat`) đã chiếm **95–169 syscall/request** trên Laravel/Symfony và **199–558** trên WordPress.

[Protocol đã khóa trước khi đo](../ck13/PROTOCOL.md) · [Patch can thiệp](../ck13/patches/ck13_intervention.patch) · [Tái lập CK13](../ck13/README.md)

---

## 1. Baseline stock tracing, hiệu chuẩn A/A và tách warm-up / steady-state

Cả 12/12 route trên bản sao riêng `ck13/build/site` khớp byte-for-byte với SHA-256 VM tham chiếu của CK11/CK12 ([vm-references.json](../ck13/raw/vm-references.json)). Trong 6 block cân bằng chạy nối tiếp (epoch độc lập, worker gắn CPU 4, client CPU 2, [aa-baseline.jsonl](../ck13/raw/aa-baseline.jsonl)):

| Workload discovery (W / S req) | Steady CPU/req (user / sys) | Ins/req · Cyc/req · CPI | JIT buffer | A/A steady CPU [95% CI] | A/A steady INS |
|---|---:|---:|---:|---:|---:|
| `wp-multi` (`home` + `search`, 30/30) | `121,3 ms` (`116,3` / `4,9 ms`, 4,0% sys) | `204,06M` · `240,97M` · `1,181` | `766 KiB` | `+0,94% [−21,60%, +23,03%]` | `−0,01%` |
| `laravel-multi` (`orders` + `summary`, 80/240) | `3,792 ms` (`2,944` / `0,833 ms`, 22,1% sys) | `4,05M` · `6,06M` · `1,497` | `92 KiB` | `−3,77% [−30,92%, +17,03%]` | `+0,01%` |
| `symfony-multi` (`symfony` + `alt`, 80/240) | `3,794 ms` (`2,792` / `1,007 ms`, 26,5% sys) | `3,08M` · `6,10M` · `1,982` | `18 KiB` | `+3,97% [−6,34%, +14,13%]` | `+0,00%` |

Phân tách warm-up vs steady-state bằng binary census riêng (`ck11/build/php-fpm-census`, [phase_a_lifecycle.json](../ck13/raw/phase_a_lifecycle.json)):

| Workload | Traces công bố (active steady) | Warm-up compile ms | Steady compile ms | Warm-up / Steady record ms | Steady C exits | Slots / Exits còn lại |
|---|---:|---:|---:|---:|---:|---:|
| `wp-multi` | `898` (`891`) | `711,58 ms` (`567` fail = `171,1 ms`) | `0,00 ms` | `24,90` / `8,56 ms` (`2.866` abort) | `2` | `125` / **`1`** |
| `laravel-multi` | `93` (`90`) | `63,88 ms` (`0` fail) | `0,00 ms` | `1,22` / `0,00 ms` (`0` abort) | `0` | `931` / `7.398` |
| `symfony-multi` | `15` (`14`) | `9,65 ms` (`0` fail) | `0,00 ms` | `5,51` / `0,00 ms` (`0` abort) | `0` | `1.009` / `8.062` |

---

## 2. Phase A · Bản đồ phần CPU còn lại sau khi tracing JIT đã ấm

Thu bằng `perf record -e cpu-clock:u -g --call-graph fp --user-regs=...` trên stock `php-fpm` kèm `opcache.jit_debug=16` và `ck13_opmap.so` (chỉ kích hoạt sau khi `perf` dừng). Gán **exclusive leaf** (không đếm hai lần caller + callee); nhân trọng số sampling period với `user/(user+sys)` trong chính cửa sổ đo để quy ra **% tổng worker CPU** ([phase_a_attribution.json](../ck13/raw/phase_a_attribution.json), [phase_b_diagnosis.json](../ck13/raw/phase_b_diagnosis.json)).

| Nhóm đường thực thi | Ứng dụng / route | CPU tuyệt đối/req | % tổng worker CPU | Số mẫu & phần chưa gán | Lý do nghi ngờ có phần chi phí loại được |
|---|---|---:|---:|---|---|
| **VM chưa từng hot (`S1_never_hot`)** | `laravel-multi` (`orders` / `summary`) | `0,346 ms` | **11,48%** | 5.411 mẫu; 72,8% VM map opline (`S4` chưa map = 4,85% worker) | `zend_jit_activate()` gọi `zend_jit_reset_counters()` mỗi request (`zend_jit.c:3990`); hàm gọi <127×/req không tích đủ heat dù còn 931 slot. Đuôi dài: 51 hàm = 50%, 195 hàm = 90%. |
| **VM chưa từng hot (`S1_never_hot`)** | `symfony-multi` (`symfony` / `alt`) | `0,482 ms` | **12,12%** | 6.776 mẫu; 77,4% VM map opline (`S4` chưa map = 3,66% worker) | Cùng cơ chế reset counter mỗi request; chỉ 15 trace publish (còn 1.009 slot). 36 hàm = 50%, 148 hàm = 90%. |
| **VM chưa hot + abort cạn exit (`S1 + S2a`)** | `wp-multi` (`home` / `search`) | `9,953 ms` (`4,40` + `5,55`) | **8,62%** (`3,81` + `4,81`) | 14.722 mẫu; 73,7% VM map opline (`S4` chưa map = 6,00% worker) | `S2a` (4,81%) bị chặn vì đụng `max_exit_counters=8192` ngay ở stock default; `S1` (3,81%) dưới ngưỡng. Thêm `S3_has_trace_still_vm` = **7,06%** (`8,15 ms`) ở nhánh chưa compile của hàm đã có trace (`WP_SQLite_Lexer::parse_keyword`, `WP_Query::get_posts`, `WP_Block::render`, `apply_filters`). |
| **JIT hot-counter helpers (`zend_jit_func_trace_helper`)** | `laravel` / `symfony` / `wp` | `0,165` / `0,171` / `2,479 ms` | **5,47%** / **4,29%** / **2,15%** | 100% map theo symbol (`jit_c_counter`) | Chạy ở mọi lần gọi hàm chưa compile. Trên Laravel/Symfony tốn nhiều CPU hơn cả `native_trace`. Trên WP vẫn chạy mãi vì `zend_jit_stop_counter_handlers()` chỉ gọi khi đầy trace slots (`zend_jit_trace.c:8268`), không gọi khi cạn exit counters. |
| **Engine HashTable (`zend_hash_find`, `destroy`, `dup`)** | `wp` / `laravel` / `symfony` | `19,74` / `0,336` / `0,459 ms` | **17,10%** / **11,15%** / **11,55%** | Provenance caller: WP `jit 9,0% / vm 7,9%`; Laravel `vm 8,6% / jit 2,4%`; Symfony `vm 10,4% / jit 1,0%` | Trên WP hơn nửa đến từ trace đã JIT (tra cứu bắt buộc). Trên Laravel/Symfony chủ yếu từ VM (`INIT_*CALL*`, lookup hàm/class/method). |
| **Engine MM/GC + Obj/Class/Call + Other Zend** | `wp` / `laravel` / `symfony` | `17,75` / `0,437` / `0,570 ms` | **15,39%** / **14,50%** / **14,36%** | Provenance: WP `vm 8,0% / jit 6,9%`; Laravel `vm 10,9% / jit 2,4%`; Symfony `vm 12,4% / jit 1,0%` | Pha trộn cấp phát bắt buộc (`_emalloc`/`_efree`) và resolve method/class/property (`zend_std_get_method`, `zend_lookup_class_ex`, `zend_do_link_class`). |
| **OPcache warm include / re-bind** | `wp` / `laravel` / `symfony` | `0,581` / `0,123` / `0,189 ms` | **0,50%** / **4,07%** / **4,74%** | Gần 100% từ VM (`INCLUDE_OR_EVAL`) | `persistent_compile_file`, `zend_accel_hash_find`, `accel_init_interned_string_for_php`, `zend_accel_inheritance_cache_get` lặp mỗi request dù OPcache đã ấm. |
| **Native JIT traces + stubs + JIT C other** | `wp` / `laravel` / `symfony` | `18,63` / `0,176` / `0,090 ms` | **16,14%** / **5,85%** / **2,26%** | `0,00%` `unmapped_jit` | Machine code đã biên dịch và đang chạy. |
| **Native builtins/ext + ext libs + libc** | `wp` / `laravel` / `symfony` | `25,78` / `0,600` / `0,840 ms` | **22,34%** / **19,87%** / **21,17%** | `native_ext_lib` (3,2–6,1%) thiếu FP nên caller unresolved | Công việc C bắt buộc (SQLite3, PCRE2, JSON, `in_array`, `array_merge`, `php_stat`, `memcpy`). |
| **System CPU (kernel)** | `wp` / `laravel` / `symfony` | `4,16` / `0,639` / `1,011 ms` | **3,61%** / **21,19%** / **25,44%** | Từ `/proc/<pid>/stat` ticks | Syscall kernel — ngoài phạm vi JIT. |

---

## 3. Phase B · Cơ chế kiểm chứng được và trần theo tổng worker CPU

Đối chiếu source pin và census chỉ ra **hai cơ chế động cơ cụ thể** cho phần VM + counter còn lại:

1. **Nhóm `G1` — Post-warmup hot-counter overhead (`zend_jit_func_trace_helper`)**:
   - **Cơ chế**: `zend_jit_vm_helpers.c:497–507` thực thi trên mọi lần gọi hàm chưa có trace. Trên Laravel/Symfony, bộ đếm bị reset về `ZEND_JIT_COUNTER_INIT` mỗi request (`zend_jit.c:3990`) nên không bao giờ đạt ngưỡng; trên WordPress, `zend_jit_stop_counter_handlers()` chỉ kích hoạt khi `ZEND_JIT_TRACE_NUM >= max_root_traces` (`zend_jit_trace.c:8268`) mà bỏ qua trạng thái cạn `max_exit_counters` (`8.191/8.192`).
   - **Trần tuyệt đối theo tổng worker CPU**: `5,47%` (Laravel), `4,29%` (Symfony), `2,15%` + `~0,25%` recording vô ích = `~2,4%` (WordPress). Không phình code, nhưng dưới ngưỡng 10–20%.

2. **Nhóm `G2` — Đuôi dài hàm VM chưa biên dịch (`S1_never_hot` + `S2a_aborted_exit_budget`)**:
   - **Cơ chế**: 926 hàm ứng viên đã khóa trên discovery ([locked-g2-candidates.txt](../ck13/raw/locked-g2-candidates.txt): 464 WP, 260 Laravel, 235 Symfony) nằm trong vùng chưa từng chạm ngưỡng `hot_func=127` trong 1 request hoặc bị chặn bởi `max_exit_counters=8192`.
   - **Trần tuyệt đối theo tổng worker CPU**: bao hàm `S1+S2a` + phần tỷ lệ của `S4` + `jit_c_counter` + phần `from_vm` call/lookup: khoảng `20–26%` raw trên Laravel/Symfony và `14–25%` trên WordPress; giả định JIT cắt được một nửa chi phí này cho **trần lý thuyết ~7–13% tổng worker CPU trước chi phí biên dịch, CPI/I-cache và guards**.

---

## 4. Phase C · Can thiệp nhân quả nhỏ nhất (Discovery 6 nhóm & Held-out 4 nhóm)

Dùng binary thực nghiệm cô lập [php-fpm-ck13](../ck13/build/php-fpm-ck13) ([ck13_intervention.patch](../ck13/patches/ck13_intervention.patch)) với hai cơ chế trực giao: `CK13_STOP_AFTER=W` gọi `zend_jit_stop_counter_handlers()` sau warm-up (`G1`), và `CK13_BLOCK_FILE` + `CK13_LOOKUP_ONLY=0|1` cho phép vs chặn admission đúng 926 hàm `G2` đã khóa trên cùng binary và cùng ngân sách (`hot_func=2, hot_loop=2, max_root_traces=4096, max_exit_counters=32768`).

### 4.1 Kiểm chứng coverage ở epoch chẩn đoán riêng ([phase_c_diagnostic.json](../ck13/raw/phase_c_diagnostic.json))

| Workload | Arm | Traces (Code KiB) | Native %user | VM %user | Counter %user | Steady INS/req | Block hits |
|---|---|---:|---:|---:|---:|---:|---:|
| `wp-multi` | `stock-default` | `898` (`744 KiB`) | `15,5%` | `23,3%` | `2,4%` | `204,05M` | — |
| `wp-multi` | `g1-stop-only` | `898` (`744 KiB`) | `14,9%` | `24,5%` | **`0,1%`** | `203,56M` | `0` |
| `wp-multi` | `g2-allow` | `4.066` (`3.218 KiB`) | **`24,6%`** | **`12,6%`** | **`0,0%`** | **`187,69M`** | `4.423` (lookup-only) |
| `wp-multi` | `g2-block` | `2.715` (`1.700 KiB`) | `17,6%` | `21,4%` | `0,0%` | `205,12M` | `598` (blocked) |
| `laravel-multi` | `stock-default` | `93` (`89 KiB`) | `7,0%` | `21,9%` | `6,5%` | `4,05M` | — |
| `laravel-multi` | `g1-stop-only` | `93` (`89 KiB`) | `7,8%` | `26,2%` | **`1,0%`** | `4,02M` | `0` |
| `laravel-multi` | `g2-allow` | `532` (`486 KiB`) | **`11,8%`** | **`13,9%`** | **`0,3%`** | **`3,50M`** | `441` (lookup-only) |
| `laravel-multi` | `g2-block` | `254` (`160 KiB`) | `8,5%` | `23,8%` | `0,1%` | `3,97M` | `249` (blocked) |
| `symfony-multi` | `stock-default` | `15` (`15 KiB`) | `2,3%` | `23,1%` | `6,5%` | `3,08M` | — |
| `symfony-multi` | `g1-stop-only` | `15` (`15 KiB`) | `3,4%` | `25,8%` | **`0,2%`** | `3,05M` | `0` |
| `symfony-multi` | `g2-allow` | `390` (`338 KiB`) | **`11,3%`** | **`11,9%`** | **`0,0%`** | **`2,73M`** | `436` (lookup-only) |
| `symfony-multi` | `g2-block` | `111` (`59 KiB`) | `3,5%` | `25,7%` | `0,0%` | `3,04M` | `216` (blocked) |

Can thiệp thực sự thay đổi đúng tập trace, giảm mẫu VM còn khoảng một nửa, xóa mẫu counter về ~0%, và `g2-block` khôi phục gần toàn bộ lượng instructions về mức baseline.

### 4.2 Kết quả đo hiệu năng ghép cặp theo thời gian (6 nhóm discovery · 4 nhóm held-out)

Không có probe, `perf`, hay `jit_debug` trong các epoch chấm điểm; 6 master FPM độc lập luân phiên theo lát cắt trên CPU 4. Dấu dương (+) = tiết kiệm so với control ([phase_c_summary.json](../ck13/raw/phase_c_summary.json), [phase_c_heldout_summary.json](../ck13/raw/phase_c_heldout_summary.json)).

| Workload (tập) | So sánh | Steady CPU saving [95% CI] | Cum CPU saving [95% CI] | Steady INS | Steady CYC | CPI (`ctrl → trt`) | JIT KiB (`ctrl → trt`) |
|---|---|---:|---:|---:|---:|---:|---:|
| **`wp-multi`** (disc, 6g) | `aa-stock` vs `stock` | `+9,23% [−1,50, +19,20]` | `+3,82% [−7,42, +14,14]` | `−0,00%` | `+3,26%` | `1,107 → 1,067` | `766 → 766` |
| | `g1-stop-only` vs `stock` | `+15,55% [+5,07, +28,81]` | `+8,61% [−1,17, +19,42]` | `+0,27%` | `+8,86%` | `1,107 → 1,007` | `766 → 766` |
| | `g2-allow-nostop` vs `stock` | `+9,19% [+4,03, +15,63]` | **`−13,94% [−23,11, −6,52]`** | `+7,87%` | `+7,38%` | `1,107 → 1,107` | `766 → 3.282` |
| | `g2-allow` vs `g2-block` | `+7,31% [−1,92, +13,16]` | `−5,41% [−12,99, +2,29]` | `+8,48%` | `+4,26%` | `1,017 → 1,063` | `1.726 → 3.282` |
| **`laravel-multi`** (disc, 6g) | `aa-stock` vs `stock` | `−2,38% [−6,43, +1,63]` | `−3,68% [−8,75, +1,48]` | `−0,01%` | `−0,91%` | `1,504 → 1,518` | `92 → 92` |
| | `g1-stop-only` vs `stock` | `+3,55% [−1,67, +9,20]` | `−0,46% [−7,77, +6,42]` | `+0,91%` | `+3,67%` | `1,504 → 1,463` | `92 → 92` |
| | `g2-allow-nostop` vs `stock` | **`+1,48% [−3,72, +5,60]`** | **`−11,65% [−20,23, −2,81]`** | **`+13,58%`** | `+5,98%` | **`1,504 → 1,633`** | `92 → 493` |
| | `g2-allow` vs `g2-block` | **`−3,47% [−12,44, +3,46]`** | **`−8,28% [−12,58, −3,61]`** | **`+11,89%`** | `+4,11%` | **`1,535 → 1,667`** | `165 → 493` |
| **`symfony-multi`** (disc, 6g) | `aa-stock` vs `stock` | `+2,36% [−1,85, +6,08]` | `+4,79% [+0,15, +8,97]` | `+0,01%` | `+0,31%` | `2,116 → 2,109` | `18 → 18` |
| | `g1-stop-only` vs `stock` | `+2,49% [−3,53, +7,66]` | `+5,24% [+2,35, +7,75]` | `+0,96%` | `+2,05%` | `2,116 → 2,094` | `18 → 18` |
| | `g2-allow-nostop` vs `stock` | `+5,34% [+2,83, +7,33]` | `+0,86% [−3,75, +5,22]` | **`+11,30%`** | `+4,46%` | **`2,116 → 2,280`** | `18 → 343` |
| | `g2-allow` vs `g2-block` | **`+1,23% [−5,73, +5,53]`** | **`−4,97% [−10,90, −0,34]`** | **`+10,03%`** | `+2,16%` | **`2,120 → 2,304`** | `63 → 343` |
| **`wp-rest`** (held-out, 4g) | `aa-stock` vs `stock` | `+6,33% [−7,34, +19,79]` | `+10,51% [+0,62, +16,84]` | `+0,01%` | `+2,31%` | `1,100 → 1,065` | `774 → 774` |
| | `g2-allow` vs `stock` | `+9,36% [−2,26, +23,48]` | **`−29,18% [−44,96, −16,31]`** | `+4,59%` | `+5,70%` | `1,100 → 1,080` | `774 → 3.578` |
| **`laravel-alt`** (held-out, 4g) | `aa-stock` vs `stock` | `−4,12% [−18,23, +3,41]` | `−0,99% [−8,37, +5,83]` | `−0,01%` | `−2,52%` | `1,369 → 1,408` | `67 → 67` |
| | `g2-allow-nostop` vs `stock` | **`−3,28% [−9,92, +4,02]`** | `−5,47% [−13,48, +2,48]` | **`+15,38%`** | `+5,26%` | **`1,369 → 1,533`** | `67 → 452` |
| | `g2-allow` vs `stock` | `+3,63% [−1,66, +8,66]` | `−1,42% [−5,52, +0,76]` | `+15,41%` | `+9,41%` | `1,369 → 1,464` | `67 → 452` |
| **`symfony-report`** (held-out, 4g) | `aa-stock` vs `stock` | `+6,35% [−3,17, +17,90]` | `+5,62% [−1,48, +14,63]` | `−0,00%` | `+3,56%` | `1,883 → 1,828` | `12 → 12` |
| | `g2-allow-nostop` vs `stock` | **`+1,52% [−3,92, +7,40]`** | **`−12,12% [−14,59, −9,71]`** | **`+11,45%`** | `+3,51%` | **`1,883 → 2,050`** | `12 → 291` |
| | `g2-allow` vs `stock` | `+8,21% [+1,96, +13,31]` | `−1,12% [−4,09, +2,66]` | `+11,48%` | `+7,59%` | `1,883 → 1,972` | `12 → 291` |

**Giải thích cơ chế bác bỏ (vì sao giảm 11–15% instructions nhưng không giảm được 10–20% CPU):**
- Đuôi dài VM trải phẳng trên **148–403 hàm** (`90%` mẫu VM). Khi ép tracer biên dịch 390–4.066 trace, vùng mã thực thi tăng 5–20× (`+5,3 MiB` PSS trên WP), khiến **CPI tăng +4,7% đến +12,0%** trên mọi route Laravel và Symfony — nuốt mất hơn một nửa mức giảm instructions ngay ở mức user cycles (`+2,2%` đến `+6,0%` cycles).
- Phần còn lại bị pha loãng bởi **18–27% System CPU** và **14–22% native C extensions/builtins** không chịu ảnh hưởng bởi JIT, đẩy mức tiết kiệm steady-state worker CPU về khoảng **1–4%** (trùng nhiễu A/A hoặc âm), trong khi **chi phí biên dịch làm hồi quy toàn vòng đời −1% đến −32%**.
- Do đó, **cổng Phase D đóng hoàn toàn hướng mở rộng JIT admission** (không xây prototype JIT mới, không lặp lại chỉnh ngưỡng/quota).

---

## 5. Phase D · Chuyển hướng: Đo trần chi phí khởi tạo framework lặp lại mỗi request (OPcache + JIT ấm)

Theo đúng cổng quyết định khi dừng mở rộng JIT, tiến hành đo chi phí khởi tạo framework lặp lại mỗi request dưới **stock tracing JIT ấm + OPcache ấm** bằng ba nguồn độc lập:
1. **Tách pha trực tiếp & PMU trên WordPress** (`wp-load.php` vs `wp()` vs `template-loader.php` / `rest_do_request()`),
2. **Phép đo trần độ dốc – giao điểm (slope–intercept PMU/CPU)**: so sánh 1× bootstrap + 1× dispatch với 1× bootstrap + 11× dispatch (tạo mới `Request`, `PDO`, `Model`, `JsonResponse` ở mỗi lần dispatch, xác minh SHA-256 giống hệt VM) để tách chi phí khởi tạo + nạp file/autoload + dựng metadata khỏi chi phí phục vụ route biên ([phase_d_init_ceiling.json](../ck13/raw/phase_d_init_ceiling.json)),
3. **Kiểm đếm syscall trên FPM ấm** bằng chênh lệch `strace -f -c` ([phase_d_syscalls.py](../ck13/scripts/phase_d_syscalls.py)) và **phân rã trực tiếp profile Phase A** ([phase_d_profile_reslice.json](../ck13/raw/phase_d_profile_reslice.json)).

### 5.1 Bảng trần chi phí khởi tạo mỗi request (OPcache ấm + stock tracing JIT ấm)

| Ứng dụng / Route | Toàn bộ 1 req (`CPU · INS · CYC`) | Trần khởi tạo lặp lại (`% CPU · % INS · % CYC · % SYS`) | Chi phí route biên (`CPU · INS`) | File · Class · Hàm user nạp/bind mỗi req | Syscalls/req (dò file `access`/`newfstatat`/`openat`) |
|---|---:|---:|---:|---:|---:|
| **WordPress `home`** (`/`) | `91,5 ms` · `193,3M` · `215,7M` | `wp-load.php` riêng: **`20,0%` wall/ru_cpu** (`12,6 ms`), **`20,1%` INS** (`39,0M`), `17,4%` CYC *(chưa tính `WP_Theme_JSON` trong render)* | Query `4,1 ms` + Render `46,3 ms` | `432` file (`424` boot) · `429` class · `3.098` hàm | `1.336` (**`558`** fs probe, `279 fcntl`, `171 mprotect`) |
| **WordPress `search`** (`/?s=inventory`) | `59,0 ms` · `215,1M` · `176,0M` | `wp-load.php` riêng: **`17,2%` wall/ru_cpu** (`11,0 ms`), **`18,1%` INS** (`39,0M`), `21,3%` CYC | Query `5,0 ms` + Render `48,2 ms` | `433` file (`424` boot) · `429` class · `3.098` hàm | — |
| **WordPress `rest`** (`/?rest_route=...`) | `21,6–35,0 ms` · `71,0M` · `61,8M` | `wp-load.php`: **`56,6%`** (`54,9%` INS); slope–intercept gồm lazy REST schema: **`94,6%` INS · `96,8%` CYC** | **`0,44–1,08 ms`** · `3,82M` INS | `424` file · `429` class · `3.098` hàm | `632` (**`199`** fs probe, `199 fcntl`, `143 mprotect`) |
| **Laravel `orders`** (`/orders/3`) | `4,183 ms` · `6,10M` · `8,01M` | **`62,5%` CPU** (`2,61 ms`) · **`56,6%` INS** · **`58,5%` CYC** · **`99,5%` SYS** | `1,570 ms` · `2,64M` INS | `167` file · `276` class · `136` hàm | `206` (**`171`** fs probe, gồm **`169 access`**) |
| **Laravel `orders-summary`** (`/summary/east`) | `1,773 ms` · `1,72M` · `2,93M` | **`89,4%` CPU** (`1,59 ms`) · **`74,5%` INS** · **`84,1%` CYC** · **`~100%` SYS** | `0,187 ms` · `0,44M` INS | `108` file · `240` class · `136` hàm | `129` (**`97`** fs probe, gồm **`95 access`**) |
| **Symfony `CatalogKernel`** (`/orders/west`) | `2,011 ms` · `2,98M` · `4,49M` | **`69,6%` CPU** (`1,40 ms`) · **`71,4%` INS** · **`72,3%` CYC** · **`91,5%` SYS** | `0,611 ms` · `0,85M` INS | `166` file · `294` class · `3` hàm | `210` (**`165`** fs probe: **`145 access`**, `16 newfstatat`) |
| **Symfony `SummaryKernel`** (`/summary`) | `3,029 ms` · `3,06M` · `5,82M` | **`88,8%` CPU** (`2,69 ms`) · **`66,0%` INS** · **`84,4%` CYC** · **`~100%` SYS** | `0,340 ms` · `1,04M` INS | `159` file · `289` class · `3` hàm | `203` (**`158`** fs probe: **`138 access`**, `16 newfstatat`) |

*Ghi chú phạm vi đo trần*: Phép đo slope–intercept trên Laravel/Symfony tính tổng chi phí từ đầu request tới khi framework hoàn tất nạp class, dựng container/router/kernel và khởi tạo lazy services lần đầu. Đây là **cận trên (ceiling)** chứ chưa phải mức tiết kiệm đạt được ngay mà không cần xử lý ngữ nghĩa/isolation.

### 5.2 Phân tách metadata bất biến so với request state bắt buộc phải tái tạo

| Tầng chi phí lặp lại mỗi request | Thành phần đo thấy trong profile & syscall | Tỷ trọng trực tiếp trên tổng worker CPU | Bản chất: **Metadata bất biến** vs **Request state cần cô lập** |
|---|---|---|---|
| **1. Nạp script OPcache, dò file autoload và bind bảng class/hàm (tầng Engine)** | `access`/`newfstatat` (`95–169`/req Laravel/Symfony; `199–558` WP) + `persistent_compile_file`, `zend_accel_hash_find`, `zend_accel_inheritance_cache_get`, `zend_do_link_class`, `do_bind_function`, `zend_lookup_class_ex`, `Composer\Autoload\ClassLoader::*` | **~28–33%** tổng worker CPU trên Laravel/Symfony (gồm `6,8–7,3%` engine bind + `1,5–1,6%` ClassLoader PHP + phần lớn `21–25%` System CPU); **~2–4%** trên WP HTML (cao hơn ở REST) | **Bất biến** (khi mã nguồn không đổi / OPcache chưa invalidate): ánh xạ đường dẫn → `zend_persistent_script`, đồ thị kế thừa class tĩnh, danh sách hàm/class/hằng không điều kiện, chữ ký PSR-4. **Cần giữ cô lập**: file include có điều kiện động, side-effect top-level, static properties bị ghi, `EG(included_files)` quan sát được. |
| **2. Dựng metadata framework bằng PHP (tầng Userland)** | **WP**: `wp-load.php` dựng `389` hook registries (`WP_Hook`), `95` Gutenberg block types, `117` `alloptions`, `WP_Theme_JSON` (`sanitize`/`merge`/`compute_style_properties` + `php_json_yyparse`). **Laravel**: `RouteCompiler::compilePattern`, `Doctrine\Inflector` rules, `Model` `$casts`/mutators, `Router`/`Container` bindings. **Symfony**: `Container::getEnv`/`EnvVarProcessor`, `EventDispatcher::optimizeListeners`, DI service graph. | **~15–20%+** trên WP HTML (riêng `WP_Theme_JSON` + metadata trực tiếp `4,82%` leaf chưa tính C helpers); **~20–40%+** trên Laravel/Symfony (phần còn lại của trần 62–89% sau khi trừ tầng 1) | **Bất biến** (phụ thuộc mã + cấu hình/env bất biến): regex route đã biên dịch, bảng luật Inflector, schema Gutenberg block & `theme.json`, định nghĩa service DI và bảng listener đã tối ưu. **Cần giữ cô lập**: `$_SERVER`/`$_GET`/`Request`/`Response`, kết nối PDO/SQLite và transaction, `$wp_query`/globals/singletons bị mutate trong request, đối tượng chứa dữ liệu người dùng/session, thứ tự destructor cuối request. |
| **3. Công việc nghiệp vụ & biên cách ly request** | `WP_Query`, `WP_Block::render`, SQLite `execute`/`fetchAll`, Eloquent row hydration, `JsonResponse`, FastCGI socket I/O, `php_request_startup`/`shutdown` | **~80%** WP HTML; **~11–38%** Laravel/Symfony; **~5–7%** WP REST | **Bắt buộc tái tạo mỗi request** để bảo toàn PHP shared-nothing semantics và isolation. |

---

## 6. Giới hạn bằng chứng và bước tiếp theo đề xuất (CK14)

- **Giới hạn môi trường**: Toàn bộ phép đo CPU thực hiện trên WSL2 với 1 worker FPM. A/A ghép cặp theo thời gian thu hẹp đáng kể biến thiên trên Laravel (`−2,38% [−6,43%, +1,63%]`) và Symfony (`+2,36% [−1,85%, +6,08%]`), nhưng trên WordPress vẫn còn rộng (`+9,23% [−1,50%, +19,20%]`). Tuy nhiên, kết luận bác bỏ mở rộng JIT admission không phụ thuộc vào nhiễu CPU nhỏ lẻ: hướng CPI xấu đi (+5% đến +12%), mức trần user cycles thấp (+2% đến +6%), hồi quy cumulative CPU (−1% đến −32%), và tỷ trọng 18–27% System CPU đều nhất quán trên cả 6 workload discovery và held-out.
- **Không xây cache xuyên request trong CK13**: Theo đúng phạm vi, CK13 dừng ở việc đo profile và xác định trần.
- **Đề xuất cho CK14**: Bắt đầu ở **tầng engine sạch ngữ nghĩa nhất** trước khi động tới userland state — cụ thể, tách riêng hai câu hỏi đo được:
  1. **Chi phí re-binding & `access()`/`stat()` của warm OPcache + autoloader** (chiếm ~28–33% worker CPU trên Laravel/Symfony, phần lớn đến từ `access()` + `persistent_compile_file` + `zend_do_link_class` + `do_bind_function` cho 108–167 file/request): kiểm chứng xem `opcache.preload` có sẵn hoặc một cơ chế **immutable class/function/script snapshot** trong engine (giữ nguyên toàn bộ request isolation cho static properties, globals và object heap) loại bỏ được bao nhiêu % tổng worker CPU trên Laravel, Symfony và WordPress.
  2. **Chỉ số tái sử dụng metadata bất biến có ranh giới cô lập rõ** (như `WP_Theme_JSON`/block metadata trên WordPress và route/DI/inflector metadata trên Laravel/Symfony): đo chi phí copy-on-write / deep-freeze để biết liệu có vượt qua rào cản semantics/isolation mà vẫn giữ được mức giảm ≥10–20% tổng worker CPU hay không.
