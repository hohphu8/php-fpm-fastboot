# Reducing PHP-FPM Request Overhead through Speculative Autoload Binding and Pre-Booted Engine Snapshots

**Status**: Technical Paper (v1.0, Frozen Runtime Architecture, 9-Ecosystem Compatibility Study, Live Telemetry Active)
**Target Runtime**: PHP 8.4.28 & PHP 8.7-dev (NTS PHP-FPM, Linux x86_64)

---

## Abstract

PHP-FPM's shared-nothing execution model provides strong fault isolation and simple operations, but forces every HTTP request to rebuild identical framework runtime state: autoloading hundreds of class files, instantiating dependency-injection containers, parsing configuration and routes, and establishing database sessions. While prior work has focused primarily on bytecode caching (OPcache) and JIT compilation of hot loops, hardware performance-counter (PMU) profiling of Laravel 12, Symfony 7.4, and WordPress 7.1.5 shows that request latency is dominated not by arithmetic loops, but by class loading, object-graph construction, and connection setup.

This paper describes a three-layer, zero-framework-hardcode runtime optimization stack for PHP 8.4 and PHP 8.7-dev that preserves PHP-FPM's shared-nothing isolation without application rewrites or long-lived stateful event loops:

1. **Auto-Bind (`opcache.autobind`)**: Generic speculative autoload binding inside OPcache, verified by a conservative recursive opcode/builtin purity analyzer and guarded by an O(1) Copy-on-Write (COW) pointer-pin guard (`GC_TRY_ADDREF`) plus full-content 64-bit recursive array fingerprinting.
2. **Pre-Booted Request Snapshot (`opcache.snapshot_boot`)**: Multi-chunk `zend_mm_heap` snapshotting and post-response in-place restore (16-34 us restore time) with per-object `IS_OBJ_SNAPSHOT` lifecycle tracking, an audited `zend_class_entry*` plus `handlers` allowlist, strict `live_resources == 0` capture enforcement, multi-pass exception-isolated destructor convergence, and fail-closed worker recycling.
3. **Safe Persistent MySQL/MariaDB (`pdo_mysql.persistent_reset`, `mysqli.persistent_reset`)**: Post-response `COM_RESET_CONNECTION` (`0x1f`) session scrubbing paired with a ~1 us non-blocking `poll(fd, 0)` liveness check.

We report both negative findings (why property-access JIT specialization failed to move end-to-end web latency) and three rounds of adversarial static-audit hardening. On native Linux (AMD EPYC-Genoa, 4 pinned PHP-FPM workers, Tracing JIT enabled, real MariaDB 11.4 and Redis), post-hardening benchmarks show zero measurable performance regression from the soundness layers (within +/-0.1% hardware instructions) while achieving 1.28x RPS / -57.4% CPU on standalone custom PSR-4 autoloading, 2.00x-2.04x RPS / -60.0% CPU / -78.5% instructions on Laravel 12, 1.98x-2.14x RPS / -58.1% CPU on Symfony 7.4, and 1.48x-1.51x RPS / -48.2% instructions on pure-MariaDB WordPress 7.1.5. Across 9 independent PHP ecosystems, the stack runs with 0 ASan/UBSan/`ZEND_DEBUG` errors, passes full Snapshot on 8 ecosystems, and falls back safely on Drupal 11 (custom stream wrappers) and CodeIgniter 4's stateful autoloader.

---

## 1. Motivation & Negative Findings

Modern PHP 8.4 ships with OPcache shared-memory bytecode caching and an IR-based Tracing JIT. Even so, production PHP-FPM services built on Laravel, Symfony, or WordPress commonly spend 40-80% of request CPU time in framework bootstrap before application logic runs.

### 1.1 Why Property-Access JIT Specialization Fell Short
In early phases of this project, we explored polymorphic property-access specialization and hidden-class/shape optimizations inside the Zend VM (PAJIT). Hardware PMU profiling (`perf stat` instructions, cycles, LLC misses) on Laravel and Symfony explained why micro-optimizing VM property opcodes produced minimal end-to-end gains:
- Real web requests rarely spend significant time in long monomorphic loops. Instead, they execute millions of diverse cold-to-warm instructions once per request inside `vendor/autoload.php`, `spl_autoload_call`, DI container assembly, route registration, and ORM metadata setup.
- Even when OPcache already caches compiled `zend_op_array` and `zend_class_entry` prototypes in shared memory (SHM), every request still invokes userland PHP autoloaders, runs repeated filesystem checks and string manipulation, executes `ZEND_INCLUDE_OR_EVAL`, and reconstructs 1,000+ framework objects from scratch.

This negative finding shifted our focus to eliminating redundant per-request bootstrap work at three clean engine boundaries: class loading (Auto-Bind), heap/container state (Request Snapshot), and database sessions (Safe Persistent DB).

---

## 2. Architecture

### 2.1 Generic Speculative Autoload Binding (Auto-Bind)
Early prototypes targeted Composer's `ClassLoader` directly using hardcoded class and property names. The current design (`patches/php84/autobind.patch`, `patches/php87/autobind.patch`) removes all framework/library strings from C through four generic Zend Engine mechanisms in `ext/opcache/ZendAccelerator.c`:

1. **Conservative Recursive Bytecode Purity Verifier**:
   - Before caching any autoloader `(op_array->opcodes, obj->ce)`, the verifier walks its opcodes and recursively inspects `$this->helper()` and `self::helper()` calls (up to depth 4) using a strict allowlist (`default: return false;`).
   - Only side-effect-free pure builtins and frameless internal calls (string/array operations and path resolution helpers) are allowed. Any access to superglobals, `getenv()`, function static variables, dynamic calls, `eval()`, non-persistent `define()` constants, PHP 8.4 property hooks (`pi->hooks != NULL`), `__get`/`__isset`, PHP 8.4 lazy objects (`zend_object_is_lazy(obj)`), or non-SHM opcodes (`!(fn_flags & ZEND_ACC_IMMUTABLE)`) causes rejection and stock fallback.
   - Verification results are cached by `(oa->opcodes, obj->ce)` with exact collision checking, correctly separating overridden helper methods across subclasses and distinguishing `self::` (`fn->common.scope`) from `static::` (`obj->ce`).

2. **Within-Request O(1) COW-Pin Guard & Cross-Request 64-Bit Fingerprint**:
   - Guarded object properties (and read-only static properties) are pinned per request with `GC_TRY_ADDREF(ht)` on `HashTable*`. Within a request, validating an arbitrarily large PSR-4 or classmap array costs a single pointer equality check (`ht == guard->u.arr`). Any userland mutation triggers Zend Copy-on-Write (`SEPARATE_ARRAY`), guaranteeing a new pointer address and eliminating ABA or sampling blind spots.
   - Across requests, a full-content recursive 64-bit FNV fingerprint hashes every key, value, `HT_IS_PACKED(ht)`, and `nNextFreeElement` (memoized per OPcache epoch for `IS_ARRAY_IMMUTABLE` SHM arrays).
   - Directory and include context are guarded by an O(1) `zend_cwd_epoch` counter (incremented on `chdir`/`chroot`) and an `include_path` hash; resolved files are revalidated through OPcache's standard `validate_timestamps` and `revalidate_freq` settings.

3. **Learn-Time Runtime Verification**:
   - During the learning pass of a statically pure loader, `accel_autobind_before` and `accel_autobind_after` check `pre_sig == post_sig`, unchanged function/constant/symbol table counts, and `nested_calls == 0`. Any unexpected runtime mutation permanently blacklists `(oa->opcodes, obj->ce)` (`impure++`).

4. **Dual Fast Path (Trivial Binding & Direct Linking)**:
   - On a cache hit, Auto-Bind either binds an already-linked SHM `zend_class_entry*` directly (`triv`) or invokes `zend_bind_class_in_slot` for runtime-linked inheritance, interface, and trait hierarchies (`direct_link`), skipping userland autoloader execution altogether.

### 2.2 Engine-Level Pre-Booted Request Snapshot
Pre-Booted Request Snapshot (`opcache.snapshot_boot = /path/to/boot.php`, `PHP_INI_SYSTEM`) captures clean post-boot worker state once per FPM worker and restores it in-place after each response:

1. **Two-Pass Capture & Capture Invariants**:
   - Pass 1 warms OPcache SHM. Pass 2 executes `boot.php` against warm SHM, cleans `CG(open_files)` and any unmodified engine-internal lazy `FG(default_context)` (`GC_REFCOUNT == 1`, empty options, `notifier == NULL`), and audits every live resource and object before capture.
   - **Strict `live_resources == 0` invariant**: Traverses `EG(regular_list)` via `ZEND_HASH_FOREACH_VAL` (correctly handling PHP 8.2+ packed HashTables). If any resource remains open (file handle, socket, custom stream-wrapper factory), capture is declined and the worker runs stock FPM.
   - **Audited `zend_class_entry*` + `handlers` Allowlist**: Accepts only objects backed strictly by `zend_mm_heap`: `&std_object_handlers` (userland objects including PHP 8.4 lazy ghosts/proxies whose `EG(lazy_objects_store)` lives in `zend_mm_heap`), `&zend_enum_object_handlers` (PHP enums), `zend_ce_closure`, `zend_ce_weakref`, internal `WeakMap`, `spl_ce_{ArrayIterator,ArrayObject,SplObjectStorage}`, and 14 audited `reflection_*_ptr` classes (explicitly excluding `ReflectionFiber`, `ReflectionGenerator`, `ReflectionLazyObject`, `ReflectionReference`, PDO, mysqli, DOM, Curl, and Fiber).
   - **Multi-Chunk `zend_mm_heap` & Global State Capture**: Copies allocated pages across up to 16 `zend_mm_chunk`s (32 MiB) plus `CG(map_ptr)` dynamic slots, `EG`, `CG`, `SCNG`, `SPL` autoload state, and snapshot key tables for classes, functions, and constants. Captured objects are tagged with `IS_OBJ_SNAPSHOT` in `zend_object.extra_flags` (cleared in `zend_object_std_init` and stripped on lazy-object clone).

2. **Post-Response Teardown & Fail-Closed Restore**:
   - In `php_snapshot_request_shutdown()`, after FastCGI flushes the HTTP response:
     1. **Multi-pass exception-isolated destructors**: Runs `__destruct()` on all post-snapshot objects (`!(OBJ_EXTRA_FLAGS(obj) & IS_OBJ_SNAPSHOT)`, immune to handle and address reuse) for up to 16 passes so objects created inside `__destruct()` also finalize. Each destructor runs inside its own `zend_try` block so a throwing destructor cannot skip remaining objects. A postcondition scan verifies convergence; if a pathological destructor chain still leaves un-destructed objects after 16 passes, the worker finishes cleanup and recycles fail-closed via `_exit(1)`.
     2. **C-backed storage & resource teardown**: Calls `free_obj()` for post-snapshot native objects (PDO, DOM, Curl, Fibers, WeakRefs) and closes all post-snapshot `EG(regular_list)` entries via `ZEND_HASH_REVERSE_FOREACH_VAL`.
     3. **Table pruning & page restore**: Prunes request-added classes, functions, and constants, then restores saved `zend_mm_heap` pages and globals in 16-34 us via a single helper `php_snapshot_restore_or_exit(stage)` across all three restore sites (`prepare`, `startup`, `shutdown`).
   - Any `opcache_reset()` or `boot.php` `mtime` change discards and re-captures the snapshot. Application code deploys follow an explicit Immutable Deployment Contract (restart FPM pool).

### 2.3 Safe Persistent MySQL/MariaDB (`COM_RESET_CONNECTION`)
Standalone patches (`pdo_mysql.persistent_reset = 1`, `mysqli.persistent_reset = 1`) remove per-request TCP/TLS/auth setup while preserving session isolation. On request shutdown, unread results are drained and `COM_RESET_CONNECTION` (`0x1f`) wipes `@user_vars`, temporary tables, `sql_mode`, charset overrides, and open transactions. On reuse, a ~1 us non-blocking `poll(fd, 0)` check detects dead sockets and reconnects transparently.

### 2.4 Compile-Time ZTS Exclusion
Both Auto-Bind and Request Snapshot target NTS single-threaded PHP-FPM workers exclusively. All Auto-Bind data structures, helpers, and lifecycle hooks (`RINIT`, `accel_deactivate`, `accel_startup`, `accel_shutdown`, `accel_autobind_record_load`) sit under `#ifndef ZTS`, and `main/php_snapshot.h` provides four passthrough `PHPAPI` stubs under `#ifdef ZTS`. Full `--enable-zts` compilation on PHP 8.4.28 succeeds with 0 errors and 0 warnings.

---

## 3. Adversarial Hardening & Verification

Before freezing the architecture, the C implementation went through three independent static-audit and red-to-green regression cycles:

1. **Round 1 (Core Soundness)**: Replaced Auto-Bind's opcode denylist with the recursive allowlist verifier; replaced sampled array hashing with exact COW-pin pointer equality plus full-content fingerprinting; deleted negative-miss slot heuristics; enforced `live_resources == 0`; replaced `obj_live_bitmap` with `IS_OBJ_SNAPSHOT` in `zend_object.extra_flags` to fix handle-reuse destructor skips; added differential PHPT and 2,500-request soak harnesses.
2. **Round 2 (Edge Cases & Packed `EG(regular_list)`)**: Fixed differential PHPT `--CLEAN--` socket targeting; keyed purity cache by `(oa->opcodes, obj->ce)` to prevent subclass override bleed; rejected PHP 8.4 property hooks and lazy objects in Auto-Bind; replaced `Reflection*` prefix matching (which accepted `ReflectionFiber`) with exact `zend_class_entry*` plus `handlers` allowlisting while supporting userland lazy ghosts and PHP enums; fixed a packed-HashTable traversal bug (`arData` vs `ZEND_HASH_FOREACH_VAL`) in `EG(regular_list)` that previously skipped odd handles and leaked +1 FD/request when `__destruct()` opened files; added `FG(default_context)` cleanup and per-destructor exception isolation.
3. **Round 3 (Error Handling, ZTS & Coverage)**: Unified all three restore call sites via fail-closed `php_snapshot_restore_or_exit()`; completed compile-time `#ifndef ZTS` lifecycle guards and verified a real `--enable-zts` build; added dedicated `--CLEAN--` fixtures (`clean_verified_on_snapshot = 2`), universal ASan/UBSan plus FPM error-log checks, a positive `direct_link > 0` gate, and a 16-pass destructor convergence postcondition gate (`C28-dtor-nonconverge`).

Summary of committed verification evidence (`results/latest/`):
- **Soundness & Lifecycle Gates**: 30/30 PASS on Release and 30/30 PASS on ASan+UBSan+`ZEND_DEBUG`.
- **Differential Stock-vs-Snapshot PHPT**: 216/216 STRICT PASS under ASan+UBSan+`ZEND_DEBUG` (0 failures, `clean_verified_on_snapshot = 2`, constant worker PID).
- **2,500-Request Native Leak Soak**: `+0 KiB RssAnon` (`+0.0 B/req`), `+0 FD` across requests 500 to 2,500 with forced handle reuse and `fopen()` inside `__destruct()`.
- **Official PHPT (`opcache.autobind=1`)**: 2,015/2,015 PASS on PHP 8.4.28; 2,195/2,195 Release PASS and 1,133/1,133 ASan+UBSan PASS on PHP 8.7-dev.

---

## 4. Experimental Evaluation

### 4.1 Testbed & Protocol
- **Host**: Native Linux 6.8 (Hetzner CPX42, AMD EPYC-Genoa, ext4, HW PMU `perf stat`).
- **Workers**: PHP 8.4.28, 4 static PHP-FPM workers pinned to cores `2,3,4,5`, OPcache + Tracing JIT ON, Composer `--no-dev -o -a`, real MariaDB 11.4.4 and Redis.
- **Runs**: 4 interleaved rounds per scenario (`A/B`, `B/A`, `A/B`, `B/A`), 0 HTTP errors, per-request stat file I/O disabled during timed bursts, and `PAB_SNAPSHOT_STAT` asserted `active=1` on all Snapshot pools.

### 4.2 Post-Hardening Benchmark Results

Raw JSON: [`results/latest/post_hardening_bench.json`](../results/latest/post_hardening_bench.json).

| Track & Workload | Stock RPS | Fastboot RPS | Speedup (Wins) | p50 (ms) | FPM CPU (ms) | HW INS (M) |
|---|---:|---:|---:|---:|---:|---:|
| Auto-Bind / Custom PSR-4 (160 cls, c=4) | 4,660.0 | **5,965.9** | **1.28x** (4/4) | - | 0.63 -> 0.27 (-57.4%) | 1.02 -> 0.55 (-46.1%) |
| Auto-Bind / Laravel 12 `-o -a` (cached, c=4) | 862.4 | **949.2** | **1.10x** (3/4) | - | 4.10 -> 3.76 (-8.4%) | 14.60 -> 13.93 (-4.6%) |
| Auto-Bind / Symfony 7.4 `-o -a` (auth, c=4) | 1,136.0 | **1,193.1** | **1.05x** (3/4) | - | 2.91 -> 2.75 (-5.6%) | 7.85 -> 7.30 (-6.9%) |
| Unified / Laravel 12 mixed (c=4) | 594.3 | **1,190.0** | **2.00x** (4/4) | 6.30 -> 2.91 (-53.8%) | 5.47 -> 2.19 (-60.0%) | 18.29 -> 4.00 (-78.1%) |
| Unified / Laravel 12 mixed (c=16) | 591.1 | **1,203.9** | **2.04x** (4/4) | 25.82 -> 12.45 (-51.8%) | 5.38 -> 2.15 (-60.0%) | 18.01 -> 3.87 (-78.5%) |
| Unified / Symfony 7.4 auth (c=4) | 1,046.5 | **2,242.6** | **2.14x** (4/4) | 3.45 -> 1.48 (-57.1%) | 3.19 -> 1.34 (-58.1%) | 7.85 -> 3.05 (-61.1%) |
| Unified / Symfony 7.4 mixed (c=4) | 933.4 | **1,847.1** | **1.98x** (4/4) | 3.83 -> 1.89 (-50.7%) | 3.68 -> 1.72 (-53.4%) | 9.22 -> 4.45 (-51.8%) |
| Unified / WordPress 7.1.5 post (MariaDB, c=4) | 75.8 | **114.1** | **1.51x** (4/4) | 51.7 -> 33.8 (-34.6%) | 42.1 -> 26.6 (-36.8%) | 197.05 -> 102.11 (-48.2%) |
| Unified / WordPress 7.1.5 REST (MariaDB, c=4) | 119.2 | **176.7** | **1.48x** (4/4) | 32.7 -> 21.9 (-33.0%) | 25.5 -> 16.4 (-35.7%) | 108.53 -> 62.16 (-42.7%) |

Comparing post-hardening numbers against pre-hardening baselines shows zero measurable overhead (within +/-0.1% hardware instructions on Laravel, Symfony, and WordPress), while standalone Auto-Bind improved because O(1) COW-pin pointer equality replaced per-lookup array bucket hashing.

---

## 5. Compatibility Boundary Study (9 Ecosystems)

Full table in [`docs/COMPATIBILITY.md`](COMPATIBILITY.md) and raw data in [`results/latest/compat_matrix.json`](../results/latest/compat_matrix.json).

Across Laravel 12, Symfony 7.4, WordPress 7.1.5, Custom PSR-4, Slim 4.16.1, CakePHP 5.4.5, CodeIgniter 4.7.6, Yii 2.0.55, and Drupal 11.4.14:
- All 9 ecosystems passed ASan+UBSan+`ZEND_DEBUG` with 0 errors and 100% HTTP status and structural parity.
- 8/9 ecosystems passed full Snapshot capture and restore (17.3-26.3 us restore).
- Two boundary rejections worked as designed: CodeIgniter 4's stateful `CodeIgniter\Autoloader` was caught by the Auto-Bind purity verifier (`impure=1`, Snapshot still passed at 1.22x via `Boot::bootWorker()`), and Drupal 11's 5 custom stream-wrapper `stream factory` resources (`type=9`) triggered `live_resources == 0` decline and fell back cleanly to Stock + Auto-Bind (1.10x, 0 errors).

---

## 6. Long-Running Production Validation

To supplement synthetic benchmarks and sanitizer tests with real operational evidence, the frozen runtime is deployed across 13 live PHP-FPM pools (42 workers) monitored every 5 minutes by `packaging/telemetry/collect_telemetry.py`.

- **Day-0 Baseline** ([`results/latest/prod_day0_baseline.json`](../results/latest/prod_day0_baseline.json)): 13/13 pools active, 42 workers, 0 unexpected worker churn, 0 signal exits, 0 snapshot declines, 0 fatal snapshot errors, 6 open FDs per worker.
- **Day-7 / Day-8 Stability Checkpoint (201.18 hours, PASS)** ([`results/latest/prod_day7_report.json`](../results/latest/prod_day7_report.json)):
  - **Window**: `2026-12-05T04:08:32Z` to `2026-12-13T13:19:25Z` (`201.18` continuous hours, `2,416` 5-minute samples, `13/13` pools active, `42/42` workers unchanged PIDs).
  - **Traffic**: `42,423` tracked requests across 12 mapped pools (plus `17,194` requests with `0` HTTP 5xx on `pool_05`, whose Nginx log mapping was corrected at Day 8; `~59,617` total production requests).
  - **Stability & Isolation Counters**: `0` unexpected worker churn, `0` master restarts, `0` signal exits (`SIGSEGV`/`SIGBUS`/OOM), `0` fatal snapshot restore failures, `0` snapshot declines, `0` FPM error-log lines across all 13 pools post-deploy.
  - **Memory & File Descriptors**: `RssAnon` remained flat or decreased via kernel reclaim on all 13 pools; open FDs stayed constant at `6 -> 6` on every pool (`+0 FD`).
  - **HTTP 5xx**: `10` total (`0.0236%`), all isolated to one pool (`pool_13`) caused by an external crawler requesting an unrendered JS template string (`${ch.number}`) on an integer route (confirmed present prior to deployment); `0` HTTP 502/504/runtime errors across all 13 pools.
- **Day-14 / Day-19 Pre-Upgrade Checkpoint (459.71 hours on PHP 8.4.28, PASS)** ([`results/latest/prod_day19_8428_report.json`](../results/latest/prod_day19_8428_report.json)):
  - **Window**: `2026-12-05T04:08:32Z` to `2026-12-24T07:51:20Z` (`459.71` continuous hours, `5,515` samples, `13/13` pools active, `0` master restarts).
  - **Traffic**: `185,112` tracked requests across all 13 pools (`12/13` pools recorded `0` HTTP 5xx; `105` app-level HTTP 500s on `pool_13`, `0.0567%` overall, `0` runtime 502/504 errors).
  - **Stability & Deployment Lifecycle**: `0` signal exits, `0` fatal snapshot restore failures, `0` snapshot declines, `0` FPM error/warning lines across all 13 pools, `+0 FD` (`6 -> 6` on all 13 pools), flat `RssAnon` (`1.8-10.9 MiB/worker`). Four intentional `systemctl reload` (`SIGUSR2` `execvp`) deploys on `pool_02` (`churn=16` = 4 workers x 4 reloads) inherited the listening socket cleanly with zero dropped requests or snapshot declines.
  - **Real Upstream Security Rebase (`8.4.28 -> 8.4.29`)**: Following the December 17, 2026 PHP security release (`CVE-2026-150691` OPcache JIT, `CVE-2026-150739`, `CVE-2024-8928`), all 4 active patches (`autobind.patch`, `pdo_persistent_reset.patch`, `mysqli_persistent_reset.patch`, `unified_stack.patch`) applied cleanly to `php-8.4.29.tar.xz` with `0` hunk conflicts and passed full CI verification before upgrading the 13 production pools in place.
- **Remaining Milestone**:
  - **Day 30 (Production Evidence)**: Append anonymized 30-day production telemetry report covering both the initial `8.4.28` window and post-upgrade `8.4.29` operation.

---

## 7. Limitations & Threats to Validity

1. **NTS-Only Acceleration**: Auto-Bind and Snapshot are disabled at compile time on ZTS builds; multi-threaded SAPIs fall back to stock PHP.
2. **Immutable Deployment Contract**: Snapshot mode requires an FPM pool restart on code, `.env`, or dependency deploys. Standalone Auto-Bind detects in-place file edits when `validate_timestamps=1`, but newly added higher-priority shadowing files in earlier search directories require `opcache_reset()` or reload.
3. **Custom Stream Wrappers & Open Boot Resources**: Frameworks registering persistent stream-wrapper factories (Drupal 11) or keeping open log/socket descriptors during boot are declined by Snapshot unless cleaned before capture.
4. **Upstream Maintenance Scope**: While standalone Auto-Bind (67 KB, 8 files) and Safe Persistent PDO/mysqli (3.9-6.5 KB) are scoped as independent `php-src` PR candidates, the combined Snapshot patch (124 KB, 23 files) touches internal Zend MM and request-lifecycle boundaries and requires automated rebase verification across PHP 8.4.x security releases (`packaging/rebase_upstream_php.py` and `.github/workflows/ci.yml`).

---

## 8. Conclusion

Cutting per-request framework bootstrap in PHP-FPM does not require abandoning shared-nothing request isolation or rewriting applications for persistent event loops. Combining COW-pinned speculative autoload binding, allowlist-verified multi-chunk `zend_mm_heap` snapshots with post-response restore, and `COM_RESET_CONNECTION` persistent database scrubbing achieves 1.48x-2.14x throughput and 35-60% CPU savings across major PHP ecosystems, with zero sanitizer errors across 9 frameworks and zero measurable performance cost from three rounds of adversarial soundness hardening.
