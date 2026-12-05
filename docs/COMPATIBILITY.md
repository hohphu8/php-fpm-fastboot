# Compatibility Boundary Matrix (9 PHP Ecosystems)

This study evaluates the compatibility boundaries of Auto-Bind and Pre-Booted Request Snapshot across 9 independent PHP ecosystems on PHP 8.4.28 under both Release and ASan+UBSan+`ZEND_DEBUG` builds, with zero modifications to framework or CMS core code.

An automatic, fail-safe rejection when an ecosystem violates an engine soundness invariant (such as stateful custom autoloaders or persistent stream-wrapper resources) is treated as a verified positive outcome rather than a defect to hack around.

Raw artifacts:
- 5 additional ecosystems: [`results/latest/compat_matrix.json`](../results/latest/compat_matrix.json) | Harness: [`verification/verify_compat_matrix.py`](../verification/verify_compat_matrix.py)
- 4 core ecosystems (4-worker A/B): [`results/latest/post_hardening_bench.json`](../results/latest/post_hardening_bench.json)

## 9-Ecosystem Summary (PHP 8.4.28, Release + ASan/UBSan/`ZEND_DEBUG`)

| # | Ecosystem & Version | Autoloader Model | Auto-Bind | Request Snapshot | ASan + UBSan | Boundary & Operational Notes |
|---:|---|---|---|---|---|---|
| 1 | Laravel 12 (MariaDB + Redis) | Composer 2 `ClassLoader` | PASS (1.10x on `-o -a`; 1.27x PSR-4) | FULL PASS (2.00x-2.04x RPS, -60% CPU, 21.6 us restore) | 0 errors | Reset `HtmlDumper::$defaultOutput` and close Monolog handlers in `boot.php` so `EG(regular_list)` has 0 live resources |
| 2 | Symfony 7.4 (MariaDB + Doctrine + Twig) | Composer 2 `ClassLoader` | PASS (1.05x on `-o -a`; 1.49x PSR-4) | FULL PASS (1.98x-2.14x RPS, -53% to -58% CPU, 19.4 us restore) | 0 errors | PHP 8.4 userland lazy ghosts (`Doctrine\ORM\EntityManager`) and PHP enums (`ExposeSecurityLevel`) snapshot and reset cleanly |
| 3 | WordPress 7.1.5 (`twentytwentyfive`, MariaDB / Redis / SQLite) | Core `require` + optional Composer | PASS (safe passthrough) | FULL PASS (1.48x-1.54x RPS, -43% to -50% INS) | 0 errors | Pairs with `mysqli.persistent_reset=1` (`COM_RESET_CONNECTION`) |
| 4 | Custom Non-Composer PSR-4 (160 classes) | Userland PHP class loader | PASS (1.28x RPS, -57.4% CPU, -46.1% INS, `direct_link=2,800`, `impure=0`) | FULL PASS | 0 errors | Confirms generic acceleration with zero Composer hardcoding |
| 5 | Slim 4.16.1 (PHP-DI + PSR-7/15) | Composer 2 `ClassLoader` | PASS (1.50x warm latency, `hits=5,236`, `direct_link=2,992`, `impure=0`) | FULL PASS (1.62x warm latency, 18.1 us restore, 520 KiB) | 0 errors | Pre-builds PHP-DI container, middleware, and routes once per worker |
| 6 | CakePHP 5.4.5 (ORM + Middleware + DI) | Composer 2 `ClassLoader` | PASS (1.40x warm latency, `hits=5,984`, `direct_link=3,366`, `impure=0`) | FULL PASS (1.52x warm latency, 26.3 us restore, 516 KiB) | 0 errors | Pre-boots `Application` and `MiddlewareQueue`; requires standard production `App.fullBaseUrl` config |
| 7 | CodeIgniter 4.7.6 | Custom `CodeIgniter\Autoloader\Autoloader` + Composer | SAFE IMPURE BLACKLIST (`impure=1`, `hits=0`, parity 100%) | FULL PASS (1.22x warm latency via `Boot::bootWorker()`, 17.9 us restore) | 0 errors | Purity verifier detects stateful `CodeIgniter\Autoloader` and falls back to stock safely |
| 8 | Yii 2.0.55 | Static `[Yii::class, 'autoload']` + Composer | SAFE STATIC FALLBACK (`hits=0`, `impure=0`, parity 100%) | FULL PASS (17.3 us restore, 536 KiB, parity 100%) | 0 errors | Static-method autoloaders bypass the guarded object fast path cleanly |
| 9 | Drupal 11.4.14 (SQLite minimal) | Composer 2 `ClassLoader` + Drupal Kernel | PASS (1.06x-1.10x warm latency, `hits=3,434`, `direct_link=1,904`, `impure=0`) | SAFE FALLBACK DECLINED (`live resource handle=1 type=9`, parity 100%) | 0 errors | Drupal registers 5 custom stream wrappers (`public://`, `private://`, etc.) held as `stream factory` resources in `EG(regular_list)`; strict `live_resources == 0` declines capture cleanly |

## Observed Engine Boundaries

1. **Auto-Bind**:
   - Pure object-instance autoloaders (Composer 2 `ClassLoader` and pure custom PSR-4 loaders across Laravel, Symfony, Slim 4, CakePHP 5, and Drupal 11) hit both `triv` and `direct_link` fast paths with `impure=0`.
   - Stateful autoloaders (`CodeIgniter\Autoloader\Autoloader`) are rejected by the recursive purity verifier (`impure=1`) and execute via stock PHP with exact parity.
   - Static-method autoloaders (`Yii::autoload()`) bypass the object-guard fast path cleanly.

2. **Pre-Booted Request Snapshot**:
   - Ecosystems whose post-boot state resides strictly in `zend_mm_heap` and audited internal objects (8/9 tested) pass full Snapshot capture and restore with 17.3-26.3 us restore latency and 0 sanitizer errors.
   - Ecosystems that register custom PHP stream wrappers during boot (Drupal 11) allocate persistent `stream factory` resources (`type=9`) in `EG(regular_list)`. Snapshot declines capture automatically and serves requests transparently via stock PHP + Auto-Bind.
