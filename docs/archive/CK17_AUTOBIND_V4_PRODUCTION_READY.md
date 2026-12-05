# CK17 — Auto-Bind v4 Production-Ready (`opcache.autobind` INI, PHP 8.4.28 & 8.7-dev, AliasLoader Ablation)

## 1. Objective

Promote Auto-Bind from a research prototype (`CK15_AUTOBIND` env var) to a clean, production-deployable PHP engine patch across both **PHP 8.4.28** (current stable production) and **PHP 8.7-dev** (upstream master), and perform a rigorous ablation of a Laravel `AliasLoader` C fast-miss optimization.

## 2. Final Auto-Bind v4 Changes (Kept in Both PHP 8.4.28 & PHP 8.7-dev)

1. **First-class `PHP_INI_SYSTEM` directive: `opcache.autobind`** (default `"0"`):
   - Registered in `ext/opcache/zend_accelerator_module.c` (`accel_directives.autobind` in `ZendAccelerator.h`) and exposed in `opcache_get_configuration()['directives']['opcache.autobind']`.
   - Eliminates the PHP-FPM `env[...]` ordering pitfall found in CK16 (`php.ini` / `-d opcache.autobind=1` works uniformly across PHP-FPM, aaPanel, Docker, and CLI).
   - When `opcache.autobind = 0`, SPL/Zend autoload hooks remain `NULL` (zero runtime overhead).
2. **Closure `prefix_sig` stability fix across both branches**:
   - Hashes immutable SHM `op_array.opcodes` (for `ZEND_USER_FUNCTION`) / `internal_function.handler` (for internal functions) plus `ZSTR_HASH(scope->name)` in both PHP 8.4 (`ext/spl/php_spl.c`) and PHP 8.7 (`Zend/zend_autoload.c`), preventing cache churn when frameworks (like Laravel 12) prepend request-heap Closures ahead of Composer.
3. **Preserved v3 engine core**:
   - Direct C class binding from OPcache SHM (`zend_bind_class_in_slot` for linked classes, zero `zend_execute()`), full O(1) `Composer\Autoload\ClassLoader` mutation guards (`prefixDirsPsr4`, `fallbackDirsPsr4`, `prefixesPsr0`, `fallbackDirsPsr0`, `classMap`, `useIncludePath`, `classMapAuthoritative`, `apcuPrefix`), monotonic SHM restart epoch (`oom+hash+manual_restarts`), and `ZEND_OBSERVER_ENABLED` bypass.

### Patch Artifacts
- **PHP 8.4.28 (`php-8.4.28` tag)**: [php84_autobind_v4.patch](../patches/php84_autobind_v4.patch) (`29.7 KB`, 6 files)
- **PHP 8.7-dev (`faf555d6c019e6f4325e1a03662eb15b37f42835`)**: [php87_autobind_v4.patch](../patches/php87_autobind_v4.patch) (`32.4 KB`, 6 files)

## 3. Honest Ablation: Why `AliasLoader` C Fast-Miss Was Tested & Dropped

In CK16, we observed that Laravel 12 prepends `Illuminate\Foundation\AliasLoader::load(...)` as a Closure at `spl_autoload_functions()[0]` ahead of Composer at `[1]`. We built and tested a sound, bytecode-verified C fast-miss guard (`ck15_verify_alias_loader_opcodes` + `ck15_try_skip_alias_loader`) that:
- Verified `AliasLoader::load`'s exact opcode whitelist once per OPcache epoch,
- Checked `static::$facadeNamespace` + `$this->aliases` + shadowed `Illuminate\Foundation\str_starts_with` in O(1),
- Passed **9/9** adversarial semantic tests ([verify_v4_semantics.py](../scripts/verify_v4_semantics.py)) and **1,695/1,695** PHP 8.4 PHPT tests, skipping `~302` PHP `AliasLoader` calls per Laravel 12 request.

**Measured HW PMU result on CPX42 Lab A (`-o -a`, [prod_v4_alias_ablation.json](../results/ck17/prod_v4_alias_ablation.json))**:
- `lab_a_mixed_c4` (Laravel 12 `-o -a`): HW instructions moved from `−2.70%` (`17.95M → 17.47M`, v3) to `−3.26%` (`17.92M → 17.33M`, with AliasLoader skip) — an incremental saving of only **`+0.56%` HW INS** (`~0.11M` instructions/req out of `17.92M`), with no repeatable RPS gain over v3.
- **Root cause**: PHP 8.4's tracing JIT + frameless `str_starts_with` intrinsic already compiles `AliasLoader::load()` into ~350-instruction native code.
- **Decision**: **DROP** the `AliasLoader` C fast-miss guard from v4 Final. Carrying ~130 lines of Laravel-specific C code inside OPcache for `+0.56%` instructions is poor engineering and would not belong in upstream PHP. Keeping Auto-Bind v4 **100% framework-agnostic, minimal, and controlled by `opcache.autobind=1`** is strictly superior.

## 4. Verification Summary (Auto-Bind v4 Final)

| Target | Verification | Result |
|---|---|---|
| **PHP 8.4.28 v4 Final** | `ext/opcache/tests` + `ext/spl/tests` with `opcache.autobind=1` (incl. `get_configuration_matches_ini.phpt`, `bug79665.phpt`) | **1,695 PASSED / 0 FAILED / 0 WARNED** (6.4s) |
| **PHP 8.7-dev v4 Final** | `ext/opcache/tests` + `ext/spl/tests` with `opcache.autobind=1` | **1,870 PASSED / 0 FAILED / 0 WARNED** (8.4s) |
| **Live Production Server** | `https://autobind-lab.example/` (Nginx + PHP 8.4.28 FPM + MariaDB + Redis, `opcache.autobind = 1` INI) | **LIVE & HEALTHY** (`autobind_ini: true`, HTTP 200 on Lab A & Lab B) |
