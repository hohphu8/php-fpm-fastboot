# php-fpm-fastboot

**Status: Experimental / Systems Research.** This repository contains engine patches, verification suites, compatibility studies, and benchmarks for reducing per-request bootstrap overhead in PHP-FPM (PHP 8.4.28 and PHP 8.7-dev) while keeping PHP-FPM's shared-nothing request isolation.

All C patches are generic and contain zero hardcoded framework or library names (no references to Composer, Laravel, Symfony, or WordPress).

## Components

1. **Auto-Bind (`opcache.autobind = 1`)**
   - Speculative autoload binding inside OPcache for PHP 8.4 (`patches/php84/autobind.patch`, 67 KB, 8 files) and PHP 8.7-dev (`patches/php87/autobind.patch`, 69 KB, 8 files).
   - Uses a conservative recursive opcode/builtin purity verifier (strict allowlist), an O(1) Copy-on-Write pointer-pin guard (`GC_TRY_ADDREF`) for within-request array validation, a full-content 64-bit recursive fingerprint across requests, and `zend_cwd_epoch` plus `include_path` guards.
   - Works on Composer 2 `ClassLoader` as well as custom non-Composer PSR-4 autoloaders. Stateful autoloaders are detected and fall back to stock PHP.

2. **Pre-Booted Request Snapshot (`opcache.snapshot_boot = /path/to/boot.php`)**
   - Included in the unified PHP 8.4 FPM patch (`patches/php84/unified_stack.patch`, 124 KB, 23 files).
   - Boots an application once per FPM worker, validates `live_resources == 0` and an audited `zend_class_entry*` plus `handlers` allowlist, captures allocated pages across up to 16 `zend_mm_heap` chunks (32 MiB) plus engine globals, and restores in-place post-response in 16-34 us.
   - Tracks captured objects with `IS_OBJ_SNAPSHOT` in `zend_object.extra_flags` (immune to handle reuse), runs post-snapshot destructors with per-object exception isolation and 16-pass convergence, and recycles the worker fail-closed (`_exit(1)`) on restore or convergence failure.

3. **Safe Persistent MySQL/MariaDB (`pdo_mysql.persistent_reset`, `mysqli.persistent_reset`)**
   - Standalone patches (`patches/php84/pdo_persistent_reset.patch`, 3.9 KB; `patches/php84/mysqli_persistent_reset.patch`, 6.5 KB), also included in `unified_stack.patch`.
   - Drains unread results and sends `COM_RESET_CONNECTION` (`0x1f`) post-response, paired with a non-blocking `poll(fd, 0)` liveness check on acquisition.

## Quick Usage

### Standalone Auto-Bind
Apply `patches/php84/autobind.patch` on PHP 8.4.28 (or `patches/php87/autobind.patch` on PHP 8.7-dev):

```ini
[opcache]
opcache.enable = 1
opcache.autobind = 1
```

### Standalone Safe Persistent PDO / mysqli
Apply `patches/php84/pdo_persistent_reset.patch` and/or `patches/php84/mysqli_persistent_reset.patch` on PHP 8.4.28:

```ini
pdo_mysql.persistent_reset = 1
mysqli.persistent_reset = 1
```

### Unified PHP 8.4 FPM Stack
Apply `patches/php84/unified_stack.patch` on PHP 8.4.28:

```ini
pdo_mysql.persistent_reset = 1
mysqli.persistent_reset = 1
php_admin_value[opcache.autobind] = 1
php_admin_value[opcache.snapshot_boot] = /path/to/app_boot.php
```

Both `opcache.autobind` and `opcache.snapshot_boot` are `PHP_INI_SYSTEM` directives. When `opcache.snapshot_boot` is empty (default), FPM runs the standard stock request lifecycle.

## Contracts & Build Support

- **NTS vs ZTS Support Matrix**:

| Build Model | Auto-Bind | Request Snapshot | Persistent DB Reset | Notes |
|---|---|---|---|---|
| **NTS** (PHP-FPM / CLI) | Supported | Supported (FPM) | Supported | Primary target; verified on Release and ASan+UBSan+`ZEND_DEBUG` |
| **ZTS** (Zend Thread Safety) | Disabled at compile time (`#ifndef ZTS`) | Disabled at compile time (`#ifdef ZTS`) | Supported | Verified with `--enable-zts` build (`0` errors, `0` warnings) and CI |

- **Auto-Bind Filesystem Contract**: Target files are revalidated via `opcache.validate_timestamps` / `opcache.revalidate_freq` plus `zend_cwd_epoch` and `include_path` guards. In-place edits are picked up when `validate_timestamps=1`; introducing a new higher-priority shadowing file in an earlier search directory without touching the cached file requires `opcache_reset()` or a reload.
- **Snapshot Immutable Deployment Contract**: Snapshot captures pre-booted application state (`boot.php`, `vendor/`, `config/`, `.env`, routes). Any deployment that modifies code, `.env`, or dependencies must restart the FPM pool (same operational model as Laravel Octane, FrankenPHP, and RoadRunner).

## Benchmark Summary (Post-Hardening, PHP 8.4.28)

Measured on native Linux 6.8 (AMD EPYC-Genoa, 4 static PHP-FPM workers pinned to cores `2,3,4,5`, OPcache + Tracing JIT ON, Composer `--no-dev -o -a`, real MariaDB 11.4.4 and Redis, 4 interleaved rounds per scenario, 0 HTTP errors).

Raw JSON: [`results/latest/post_hardening_bench.json`](results/latest/post_hardening_bench.json) | Runner: [`verification/bench_post_hardening.py`](verification/bench_post_hardening.py)

| Track & Scenario | Stock RPS | Fastboot RPS | Speedup (Wins) | p50 (ms) | FPM CPU (ms) | HW INS (M) |
|---|---:|---:|---:|---:|---:|---:|
| Auto-Bind / Custom PSR-4 (160 classes, c=4) | 4,660.0 | **5,965.9** | **1.28x** (4/4) | - | 0.63 -> 0.27 (-57.4%) | 1.02 -> 0.55 (-46.1%) |
| Auto-Bind / Laravel 12 `-o -a` (cached, c=4) | 862.4 | **949.2** | **1.10x** (3/4) | - | 4.10 -> 3.76 (-8.4%) | 14.60 -> 13.93 (-4.6%) |
| Auto-Bind / Symfony 7.4 `-o -a` (auth, c=4) | 1,136.0 | **1,193.1** | **1.05x** (3/4) | - | 2.91 -> 2.75 (-5.6%) | 7.85 -> 7.30 (-6.9%) |
| Unified / Laravel 12 mixed (DB+Redis+Auth, c=4) | 594.3 | **1,190.0** | **2.00x** (4/4) | 6.30 -> 2.91 (-53.8%) | 5.47 -> 2.19 (-60.0%) | 18.29 -> 4.00 (-78.1%) |
| Unified / Laravel 12 mixed (saturation, c=16) | 591.1 | **1,203.9** | **2.04x** (4/4) | 25.82 -> 12.45 (-51.8%) | 5.38 -> 2.15 (-60.0%) | 18.01 -> 3.87 (-78.5%) |
| Unified / Symfony 7.4 auth (Security+DB, c=4) | 1,046.5 | **2,242.6** | **2.14x** (4/4) | 3.45 -> 1.48 (-57.1%) | 3.19 -> 1.34 (-58.1%) | 7.85 -> 3.05 (-61.1%) |
| Unified / Symfony 7.4 mixed (Platform, c=4) | 933.4 | **1,847.1** | **1.98x** (4/4) | 3.83 -> 1.89 (-50.7%) | 3.68 -> 1.72 (-53.4%) | 9.22 -> 4.45 (-51.8%) |
| Unified / WordPress 7.1.5 post (MariaDB, c=4) | 75.8 | **114.1** | **1.51x** (4/4) | 51.7 -> 33.8 (-34.6%) | 42.1 -> 26.6 (-36.8%) | 197.05 -> 102.11 (-48.2%) |
| Unified / WordPress 7.1.5 REST (MariaDB, c=4) | 119.2 | **176.7** | **1.48x** (4/4) | 32.7 -> 21.9 (-33.0%) | 25.5 -> 16.4 (-35.7%) | 108.53 -> 62.16 (-42.7%) |

## Verification & Compatibility

- **Soundness & Lifecycle Gates** ([`verification/verify_gates.py`](verification/verify_gates.py)): **30/30 PASS** on Release ([`gates_release.json`](results/latest/gates_release.json)) and **30/30 PASS** on ASan+UBSan+`ZEND_DEBUG` ([`gates_asan.json`](results/latest/gates_asan.json)), including `direct_link > 0`, PHP 8.4 property hooks, lazy ghost/proxy lifecycle, destructor exception isolation, non-converging destructor fail-closed recycle, and universal sanitizer plus FPM error-log checks.
- **Differential Stock-vs-Snapshot PHPT** ([`verification/verify_diff_phpt_snapshot.py`](verification/verify_diff_phpt_snapshot.py)): **216/216 STRICT PASS** under ASan+UBSan+`ZEND_DEBUG` (`0` failures, `clean_verified_on_snapshot=2`, constant worker PID; [`diff_phpt_asan.json`](results/latest/diff_phpt_asan.json)).
- **Native Heap & FD Leak Soak** ([`verification/verify_native_leak_soak.py`](verification/verify_native_leak_soak.py)): 2,500 requests on a single worker with forced handle reuse, `fopen()` inside `__destruct()`, PDO, DOM, Fiber, WeakMap, and curl: **`+0 KiB RssAnon` (`+0.0 B/req`), `+0 FD`** ([`soak_release.json`](results/latest/soak_release.json)).
- **Official PHPT Suites (`opcache.autobind=1`)**: PHP 8.4.28: **2,015/2,015 PASS**; PHP 8.7-dev: **2,195/2,195 Release PASS** and **1,133/1,133 ASan+UBSan PASS** (`0` failed).
- **Persistent DB Reset Verification** ([`verification/verify_persistent_db.py`](verification/verify_persistent_db.py)): **12/12 PASS** against real MariaDB 11.4 across Release and ASan+UBSan+`ZEND_DEBUG` with and without Snapshot ([`persistent_db_asan.json`](results/latest/persistent_db_asan.json)), covering `@user_vars`, `TEMPORARY TABLE`, `SESSION sql_mode`, uncommitted transaction rollback, dirty unbuffered unread discard, and server-side `KILL` transparent reconnect for both `pdo_mysql` and `mysqli`.
- **Native Upstream-Style `.phpt` Suites** (`tests/phpt/{opcache,pdo_mysql,mysqli}/`): 9 standalone `.phpt` tests runnable via `run-tests.php` (**9/9 PASS** on Release and ASan+UBSan+`ZEND_DEBUG`).
- **9-Ecosystem Compatibility Matrix** ([`docs/COMPATIBILITY.md`](docs/COMPATIBILITY.md), [`results/latest/compat_matrix.json`](results/latest/compat_matrix.json)): Tested Laravel 12, Symfony 7.4, WordPress 7.1.5, Custom PSR-4, Slim 4.16.1, CakePHP 5.4.5, CodeIgniter 4.7.6, Yii 2.0.55, and Drupal 11.4.14 under Release and ASan+UBSan (`0` sanitizer errors across all 9; 8/9 full Snapshot pass; automatic safe fallback on Drupal 11 custom stream wrappers and CodeIgniter 4's stateful autoloader).
- **CI & Release Automation**: [`.github/workflows/ci.yml`](.github/workflows/ci.yml) verifies patch hygiene, NTS build + official/native PHPT + gates + differential PHPT, ZTS build, and real MariaDB 11.4 persistent DB reset tests on every push; [`.github/workflows/release.yml`](.github/workflows/release.yml) builds Ubuntu 24.04 `.deb` packages (`SHA256SUMS`) and multi-stage Docker images on `v*` tags or manual dispatch.

## Documentation & Layout

- [`docs/PAPER.md`](docs/PAPER.md): Full technical paper (motivation, negative PAJIT findings, architecture, hardening rounds, benchmarks, compatibility study, and production validation plan).
- [`docs/COMPATIBILITY.md`](docs/COMPATIBILITY.md): 9-ecosystem compatibility boundary report.
- [`docs/MAINTENANCE.md`](docs/MAINTENANCE.md): Upstream PHP security rebase workflow, versioning, rollback steps, and passive telemetry setup.
- `patches/php84/`, `patches/php87/`: Active zero-hardcode patches (`patches/archive/` holds older iterations).
- `tests/phpt/`: Native `php-src`-compatible `.phpt` test suites for `opcache`, `pdo_mysql`, and `mysqli`.
- `verification/`: Active test, soak, compatibility, persistent DB, and benchmark scripts.
- `packaging/`: Debian `.deb` builder, `Dockerfile`, systemd unit, external boot/entry templates, passive telemetry collector, and upstream rebase helper.
- `results/latest/`: Current JSON verification and benchmark artifacts (`results/archive/` and `docs/archive/` preserve earlier experimental logs).
