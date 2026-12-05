# CK14 Protocol — H9: Eliminating Repeated Per-Request Script/Class/Function Loading & Autoload Probing

## 1. Objective, Baseline, and Hard Invariants

- **Goal**: Achieve a reproducible **10–20%+ total worker CPU reduction** across **at least two independent real PHP applications** (WordPress, Laravel, Symfony) on discovery AND held-out routes.
- **Primary baseline**: Stock PHP 8.7.0-dev NTS (`ck9/build/fpm-baseline/sapi/fpm/php-fpm`, pinned `php-src` @ `faf555d6c019e6f4325e1a03662eb15b37f42835`) with warm OPcache (`192M`) and warm tracing JIT (`96M`, kind=5, default thresholds/budgets).
- **Hard invariants (non-negotiable)**:
  1. Zero changes to PHP application or vendor code.
  2. 100% PHP semantics and request isolation preserved: static properties, globals, object heap, `class_exists($c, false)`, dynamic/conditional declarations, file modification + `opcache_invalidate`/`opcache_reset`, destructors, exceptions, reflection, and fibers must behave identically to stock PHP.
  3. Every timed response verified byte-for-byte against VM SHA-256 reference digests (`ck13/raw/vm-references.json`).
  4. Effective JIT status (`jit.enabled == true`, `jit.on == true`, `jit.kind == 5`) verified outside timed windows.

## 2. Discovery vs. Held-Out Split

Inherited unchanged from CK13:
- **Discovery**: `wp-multi` (`wordpress` + `wordpress-search`), `laravel-multi` (`orders` + `orders-summary`), `symfony-multi` (`symfony` + `symfony-alt`).
- **Held-out**: `wp-rest` (`wordpress-rest`), `wp-alt` (`wordpress-alt`), `laravel-alt` (`orders-alt`), `symfony-report` (`symfony-report`), `render-multi` (`render` + `render-alt`).

## 3. Experimental Stages

1. **CK14-A (Forensic Deconstruction)**:
   - Trace exact per-request `access()` / `newfstatat()` / `openat()` / `mprotect()` targets & counts under `validate_timestamps=1` vs `validate_timestamps=0`.
   - Classify every included file's `main_op_array` across Laravel, Symfony, and WordPress into pure declarations (zero top-level side effects), constant-data returners, and impure/side-effect scripts.
   - Profile `wp-load.php` (`39M` instructions) to separate file-include/binding vs metadata construction.
2. **CK14-B (Stock Controls & Preload Ceiling)**:
   - Time-matched comparison (6 independent balanced pool groups) of `stock-default`, `aa-stock`, `stock-novalidate` (`validate_timestamps=0`), and `stock-preload` (preloading eligible framework classes/files without changing app code) to establish the exact real-world CPU ceiling of eliminating per-request autoloading & class/function re-binding.
3. **CK14-C (Zero-Config Engine Mechanism & Prototype)**:
   - Design and implement the cleanest automatic, zero-config engine mechanism in `ck14/build/` (no manual `preload.php`, no app changes, full semantics/isolation/invalidation).
   - Verify with differential semantics tests (static property isolation, `class_exists($c, false)`, conditional declarations, file change + `opcache_invalidate`, reflection, destructors), targeted PHPT suite, ASan/UBSan build, and multi-worker FPM stress check.
   - Score with 6 balanced time-matched groups on discovery (`wp-multi`, `laravel-multi`, `symfony-multi`) AND 4+ balanced time-matched groups on held-out (`wp-rest`, `laravel-alt`, `symfony-report`, `render-multi`), reporting steady-state CPU, cumulative lifecycle CPU, user/sys CPU, retired instructions, cycles, CPI, syscalls, and memory (RSS/PSS/Private_Dirty).
