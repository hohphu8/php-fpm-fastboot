# php-fpm-fastboot

[![CI](https://github.com/hohphu8/php-fpm-fastboot/actions/workflows/ci.yml/badge.svg)](https://github.com/hohphu8/php-fpm-fastboot/actions/workflows/ci.yml)
[![Pre-Release](https://img.shields.io/github/v/release/hohphu8/php-fpm-fastboot?include_prereleases)](https://github.com/hohphu8/php-fpm-fastboot/releases)

**Status: Experimental / Systems Research (not recommended for general production use).**

Engine-level patches for PHP-FPM (PHP 8.4.29, plus standalone Auto-Bind for PHP 8.7-dev) exploring how to cut per-request framework bootstrap overhead while keeping PHP-FPM's shared-nothing request isolation and existing Nginx/Apache + FPM setup.

All C patches are generic and contain zero hardcoded framework or library names (verified on every push by the `patch-hygiene-audit` CI job).

## What It Includes

1. **Auto-Bind (`opcache.autobind = 1`)**: Speculative autoload caching in OPcache with a conservative purity verifier and Copy-on-Write array guards. Modest gain on optimized Composer apps (5-10%), larger gain on unoptimized PSR-4 loaders (~28%).
2. **Pre-Booted Request Snapshot (`opcache.snapshot_boot = /path/to/boot.php`)**: Boots an application once per FPM worker, snapshots the PHP heap and engine globals (only when zero live resources/sockets exist), and restores them in-place after each request (~16-34 us). Fail-closed: if restore or destructor cleanup fails, the worker exits and FPM respawns a fresh one.
3. **Safe Persistent MySQL/MariaDB (`pdo_mysql.persistent_reset`, `mysqli.persistent_reset`)**: Sends `COM_RESET_CONNECTION` (`0x1f`) post-response and checks socket liveness with non-blocking `poll(fd, 0)` on reuse, wiping `@user_vars`, temp tables, `sql_mode`, and uncommitted transactions.

Implementation details, invariants, negative findings (including why JIT-based approaches failed), and hardening history are documented in [`docs/PAPER.md`](docs/PAPER.md).

## Why Not FrankenPHP / Laravel Octane / RoadRunner?

This is the main trade-off the project explores. Worker-mode runtimes keep the PHP application alive across requests without resetting the heap. That is faster on worker-safe apps, but any unguarded `static` property, `$GLOBALS` write, mutated singleton, or `timezone`/`ini_set` call leaks across requests unless application code scrubs it.

We ran an apples-to-apples PHP 8.4 comparison on the same machine (AMD EPYC-Genoa, 4 workers pinned to cores `2,3,4,5`, 3 interleaved rounds, strict HTTP 2xx, Caddy v2.10.2 frontend; raw JSON in [`results/latest/vs_frankenphp.json`](results/latest/vs_frankenphp.json), runner in [`verification/bench_vs_frankenphp.py`](verification/bench_vs_frankenphp.py)):

### State Isolation (4 common PHP leak traps, 1 worker, no manual scrubbing)

| Runtime | `static` prop | `$GLOBALS` | Mutated singleton | `timezone` / `ini_set` | Leaks |
|---|---|---|---|---|---:|
| Stock PHP-FPM 8.4.28 | Clean | Clean | Clean | Clean | **0 / 4** |
| **php-fpm-fastboot Snapshot (8.4.28)** | Clean | Clean | Clean | Clean | **0 / 4** |
| FrankenPHP 1.9.1 Classic (8.4.15) | Clean | Clean | Clean | Clean | **0 / 4** |
| FrankenPHP 1.9.1 Worker (8.4.15) | Leaked | Leaked | Leaked | Leaked | **4 / 4** |

### Head-to-Head Throughput (PHP 8.4, 4 pinned workers)

| Scenario | Stock FPM 8.4 | FrankenPHP Classic (8.4) | php-fpm-fastboot (8.4) | FrankenPHP Worker (8.4) |
|---|---:|---:|---:|---:|
| Laravel 12 mixed (DB+Redis+Auth, `c=4`) | 567.7 RPS (1.00x) | 543.6 RPS (0.96x) | 1,322.3 RPS (2.33x) | **1,494.3 RPS (2.63x)** |
| Laravel 12 mixed (saturation, `c=16`) | 689.4 RPS (1.00x) | 634.5 RPS (0.92x) | 1,587.2 RPS (2.30x) | **2,206.6 RPS (3.20x)** |
| WordPress 7.1.5 post (MariaDB, `c=4`) | 75.8 RPS (1.00x) | 70.5 RPS (0.93x) | **114.0 RPS (1.50x)** | Unsupported (mutable globals) |
| WordPress 7.1.5 REST (MariaDB, `c=4`) | 112.6 RPS (1.00x) | 109.4 RPS (0.97x) | **182.1 RPS (1.62x)** | Unsupported (mutable globals) |

**Honest takeaway:**
- If your application is already written and audited for Octane/worker mode and you can run Caddy, **use FrankenPHP Worker Mode**. It is 13-39% faster than `php-fpm-fastboot` on Laravel (embedded in-process, no FastCGI IPC, no heap restore, no `COM_RESET_CONNECTION`) and does not require maintaining a custom PHP build.
- `php-fpm-fastboot` targets the middle ground: apps that need PHP-FPM's shared-nothing isolation, existing Nginx/Apache + FPM infrastructure, or codebases that cannot run in worker mode (such as WordPress or legacy PHP with mutable globals/singletons).

## Known Risks & Limitations

- **Heap snapshot risk**: Restoring PHP's allocator heap inside the engine is invasive. Any missed piece of request state is a potential cross-request data leak, not just a crash. Treat this as experimental until long-running production soak data (currently in progress across 13 pools) is complete.
- **Custom PHP maintenance**: Running patched PHP means rebasing onto upstream PHP security releases yourself. See [`docs/MAINTENANCE.md`](docs/MAINTENANCE.md) and [`packaging/rebase_upstream_php.py`](packaging/rebase_upstream_php.py).
- **Immutable deploy model**: Snapshot captures boot-time code, config, and `.env`. Any deployment that changes files must restart the FPM pool.
- **NTS only**: Auto-Bind and Snapshot are disabled at compile time under `--enable-zts` (ZTS builds compile cleanly and keep Persistent DB Reset).
- **Single-machine lab benchmarks**: All throughput numbers so far come from one bare-metal Linux 6.8 host with synthetic mixed workloads, not independent third-party audits.

## Quick Try (Docker or `.deb`)

Pre-built Ubuntu 24.04 `.deb` packages and `SHA256SUMS` are published on [GitHub Releases](https://github.com/hohphu8/php-fpm-fastboot/releases). You can also build and test locally with Docker (bundles default `php.ini` and `php-fpm.conf` listening on port `9000`):

```bash
docker build -f packaging/Dockerfile -t php-fpm-fastboot:8.4.29 .

# Check FPM config and verify fastboot directives are active
docker run --rm php-fpm-fastboot:8.4.29 \
  php84-unified -c /etc/php84-unified-v5/php.ini -d opcache.enable_cli=1 -r '
    var_dump(
      opcache_get_configuration()["directives"]["opcache.autobind"],
      ini_get("pdo_mysql.persistent_reset"),
      ini_get("mysqli.persistent_reset")
    );
  '

# Start PHP-FPM on port 9000 (Auto-Bind + Persistent DB Reset, zero app edits)
docker run -p 9000:9000 -v /path/to/app:/var/www/html php-fpm-fastboot:8.4.29
```

To build from PHP 8.4.29 source directly, apply `patches/php84/unified_stack.patch` (or standalone `autobind.patch`, `pdo_persistent_reset.patch`, `mysqli_persistent_reset.patch`). Full FPM pool and Snapshot setup steps are in [`packaging/README.md`](packaging/README.md).

## Additional Benchmarks & Verification

Public GitHub Actions CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs 4 jobs on every push: patch hygiene audit, NTS build + official/native PHPT + soundness gates + differential stock-vs-snapshot PHPT, ZTS compile check, and real MariaDB 11.4 persistent DB reset tests.

| Suite | Scope | Result | Artifact / Runner |
|---|---|---|---|
| Soundness & Lifecycle Gates | Auto-Bind purity, COW, PHP 8.4 hooks/lazy objects, Snapshot restore/dtor fail-closed | 30/30 PASS (Release & ASan+UBSan) | [`gates_asan.json`](results/latest/gates_asan.json) / [`verify_gates.py`](verification/verify_gates.py) |
| Differential PHPT (Stock vs Snapshot) | Engine behavior parity incl. `--CLEAN--` under ASan+UBSan | 216/216 PASS | [`diff_phpt_asan.json`](results/latest/diff_phpt_asan.json) / [`verify_diff_phpt_snapshot.py`](verification/verify_diff_phpt_snapshot.py) |
| Persistent DB Reset (MariaDB 11.4) | `@user_vars`, temp tables, `sql_mode`, tx rollback, unread discard, `KILL` reconnect | 12/12 PASS (Release & ASan+UBSan) | [`persistent_db_asan.json`](results/latest/persistent_db_asan.json) / [`verify_persistent_db.py`](verification/verify_persistent_db.py) |
| Native `.phpt` Suites | `opcache`, `pdo_mysql`, `mysqli` via `run-tests.php` | 9/9 PASS (Release & ASan+UBSan) | `tests/phpt/` |
| Native Heap & FD Leak Soak | 2,500 reqs on 1 worker (PDO, DOM, Fiber, WeakMap, curl, dtor `fopen`) | `+0 KiB RssAnon`, `+0 FD` | [`soak_release.json`](results/latest/soak_release.json) / [`verify_native_leak_soak.py`](verification/verify_native_leak_soak.py) |
| Live Production Soak (Day 19, 8.4.28) | 13 FPM pools (42 workers), 459.71h uptime, 185,112 reqs + `SIGUSR2` reloads | 0 crashes, 0 restore fails, 0 declines, `+0 FD`, flat RSS | [`prod_day19_8428_report.json`](results/latest/prod_day19_8428_report.json) |
| Upstream Security Rebase (`8.4.28 -> 8.4.29`) | Dec 17, 2026 PHP security release (`CVE-2026-150691` OPcache JIT, etc.) | 4/4 patches applied cleanly (0 hunk conflicts), full CI green | [`.github/workflows/ci.yml`](.github/workflows/ci.yml) |
| 9-Ecosystem Compatibility | Laravel, Symfony, WordPress, Custom PSR-4, Slim, CakePHP, CI4, Yii2, Drupal | 0 ASan errors (8/9 Snapshot, 1 safe decline) | [`docs/COMPATIBILITY.md`](docs/COMPATIBILITY.md) |
| Full FPM A/B Benchmark (CPU + PMU) | Laravel 12, Symfony 7.4, WordPress 7.1.5, Custom PSR-4 (4 rounds) | 1.28x-2.14x RPS, -36% to -60% FPM CPU | [`post_hardening_bench.json`](results/latest/post_hardening_bench.json) / [`bench_post_hardening.py`](verification/bench_post_hardening.py) |

## Repository Layout

- `patches/php84/`, `patches/php87/`: Active zero-hardcode patches (`patches/archive/` holds older iterations).
- `tests/phpt/`: Upstream-style `.phpt` tests for `opcache`, `pdo_mysql`, and `mysqli`.
- `verification/`: Gate suites, persistent DB tests, leak soak, compatibility harness, and benchmarks.
- `packaging/`: `Dockerfile`, default Docker FPM configs, `.deb` builder, systemd unit, external boot/entry templates, passive telemetry scripts, and rebase helper.
- `docs/`: [`PAPER.md`](docs/PAPER.md), [`COMPATIBILITY.md`](docs/COMPATIBILITY.md), [`MAINTENANCE.md`](docs/MAINTENANCE.md).
- `results/latest/`: Raw JSON verification and benchmark artifacts.
