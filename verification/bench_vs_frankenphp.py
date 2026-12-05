#!/usr/bin/env python3
"""Fair Head-to-Head Comparison: Stock PHP-FPM vs php-fpm-fastboot vs FrankenPHP (Classic & Worker).

Part 1 - State Isolation Matrix (1 worker, 4 classic request-leak traps):
  1. Static class property mutation (LeakBox::$user)
  2. $GLOBALS mutation ($GLOBALS['auth_token'])
  3. Pre-booted singleton/container mutation ($container->set('tenant', ...))
  4. Per-request timezone / ini_set mutation (Asia/Tokyo, precision=6)

Part 2 - Interleaved HTTP/1.1 Throughput & Latency Benchmark (4 workers pinned to cores 2,3,4,5):
  - Laravel 12 mixed (DB + Redis + Auth, c=4 and c=16, 3 interleaved rounds) across all 4 runtimes
  - WordPress 7.1.5 MariaDB post (c=4, 3 interleaved rounds) across Stock FPM, Fastboot, and FrankenPHP Classic
    (WordPress relies on per-request mutable globals $wp_query/$post/$wpdb and is incompatible with worker mode)

All 4 runtimes are benchmarked through the exact same HTTP/1.1 keep-alive client and Caddy v2 HTTP frontend
(Caddy embeds FrankenPHP in-process and proxies Stock FPM / Fastboot over Unix domain FastCGI socket).
"""
import argparse
import concurrent.futures
import http.client
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

LAB = Path('/opt/pab-lab')


def wait_port(port: int, timeout: float = 15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=1.0)
            conn.connect()
            conn.close()
            return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f'Timed out waiting for port {port}')


def http_req(port: int, method: str, path: str, headers: dict | None = None, body: bytes | None = None):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=15.0)
    try:
        hdrs = {'Host': '127.0.0.1', 'Connection': 'close'}
        if headers:
            hdrs.update(headers)
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, data.decode('utf-8', errors='replace')
    finally:
        conn.close()


def measure_http_burst(port: int, reqs: list, concurrency: int):
    """Run an HTTP/1.1 keep-alive burst across `concurrency` worker threads."""
    # Warm up first
    for m, u, h, b in reqs[:min(16, len(reqs))]:
        st, _ = http_req(port, m, u, h, b)
        if st < 200 or st >= 300:
            raise RuntimeError(f'Warmup HTTP {st} on port {port} {m} {u}')

    chunks = [reqs[i::concurrency] for i in range(concurrency)]

    def worker(chunk):
        lats = []
        errs = 0
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=15.0)
        for m, u, h, b in chunk:
            hdrs = {'Host': '127.0.0.1', 'Connection': 'keep-alive'}
            if h:
                hdrs.update(h)
            t0 = time.perf_counter()
            try:
                conn.request(m, u, body=b, headers=hdrs)
                resp = conn.getresponse()
                resp.read()
                if resp.status < 200 or resp.status >= 300:
                    errs += 1
            except Exception:
                errs += 1
                try:
                    conn.close()
                except Exception:
                    pass
                conn = http.client.HTTPConnection('127.0.0.1', port, timeout=15.0)
            lats.append((time.perf_counter() - t0) * 1000.0)
        try:
            conn.close()
        except Exception:
            pass
        return lats, errs

    t_start = time.perf_counter()
    all_lats = []
    total_errs = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as ex:
        for lats, errs in ex.map(worker, chunks):
            all_lats.extend(lats)
            total_errs += errs
    elapsed = time.perf_counter() - t_start
    all_lats.sort()
    n = len(all_lats)
    p50 = all_lats[n // 2] if n else 0.0
    p95 = all_lats[min(n - 1, int(n * 0.95))] if n else 0.0
    return {
        'rps': round(n / elapsed, 1),
        'p50_ms': round(p50, 2),
        'p95_ms': round(p95, 2),
        'errs': total_errs,
        'n': n,
    }


def start_fpm_and_caddy(name: str, php_prefix: Path, frankenphp_bin: Path, doc_root: Path,
                        entry_script: Path, port: int, workers: int, pin_cores: str,
                        td: Path, autobind: bool = False, snapshot_boot: Path | None = None,
                        pdo_reset: bool = False):
    sock = td / f'{name}.sock'
    ini = td / f'{name}.ini'
    fpm_conf = td / f'{name}-fpm.conf'
    fpm_log = td / f'{name}-fpm.log'
    caddyfile = td / f'{name}.Caddyfile'
    caddy_log = td / f'{name}-caddy.log'

    ini_lines = [
        'memory_limit=256M',
        'date.timezone=UTC',
        'precision=14',
        'error_reporting=E_ALL & ~E_DEPRECATED',
        'zend_extension=opcache.so',
        'opcache.enable=1',
        'opcache.memory_consumption=256',
        'opcache.interned_strings_buffer=32',
        'opcache.max_accelerated_files=20000',
        'opcache.validate_timestamps=1',
        'opcache.revalidate_freq=2',
        'opcache.jit=tracing',
        'opcache.jit_buffer_size=128M',
        'extension=redis.so',
    ]
    if autobind:
        ini_lines.append('opcache.autobind=1')
    if snapshot_boot:
        ini_lines.append(f'opcache.snapshot_boot={snapshot_boot}')
    if pdo_reset:
        ini_lines.append('pdo_mysql.persistent_reset=1')
        ini_lines.append('mysqli.persistent_reset=1')
    ini.write_text('\n'.join(ini_lines) + '\n')

    os.chmod(td, 0o755)
    user_line = ''
    if os.geteuid() == 0:
        import pwd
        for cand in ('www', 'www-data', 'nobody'):
            try:
                pwd.getpwnam(cand)
                user_line = f'user = {cand}\ngroup = {cand}\n'
                break
            except KeyError:
                pass

    fpm_conf.write_text(f"""[global]
error_log = {fpm_log}
daemonize = no

[{name}]
{user_line}listen = {sock}
listen.mode = 0666
pm = static
pm.max_children = {workers}
clear_env = no
""")

    # Caddy reverse-proxies HTTP/1.1 -> PHP-FPM Unix socket, pointing SCRIPT_FILENAME to entry_script
    caddyfile.write_text(f"""{{
    auto_https off
    admin off
}}
http://:{port} {{
    root * {doc_root}
    reverse_proxy unix/{sock} {{
        transport fastcgi {{
            env SCRIPT_FILENAME {entry_script}
        }}
    }}
}}
""")

    fpm_cmd = ['taskset', '-c', pin_cores, str(php_prefix / 'sbin/php-fpm'),
               '--nodaemonize', '-y', str(fpm_conf), '-c', str(ini)]
    fpm_proc = subprocess.Popen(fpm_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + 15.0
    while not sock.exists() and time.time() < deadline:
        time.sleep(0.05)
    if not sock.exists():
        fpm_proc.kill()
        raise RuntimeError(f'FPM {name} failed to start:\n{fpm_log.read_text() if fpm_log.exists() else ""}')

    caddy_proc = subprocess.Popen(
        [str(frankenphp_bin), 'run', '--config', str(caddyfile), '--adapter', 'caddyfile'],
        stdout=open(caddy_log, 'wb'), stderr=subprocess.STDOUT,
    )
    wait_port(port)
    return [caddy_proc, fpm_proc]


def start_frankenphp(name: str, frankenphp_bin: Path, doc_root: Path, port: int,
                     threads: int, pin_cores: str, td: Path, worker_file: Path | None = None):
    caddyfile = td / f'{name}.Caddyfile'
    caddy_log = td / f'{name}.log'
    ini_dir = td / f'{name}-ini'
    ini_dir.mkdir(exist_ok=True)
    (ini_dir / '99-bench.ini').write_text("""memory_limit=256M
date.timezone=UTC
precision=14
error_reporting=E_ALL & ~E_DEPRECATED
opcache.enable=1
opcache.memory_consumption=256
opcache.interned_strings_buffer=32
opcache.max_accelerated_files=20000
opcache.validate_timestamps=1
opcache.revalidate_freq=2
opcache.jit=tracing
opcache.jit_buffer_size=128M
""")

    if worker_file is not None:
        fp_global = f"""    frankenphp {{
        num_threads {threads + 1}
        worker {{
            file {worker_file}
            num {threads}
        }}
    }}"""
        php_dir = f"""    root * {doc_root}
    php_server {{
        index {worker_file.name}
    }}"""
    else:
        fp_global = f"""    frankenphp {{
        num_threads {threads}
    }}"""
        php_dir = f"""    root * {doc_root}
    php_server"""

    caddyfile.write_text(f"""{{
    auto_https off
    admin off
{fp_global}
}}
http://:{port} {{
{php_dir}
}}
""")

    env = os.environ.copy()
    env['PHP_INI_SCAN_DIR'] = f':{ini_dir}'
    proc = subprocess.Popen(
        ['taskset', '-c', pin_cores, str(frankenphp_bin), 'run', '--config', str(caddyfile), '--adapter', 'caddyfile'],
        env=env, stdout=open(caddy_log, 'wb'), stderr=subprocess.STDOUT,
    )
    try:
        wait_port(port)
    except Exception:
        proc.kill()
        raise RuntimeError(f'FrankenPHP {name} failed:\n{caddy_log.read_text(errors="replace")}')
    return [proc]


def stop_procs(procs):
    for p in procs:
        try:
            p.terminate()
        except Exception:
            pass
    for p in procs:
        try:
            p.wait(timeout=5)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass


def run_isolation_matrix(php_stock: Path, php_fastboot: Path, frankenphp_bin: Path):
    print('\n=== Part 1: State Isolation Matrix (1 worker, 4 classic request-leak traps) ===', flush=True)
    results = {}
    with tempfile.TemporaryDirectory(prefix='fb-iso-') as tds:
        td = Path(tds)
        app = td / 'app'
        app.mkdir()

        # Shared pure PHP state classes (representative of any framework/CMS)
        (app / 'shared.php').write_text("""<?php
class LeakBox {
    public static ?string $user = null;
}
class AppContainer {
    private array $values = ['tenant' => 'default'];
    public function set(string $k, string $v): void { $this->values[$k] = $v; }
    public function get(string $k): string { return $this->values[$k] ?? ''; }
}
""")

        # Handler function used identically by all 4 runtimes
        (app / 'handler.php').write_text("""<?php
function handle_iso_request(AppContainer $container): array {
    $act = $_GET['act'] ?? 'read';
    if ($act === 'mutate') {
        LeakBox::$user = 'alice_secret';
        $GLOBALS['auth_token'] = 'tok_secret_99';
        $container->set('tenant', 'tenant_A');
        date_default_timezone_set('Asia/Tokyo');
        ini_set('precision', '6');
        return ['mutated' => true];
    }
    return [
        'static_property'    => LeakBox::$user,
        'globals_array'      => $GLOBALS['auth_token'] ?? null,
        'singleton_mutation' => $container->get('tenant'),
        'timezone'           => date_default_timezone_get(),
        'ini_precision'      => ini_get('precision'),
    ];
}
""")

        # 1. Classic index.php (Stock FPM & FrankenPHP Classic)
        (app / 'index.php').write_text("""<?php
require_once __DIR__ . '/shared.php';
require_once __DIR__ . '/handler.php';
$container = new AppContainer();
header('Content-Type: application/json');
echo json_encode(handle_iso_request($container));
""")

        # 2. Fastboot Snapshot boot + entry
        (app / 'snap_boot.php').write_text("""<?php
require_once __DIR__ . '/shared.php';
require_once __DIR__ . '/handler.php';
$GLOBALS['__iso_container'] = new AppContainer();
""")
        (app / 'snap_entry.php').write_text("""<?php
header('Content-Type: application/json');
echo json_encode(handle_iso_request($GLOBALS['__iso_container']));
""")

        # 3. FrankenPHP Worker mode (standard pre-booted loop, no manual per-request scrubbing)
        (app / 'worker.php').write_text("""<?php
require_once __DIR__ . '/shared.php';
require_once __DIR__ . '/handler.php';
$container = new AppContainer();
$handler = static function () use ($container): void {
    header('Content-Type: application/json');
    echo json_encode(handle_iso_request($container));
};
while (frankenphp_handle_request($handler)) {
}
""")

        runtimes = [
            ('stock_fpm_84',      lambda: start_fpm_and_caddy('iso-st', php_stock, frankenphp_bin, app, app / 'index.php', 18811, 1, '2', td)),
            ('fastboot_snap_84',  lambda: start_fpm_and_caddy('iso-fb', php_fastboot, frankenphp_bin, app, app / 'snap_entry.php', 18812, 1, '2', td, autobind=True, snapshot_boot=app / 'snap_boot.php')),
            ('frankenphp_classic', lambda: start_frankenphp('iso-fpc', frankenphp_bin, app, 18813, 1, '2', td, worker_file=None)),
            ('frankenphp_worker',  lambda: start_frankenphp('iso-fpw', frankenphp_bin, app, 18814, 1, '2', td, worker_file=app / 'worker.php')),
        ]
        ports = {'stock_fpm_84': 18811, 'fastboot_snap_84': 18812, 'frankenphp_classic': 18813, 'frankenphp_worker': 18814}

        for rname, starter in runtimes:
            procs = starter()
            try:
                p = ports[rname]
                # Warmup read
                st0, _ = http_req(p, 'GET', '/?act=read')
                assert st0 == 200, f'{rname} warmup status={st0}'
                # Request 1: mutate all 4 state locations
                st1, b1 = http_req(p, 'GET', '/?act=mutate')
                assert st1 == 200, f'{rname} mutate status={st1}: {b1}'
                # Request 2: read state on the SAME worker
                st2, b2 = http_req(p, 'GET', '/?act=read')
                assert st2 == 200, f'{rname} read status={st2}: {b2}'
                d = json.loads(b2)
                leaks = {
                    'static_property':    d['static_property'] is not None,
                    'globals_array':      d['globals_array'] is not None,
                    'singleton_mutation': d['singleton_mutation'] != 'default',
                    'timezone_or_ini':    (d['timezone'] != 'UTC') or (str(d['ini_precision']) != '14'),
                }
                leak_cnt = sum(1 for v in leaks.values() if v)
                results[rname] = {'raw_req2': d, 'leaks': leaks, 'leak_count': leak_cnt}
                print(f'  {rname:20s} | leaks={leak_cnt}/4 | {leaks}', flush=True)
            finally:
                stop_procs(procs)
    return results


def run_throughput_benchmark(php_stock: Path, php_fastboot: Path, frankenphp_bin: Path, rounds: int):
    print(f'\n=== Part 2: Head-to-Head Throughput & Latency (4 workers pinned to cores 2,3,4,5, {rounds} rounds) ===', flush=True)
    sys.path.insert(0, str(LAB))
    import bench_prod_labs as bpl

    laravel_dir = LAB / 'apps/laravel'
    wp_dir = LAB / 'apps/wordpress-mysql'
    snap_dir = LAB / 'snap'
    out = {'laravel': {}, 'wordpress': {}}

    with tempfile.TemporaryDirectory(prefix='fb-bench-') as tds:
        td = Path(tds)

        # Create FrankenPHP Laravel worker script (pre-booted Laravel app + persistent DB via live container)
        lar_worker = laravel_dir / 'public/frankenphp_bench_worker.php'
        lar_worker.write_text("""<?php
define('LARAVEL_START', microtime(true));
require __DIR__ . '/../vendor/autoload.php';
$app = require __DIR__ . '/../bootstrap/app.php';
$kernel = $app->make(Illuminate\\Contracts\\Http\\Kernel::class);
$kernel->bootstrap();
error_reporting(E_ALL & ~E_DEPRECATED);

$handler = static function () use ($app, $kernel): void {
    error_reporting(E_ALL & ~E_DEPRECATED);
    $request = Illuminate\\Http\\Request::capture();
    $app->instance('request', $request);
    Illuminate\\Support\\Facades\\Facade::clearResolvedInstance('request');
    $response = $kernel->handle($request);
    $response->send();
    $kernel->terminate($request, $response);
};

while (frankenphp_handle_request($handler)) {
}
""")

        try:
            procs = []
            try:
                procs.extend(start_fpm_and_caddy(
                    'lar-st', php_stock, frankenphp_bin, laravel_dir / 'public',
                    laravel_dir / 'public/index.php', 18821, 4, '2,3,4,5', td,
                ))
                procs.extend(start_fpm_and_caddy(
                    'lar-fb', php_fastboot, frankenphp_bin, laravel_dir / 'public',
                    snap_dir / 'laravel_entry.php', 18822, 4, '2,3,4,5', td,
                    autobind=True, snapshot_boot=snap_dir / 'laravel_deep_ppdo_boot.php', pdo_reset=True,
                ))
                procs.extend(start_frankenphp(
                    'lar-fpc', frankenphp_bin, laravel_dir / 'public', 18823, 4, '2,3,4,5', td, worker_file=None,
                ))
                procs.extend(start_frankenphp(
                    'lar-fpw', frankenphp_bin, laravel_dir / 'public', 18824, 4, '2,3,4,5', td, worker_file=lar_worker,
                ))

                arms = [
                    ('stock_fpm_84',       18821),
                    ('fastboot_snap_84',   18822),
                    ('frankenphp_classic', 18823),
                    ('frankenphp_worker',  18824),
                ]
                scenarios = [
                    ('laravel_mixed_c4',  bpl.make_lab_a_workload(400, seed=3101), 4),
                    ('laravel_mixed_c16', bpl.make_lab_a_workload(600, seed=3102), 16),
                ]

                for sname, raw_reqs, conc in scenarios:
                    # Normalize workload tuples (method, uri, headers, body_bytes_or_none)
                    reqs = []
                    for m, u, h, b in raw_reqs:
                        body_b = b.encode('utf-8') if isinstance(b, str) else b
                        reqs.append((m, u, h or {}, body_b))
                    per_arm = {a: [] for a, _ in arms}
                    for r in range(rounds):
                        order = arms[r % len(arms):] + arms[:r % len(arms)]
                        for aname, port in order:
                            res = measure_http_burst(port, reqs, conc)
                            assert res['errs'] == 0, f'{sname} r{r} {aname} errs={res["errs"]}'
                            per_arm[aname].append(res)
                    summary = {}
                    print(f'\n  --- {sname} ---', flush=True)
                    base_rps = None
                    for aname, _ in arms:
                        rs = per_arm[aname]
                        avg_rps = round(statistics.mean(x['rps'] for x in rs), 1)
                        avg_p50 = round(statistics.mean(x['p50_ms'] for x in rs), 2)
                        avg_p95 = round(statistics.mean(x['p95_ms'] for x in rs), 2)
                        if aname == 'stock_fpm_84':
                            base_rps = avg_rps
                        spd = round(avg_rps / base_rps, 2) if base_rps else 1.0
                        summary[aname] = {'rps': avg_rps, 'p50_ms': avg_p50, 'p95_ms': avg_p95, 'vs_stock': spd, 'rounds': rs}
                        print(f'    {aname:20s} | RPS {avg_rps:7.1f} ({spd:4.2f}x) | p50 {avg_p50:5.2f}ms | p95 {avg_p95:5.2f}ms', flush=True)
                    out['laravel'][sname] = summary
            finally:
                stop_procs(procs)
        finally:
            if lar_worker.exists():
                lar_worker.unlink()

        # WordPress 7.1.5 MariaDB (Stock FPM vs Fastboot Snapshot vs FrankenPHP Classic)
        wp_procs = []
        try:
            wp_procs.extend(start_fpm_and_caddy(
                'wp-st', php_stock, frankenphp_bin, wp_dir,
                wp_dir / 'index.php', 18831, 4, '2,3,4,5', td,
            ))
            wp_procs.extend(start_fpm_and_caddy(
                'wp-fb', php_fastboot, frankenphp_bin, wp_dir,
                snap_dir / 'wp_mysql_entry.php', 18832, 4, '2,3,4,5', td,
                autobind=True, snapshot_boot=snap_dir / 'wp_mysql_deep_boot.php', pdo_reset=True,
            ))
            wp_procs.extend(start_frankenphp(
                'wp-fpc', frankenphp_bin, wp_dir, 18833, 4, '2,3,4,5', td, worker_file=None,
            ))

            wp_arms = [
                ('stock_fpm_84',       18831),
                ('fastboot_snap_84',   18832),
                ('frankenphp_classic', 18833),
            ]
            wp_hdrs = {'Host': '127.0.0.1:18080'}
            wp_scenarios = [
                ('wp_post_c4', [('GET', '/article-042/' if i % 2 == 0 else '/article-105/', wp_hdrs, None) for i in range(120)]),
                ('wp_rest_c4', [('GET', '/wp-json/wp/v2/posts?per_page=10', wp_hdrs, None) for _ in range(160)]),
            ]
            for sname, wp_reqs in wp_scenarios:
                per_arm = {a: [] for a, _ in wp_arms}
                for r in range(rounds):
                    order = wp_arms[r % len(wp_arms):] + wp_arms[:r % len(wp_arms)]
                    for aname, port in order:
                        res = measure_http_burst(port, wp_reqs, 4)
                        assert res['errs'] == 0, f'{sname} r{r} {aname} errs={res["errs"]}'
                        per_arm[aname].append(res)
                summary = {}
                print(f'\n  --- {sname} (Worker Mode unsupported on stock WP) ---', flush=True)
                base_rps = None
                for aname, _ in wp_arms:
                    rs = per_arm[aname]
                    avg_rps = round(statistics.mean(x['rps'] for x in rs), 1)
                    avg_p50 = round(statistics.mean(x['p50_ms'] for x in rs), 2)
                    avg_p95 = round(statistics.mean(x['p95_ms'] for x in rs), 2)
                    if aname == 'stock_fpm_84':
                        base_rps = avg_rps
                    spd = round(avg_rps / base_rps, 2) if base_rps else 1.0
                    summary[aname] = {'rps': avg_rps, 'p50_ms': avg_p50, 'p95_ms': avg_p95, 'vs_stock': spd, 'rounds': rs}
                    print(f'    {aname:20s} | RPS {avg_rps:7.1f} ({spd:4.2f}x) | p50 {avg_p50:5.2f}ms | p95 {avg_p95:5.2f}ms', flush=True)
                out['wordpress'][sname] = summary
        finally:
            stop_procs(wp_procs)

    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--php-stock', default=str(LAB / 'php84-stock'))
    ap.add_argument('--php-fastboot', default=str(LAB / 'php84-v5-snap'))
    ap.add_argument('--frankenphp', default=str(LAB / 'bin/frankenphp'))
    ap.add_argument('--rounds', type=int, default=3)
    ap.add_argument('--json-out', default='')
    args = ap.parse_args()

    fp_ver = subprocess.check_output([args.frankenphp, 'version'], text=True).strip()
    php_ver = subprocess.check_output([str(Path(args.php_fastboot) / 'bin/php'), '-r', 'echo PHP_VERSION;'], text=True).strip()
    print(f'Comparing PHP-FPM {php_ver} (Stock & Fastboot) vs {fp_ver}', flush=True)

    iso = run_isolation_matrix(Path(args.php_stock), Path(args.php_fastboot), Path(args.frankenphp))
    bench = run_throughput_benchmark(Path(args.php_stock), Path(args.php_fastboot), Path(args.frankenphp), args.rounds)

    report = {
        'php_fpm_version': php_ver,
        'frankenphp_version': fp_ver,
        'workers': 4,
        'pinned_cores': '2,3,4,5',
        'rounds': args.rounds,
        'isolation': iso,
        'throughput': bench,
    }
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(report, indent=2) + '\n')
        print(f'\nSaved report -> {args.json_out}', flush=True)


if __name__ == '__main__':
    main()
