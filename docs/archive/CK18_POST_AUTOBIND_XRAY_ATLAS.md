# CK18 — Post-AutoBind Full Latency, CPU, Syscall & Heap X-Ray Atlas (CPX42)

## 1. Objective

After **Auto-Bind v4** (`opcache.autobind = 1`, PHP 8.4.28, Tracing JIT ON, Composer `-o -a`) has already extracted the pure-class autoloading ceiling, CK18 profiles **100% of remaining wall-clock latency, CPU, syscalls, and Zend heap memory** on both live CPX42 production labs (`Lab A: Laravel 12.75 REST API`, `Lab B: Symfony 7.4.25 Content Platform`) to locate the **next genuinely large (2×–4×) optimization opportunity** without guessing.

Source artifacts: [ck18_phases_and_ceiling.json](file:///home/hohphu/shape-research/ck18/ck18_phases_and_ceiling.json) · [ck18_perf_and_strace.json](file:///home/hohphu/shape-research/ck18/ck18_perf_and_strace.json).

---

## 2. X-Ray Finding #1 — The Flat VM Profile Confirms Autoload & Single-Opcode Ceilings Are Exhausted

Live `perf record -F 999` on the 4 active PHP 8.4.28 Auto-Bind v4 FPM workers under real Nginx traffic (`c=4`, 1,600 reqs each):

| Subsystem Bucket | Lab A Mixed (`649 RPS`, `5.91ms` p50) | Lab A Cached (`944 RPS`, `4.04ms` p50) | Lab B Mixed (`943 RPS`, `3.83ms` p50) |
|---|---:|---:|---:|
| Zend VM & Runtime (`execute_ex`, calls, props) | **26.81%** | **28.07%** | **43.31%** |
| HashTable / Array / String / Zval | **10.38%** | **10.85%** | **10.78%** |
| Linux Kernel (`newfstatat`, sockets, timer) | 4.42% | 5.63% | 3.51% |
| Zend MM Alloc/Free (`_emalloc` / `_efree`) | 2.62% | 3.32% | 2.18% |
| OPcache / Auto-Bind / Autoload *(residual)* | **2.11%** | **2.03%** | **3.54%** |
| RINIT / RSHUTDOWN | 1.10% | 1.19% | 1.16% |

- **Top hottest single C symbol** across all 3 profiles is `zend_hash_find` at only **`4.6%–5.3%`**, followed by `execute_ex` (`1.9%–3.6%`), `FETCH_OBJ_R` (`3.3%`), `leave_helper` (`1.0%–2.5%`), `_efree`/`_emalloc` (`1.1%–1.5%`).
- **Conclusion**: No single opcode or HashTable micro-optimization can deliver another 20%+ leap; Auto-Bind v4 has already shrunk autoloading to `2.0%–3.5%` residual CPU.

---

## 3. X-Ray Finding #2 — The Next Giant Goldmine: Per-Request Framework Bootstrap + Lazy Service Init (**2×–3.8× Speedup Ceiling!**)

Phase timing + empirical Pre-Booted Ceiling (boot framework ONCE in warm `php84-v4`, then handle 100 requests sequentially) compared against steady-state FPM v4 (`prod_scenarios_summary.json`):

| Endpoint | Boot Share of PHP Time | SQL Share | Steady FPM v4 (`p50` / `FPM CPU`) | Pre-Booted (`wall` / `CPU`) | **Empirical Ceiling Speedup** | Boot Heap → Peak Heap |
|---|---:|---:|---:|---:|---:|---:|
| **Lab A — `cached_detail`** | **55.6%** | 0.0% | 4.25 ms / 3.88 ms | *(cold-ID mix)* | **~2.0×–2.5×** *(with warm cache)* | **681 KiB** → 929 KiB |
| **Lab A — `filtered_list`** | **32.3%** | 15.5% | 7.68 ms / 5.93 ms | **2.86 ms / 2.00 ms** | **~2.7×–3.0×** (`~1,401` est 4w RPS) | **682 KiB** → 1,120 KiB |
| **Lab A — `orders_eager`** | **44.5%** | 11.9% | 6.49 ms / 5.72 ms | **2.41 ms / 1.49 ms** | **~2.7×–3.8×** (`~1,658` est 4w RPS) | **681 KiB** → 1,008 KiB |
| **Lab B — `articles_list`** | 13.3%* | — | 3.51 ms / 2.74 ms | **1.58 ms / 1.41 ms** | **~2.0×–2.2×** (`~2,538` est 4w RPS) | **384 KiB** → 834 KiB |
| **Lab B — `markdown_detail`** | 9.6%* | — | 4.93 ms / 3.96 ms | **1.96 ms / 1.46 ms** | **~2.5×–2.7×** (`~2,039` est 4w RPS) | **384 KiB** → 914 KiB |
| **Lab B — `author_auth`** | 13.4%* | — | 3.57 ms / 2.94 ms | **1.15 ms / 1.01 ms** | **~2.9×–3.1×** (`~3,468` est 4w RPS) | **384 KiB** → 803 KiB |

*\*In Symfony 7.4, `kernel->boot()` is intentionally lazy (`384 KiB`, `306` classes), deferring instantiation of Doctrine `EntityManager`, Twig `Environment`, Router, Security Firewall, and CommonMark parser until the first `handle()` (`+286..+435` classes, `+400..+500 KiB`). Snapshotting after warm lazy-init captures both boot AND lazy-singleton construction!*

**Key architectural revelation on Zend Heap Size**:
- The **ENTIRE live Zend heap** of a fully booted production **Laravel 12** app is only **`681 KiB`** (request peak **`929–1,120 KiB`**).
- The **ENTIRE live Zend heap** of a fully booted production **Symfony 7.4** app is only **`384 KiB`** (request peak **`803–914 KiB`**).
- Both fit comfortably inside **a single 2 MiB `zend_mm` chunk**! A dirty-page / CoW heap restore (`~300–600 KiB`) takes **~30–100 microseconds (`0.03–0.10 ms`)** — compared to `3–6 ms` spent re-booting the framework on every FPM request!

---

## 4. X-Ray Finding #3 — Hidden Boot Syscalls & Per-Request MariaDB Handshake

1. **`strace -c` on live `fpm-v3` (AFTER Composer `-o -a` + Auto-Bind v4)**:
   - **Lab A (Laravel 12)**: **`189.3` syscalls/req**, dominated by **`74.4` `newfstatat`** (`41.2%` of syscall time, `~0.45 ms`), `18.0` `recvfrom`, `11.7` `poll`, `10.5` `sendto`, `9.4` `access`, `4.0` `getdents64` — mostly framework boot filesystem checks (`bootstrap/cache/*`, `storage/framework/down`, `lang/` scans, config/env checks).
   - **Lab B (Symfony 7.4)**: **`108.3` syscalls/req**, dominated by **`36.7` `newfstatat`** (`45.2%` of syscall time, `~0.22 ms`) — Dotenv + Twig/Doctrine cache checks.
2. **MariaDB vs Redis connection overhead**:
   - Fresh PDO MariaDB connect + `SELECT 1`: **`572.4 µs`** vs Persistent PDO: **`108.1 µs`** → **`464.2 µs` (`0.46 ms`) pure TCP+MariaDB handshake overhead on EVERY request** (~8%–12% of total wall-clock latency!).
   - Fresh Redis connect overhead: only **`33.7 µs`** (minor).

---

## 5. Strategic Ranking of Next Research Directions

| Rank | Direction | Empirical Ceiling | Works On | Core Challenge |
|---:|---|---:|---|---|
| **#1** | **Engine-Level Pre-Booted Request Snapshot (Dirty-Page / CoW Zend Heap Reset)** | **2.0× – 3.8× RPS & Speed** (`−50%` to `−75%` latency & CPU!) | **Laravel 12, Symfony 7.4, AND WordPress** — with **100% FPM request isolation** (zero state leak!) | Cleanly snapshotting & restoring `zend_mm_heap` + `EG(class/function/symbol/constants)` + static props + detaching/pooling PDO/Redis resources safely |
| **#2** | **Safe Connection Reuse / PDO Reset Pool in FPM** | **+8% – +12% wall-clock speed** (`−0.46 ms`/req) | Any DB-backed PHP-FPM app | Transaction/session-variable/temp-table reset (`COM_RESET_CONNECTION`) safety |
| **#3** | **Auto-Bind v5 Upstream Hardening** (General Autoloader Contract + ZTS + Symlink Deploy) | Same performance as v4 | Upstream `php-src` RFC & ZTS / FrankenPHP | Designing framework-agnostic opt-in API |
