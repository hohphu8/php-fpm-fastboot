# CK23 — Unified Zero-Hardcode PHP 8.4 v5 Stack, PHP 8.7-dev Auto-Bind v5 Port & WordPress 7.1.5 Performance Push

## 1. Summary

CK23 completes three major milestones with **0 hardcoded library/framework strings anywhere in C**:

1. **Unified Zero-Hardcode PHP 8.4.28 Stack** (`patches/php84_ck23_unified_v5_stack.patch`, `91.2 KB`, **`0` forbidden symbols**) + **Standalone Safe Persistent `mysqli`** (`patches/php84_ck23_mysqli_persistent_reset.patch`, `6.5 KB`, **`0` forbidden symbols**):
   - Rebased **Snapshot v2+** + **Safe Persistent PDO (`pdo_mysql.persistent_reset=1`)** + new **Safe Persistent `mysqli` (`mysqli.persistent_reset=1`)** cleanly onto **Auto-Bind v5** (`0` occurrences of `Composer`, `ClassLoader`, `Illuminate`, `Symfony`, `WordPress`, etc.).
   - Tightened both `pdo_mysql` and `mysqli` reset guards to strict `conn->state.state != CONN_READY` (safely discarding links with unread `MYSQLI_USE_RESULT` / unbuffered wire state).
   - Verified under **ASan + UBSan + `ZEND_DEBUG` (`USE_ZEND_ALLOC=1`)** across **6/6 suites** (`mysqli.persistent_reset`, `Auto-Bind v5` FPM with `195` hits, Laravel 12, Symfony 7.4, WordPress 7.1.5 MariaDB, WordPress 7.1.5 MariaDB+Redis — **0 errors, 0 asserts, PIDs intact**) and **`1,695 / 1,695` PHPT PASS (0 fail)**.
   - Deployed live to `optimized.lab.local` (all 3 FPM pools running `php84-v5-snap`; baseline `stock.lab.local` untouched; 8/8 live HTTPS 200/401 parity verified).
2. **PHP 8.7-dev (`master`, `faf555d6`) Auto-Bind v5 Port** (`patches/php87_autobind_v5.patch`, `40.7 KB`, **`0` forbidden symbols**):
   - Ported all 4 generic v5 mechanisms to PHP 8.7's `Zend/zend_autoload.{h,c}` + `ext/opcache/ZendAccelerator.c`.
   - Verified **Release + ASan + UBSan** adversarial semantics (`T1–T5` PASS: INI `PHP_INI_SYSTEM`, Custom Non-Composer PSR-4 + negative-miss + live prefix mutation + impure target `learns=40, impure=0`, stateful autoloader auto-blacklist `impure=1, hits=0`) and **`1,887 / 1,887` PHPT PASS (0 fail, 0 warn)** (`ext/opcache/tests` + `ext/spl/tests` + `Zend/tests/autoload`).
3. **WordPress 7.1.5 Performance Push (Real MariaDB 11.4.4 + Deep Stateless Pre-Warm + `mysqli.persistent_reset=1` + Optional Redis Object Cache)**:
   - X-Rayed warm FPM WordPress 7.1.5 (`twentytwentyfive` block theme, 250 posts, 150 comments, **zero WordPress core edits**) on isolated MariaDB 11.4.4: `wp-load.php` took `10.5–15.1 ms` (`20–40%`), while **`wp_get_global_stylesheet()` (`WP_Theme_JSON_Resolver`) alone burned another `9.9–11.0 ms` (`~19%`)** per request!
   - Added **Deep Stateless Pre-Warm** (`wp_get_global_settings()`, `wp_get_global_stylesheet()` with exact `wp_filter_out_block_nodes` filter for **0-byte HTML diff parity**, `WP_Block_Patterns_Registry`, `get_block_templates()`, `rest_get_server()->get_routes()`, `wp_scripts()/wp_styles()`) + **`mysqli.persistent_reset=1`** (`p:127.0.0.1:3399`, `COM_RESET_CONNECTION` + ~1 µs `poll(fd, 0)`).
   - Passed **6/6 Gate 1 checks** (4/4 endpoint 0-byte diff parity, live DB write immediately visible on already-warm Snapshot worker, 200-req zero-leak stress: **FD `7→7` / `8→8`**, flat RSS `83,212 → 83,212 KiB`).
   - Delivered **1.46×–1.54× RPS** (`−42.7%` to `−48.2%` HW instructions/req, cutting **`85.5M–94.9M` CPU instructions per request**) on Pure MariaDB, and **1.45×–1.54×** apples-to-apples over Stock+Redis (**1.67×–1.80×** vs Stock MariaDB, up to **`218.2 RPS`** on REST API and **`−49.7%`** HW instructions on posts!).

---

## 2. Safe Persistent `mysqli` (`mysqli.persistent_reset = 1`, `6.5 KB`)

Sibling of `pdo_mysql.persistent_reset = 1`:
- **Post-response (`php_mysqli_close` / RSHUTDOWN)**: sends MySQL/MariaDB `COM_RESET_CONNECTION` (`0x1f`) while `conn->state.state == CONN_READY` before returning link to `plist->free_links` (`mysqlnd_end_psession`). If dirty (e.g., unread `MYSQLI_USE_RESULT`) or broken, immediately closes & discards the link.
- **Hot path (`mysqli_common_connect` for `p:` hosts)**: replaces synchronous `COM_CHANGE_USER` re-auth RTT with ~1 µs non-blocking `poll(fd, POLLIN|POLLERR|POLLHUP, 0)` when reset within `<= 2s`, falling back to `COM_RESET_CONNECTION` + transparent reconnect if idle > 2s or server-killed.
- **Verified Isolation (Release & ASan+UBSan)**: `@user_var` wiped, `CREATE TEMPORARY TABLE` wiped, uncommitted `BEGIN` rolled back, `SESSION sql_mode` reset, `LAST_INSERT_ID()` reset to `0`, server `KILL` transparently reconnects (`tid 7 → 9`), unread `MYSQLI_USE_RESULT` safely discarded & reconnected.

---

## 3. WordPress 7.1.5 4-Worker Interleaved Benchmark (CPX42, 4 rounds, 0 errors)

Real MariaDB 11.4.4 (`250` posts, `150` comments, `twentytwentyfive` block theme, 4 static PHP 8.4.28 FPM workers pinned to cores `2,3,4,5`, Tracing JIT ON, **zero WordPress core edits**, **0-byte HTML/JSON parity**). Raw data: `results/ck23/ck23_wp_results.json`.

### Track A — Pure MariaDB WordPress 7.1.5 (NO Redis Object Cache)

| Scenario | Stock RPS / CPU / INS | `mysqli.persistent_reset` Only | Basic Snap (`wp-load`) | **CK23 Deep Snap + `mysqli.persistent_reset`** | Speedup vs Stock | HW INS Saved | PSS Delta |
|---|---|---|---|---|---:|---:|---:|
| `wp_home_c4` (`/`) | 80.0 / `42.1 ms` / `209.4M` | 77.4 (0.97×) | 90.8 (1.14×, `170.2M`) | **117.7 / `28.6 ms` / `116.8M`** | **1.47×** (`p50 −32.9%`) | **−44.2%** (`−92.6M`) | +9.84 MiB |
| `wp_post_c4` *(single+comments)* | 75.1 / `43.5 ms` / `197.0M` | 75.9 (1.01×) | 86.9 (1.16×, `157.2M`) | **114.8 / `26.7 ms` / `102.1M`** | **1.53×** (`p50 −35.4%`) | **−48.2%** (`−94.9M`) | +9.88 MiB |
| `wp_rest_c4` *(`/wp-json/wp/v2/posts`)* | 122.7 / `25.1 ms` / `108.5M` | 123.3 (1.00×) | 162.9 (1.33×, `69.8M`) | **178.7 / `16.5 ms` / `62.2M`** | **1.46×** (`p50 −30.3%`) | **−42.7%** (`−46.3M`) | +10.98 MiB |
| `wp_mixed_c4` *(4 endpoints)* | 83.0 / `40.1 ms` / `185.0M` | 85.2 (1.03×) | 99.0 (1.19×, `145.7M`) | **125.8 / `25.9 ms` / `99.5M`** | **1.52×** (`p50 −32.8%`) | **−46.2%** (`−85.5M`) | +11.63 MiB |
| `wp_mixed_c16` *(saturation)* | 83.4 / `40.3 ms` / `185.1M` | 87.4 (1.05×) | 100.5 (1.21×, `145.6M`) | **128.1 / `25.5 ms` / `99.4M`** | **1.54×** (`p50 −35.4%`) | **−46.3%** (`−85.7M`) | +11.49 MiB |

### Track B — Production MariaDB + Redis Object Cache WordPress 7.1.5 (Apples-to-Apples)

| Scenario | Stock + Redis (RPS / p50 / INS) | **CK23 Deep + `mysqli.persistent_reset` + Redis** | Speedup vs Stock+Redis | Speedup vs Stock MariaDB | HW INS Saved | PSS Delta |
|---|---|---|---:|---:|---:|---:|
| `wp_redis_home_c4` | 83.5 / `46.0 ms` / `204.9M` | **121.0 / `32.0 ms` / `112.1M`** | **1.45×** | **1.51×** | **−45.3%** | +11.10 MiB |
| `wp_redis_post_c4` | 87.6 / `44.4 ms` / `192.1M` | **135.2 / `28.4 ms` / `96.7M`** | **1.54×** | **1.80×** | **−49.7%** (`2.0×` less) | +10.88 MiB |
| `wp_redis_rest_c4` | 148.2 / `26.1 ms` / `105.9M` | **218.2 / `17.8 ms` / `60.3M`** | **1.47×** | **1.78×** | **−43.1%** | +11.98 MiB |
| `wp_redis_mixed_c4` | 90.9 / `46.8 ms` / `181.3M` | **138.5 / `30.1 ms` / `95.0M`** | **1.52×** | **1.67×** | **−47.6%** | +12.24 MiB |
| `wp_redis_mixed_c16` | 94.5 / `168.9 ms` / `181.3M` | **140.9 / `112.9 ms` / `94.9M`** | **1.49×** | **1.69×** | **−47.6%** | +12.01 MiB |

---

## 4. Full Verification Gates

- **Zero-Hardcode Audit**: `0` occurrences of any library/framework string across `php84_autobind_v5.patch`, `php87_autobind_v5.patch`, `php84_ck21_pdo_persistent_reset.patch`, `php84_ck23_mysqli_persistent_reset.patch`, and `php84_ck23_unified_v5_stack.patch`.
- **PHP 8.4 Unified v5 ASan + UBSan + `ZEND_DEBUG` (`USE_ZEND_ALLOC=1`)**: **6/6 PASS, 0 errors, PIDs intact** (`mysqli.persistent_reset`, `autobind_v5` FPM with `hits=195, learns=45, impure=0`, Laravel 12, Symfony 7.4, WordPress 7.1.5 MariaDB, WordPress 7.1.5 MariaDB+Redis).
- **PHP 8.4 Unified v5 PHPT**: **`1,695 / 1,695` PASSED, `0` FAILED, `0` WARNED** (`opcache.autobind=1`, `pdo_mysql.persistent_reset=1`, `mysqli.persistent_reset=1`).
- **PHP 8.7-dev Auto-Bind v5**: Release + ASan/UBSan `T1–T5` PASS + **`1,887 / 1,887` PHPT PASSED, `0` FAILED, `0` WARNED**.
- **WordPress Zero-Leak Stress (200 reqs/worker)**: Track A `0` errs, **FD `7→7`**, RSS `82,212 → 82,292 KiB`; Track B `0` errs, **FD `8→8`**, RSS **`83,212 → 83,212 KiB` (`0 KiB` growth)**.
