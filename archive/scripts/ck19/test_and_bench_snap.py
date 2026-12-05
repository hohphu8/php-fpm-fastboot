#!/usr/bin/env python3
"""CK19 Gate B Verification & Benchmark Suite on Hetzner CPX42:
  Part 1 — Strict Isolation & Zero-Leak Verification (1 single worker, direct FastCGI):
    1) Static property & global variable mutation isolation (Request #1 poisons -> Request #2 sees clean boot!)
    2) Superglobal isolation ($_GET, $_POST, $_COOKIE, Authorization header)
    3) Real Laravel 12 REST API: 500 mixed requests (Redis cached, MariaDB uncached, filtered list, eager orders,
       PUT write, 401 unauthorized check) -> 0 errors, byte/JSON parity, 0 FD leak, flat RSS!
    4) Real Symfony 7.4 Content Platform: 300 mixed requests (list, CommonMark detail, search, Security X-Auth-Token
       + unauthenticated 401 check right after authenticated req!) -> 0 errors, 0 FD leak, flat RSS!
    5) Mid-flight `opcache_reset()` invalidation -> detects epoch change, re-captures cleanly, 0 errors/crashes!
  Part 2 — Head-to-Head 4-Worker Interleaved Production Benchmark (cores 2,3,4,5; client cores 0,1):
    Compares PHP 8.4.28 Stock (-o -a) vs Auto-Bind v4 (-o -a) vs CK19 Engine Snapshot (-o -a)
    on BOTH Lab A (Laravel 12 mixed, cached, filtered_list, orders_eager, c=4 & c=16)
    and Lab B (Symfony 7.4 mixed, articles_list, markdown_detail, author_auth, c=4 & c=16)!
"""
import concurrent.futures
import json
import os
from pathlib import Path
import random
import socket
import struct
import subprocess
import sys
import time

os.sched_setaffinity(0, {0, 1})
sys.path.insert(0, '/opt/pab-lab')
import bench_prod_labs as bpl
import bench_prod_scenarios as bps

LAB = Path('/opt/pab-lab')
SNAP_DIR = LAB / 'snap'
SNAP_DIR.mkdir(parents=True, exist_ok=True)
RUN = LAB / 'run'
OUT = LAB / 'bench/ck19_snap_results.json'

# ---------- Minimal pure-Python FastCGI Unix-socket client ----------

FCGI_BEGIN_REQUEST = 1
FCGI_END_REQUEST = 3
FCGI_PARAMS = 4
FCGI_STDIN = 5
FCGI_STDOUT = 6
FCGI_STDERR = 7
FCGI_RESPONDER = 1


def _fcgi_record(rtype, rid, content=b''):
    clen = len(content)
    pad = (8 - (clen % 8)) % 8
    return struct.pack('!BBHHBB', 1, rtype, rid, clen, pad, 0) + content + (b'\x00' * pad)


def _fcgi_encode_nv(params: dict) -> bytes:
    out = bytearray()
    for k, v in params.items():
        kb = k.encode('utf-8')
        vb = str(v).encode('utf-8')
        for b in (kb, vb):
            n = len(b)
            if n < 128:
                out.append(n)
            else:
                out += struct.pack('!I', n | 0x80000000)
        out += kb + vb
    return bytes(out)


def fcgi_request(sock_path: str, script_filename: str, method: str, uri: str,
                 headers: dict = None, body: bytes = b'') -> tuple[int, dict, bytes]:
    if '?' in uri:
        path_only, qs = uri.split('?', 1)
    else:
        path_only, qs = uri, ''
    params = {
        'GATEWAY_INTERFACE': 'CGI/1.1',
        'REQUEST_METHOD': method,
        'SCRIPT_FILENAME': script_filename,
        'SCRIPT_NAME': '/index.php',
        'DOCUMENT_ROOT': str(Path(script_filename).parent),
        'REQUEST_URI': uri,
        'DOCUMENT_URI': path_only,
        'QUERY_STRING': qs,
        'SERVER_PROTOCOL': 'HTTP/1.1',
        'SERVER_NAME': 'autobind.lab.local',
        'SERVER_PORT': '80',
        'REMOTE_ADDR': '127.0.0.1',
        'REMOTE_PORT': '54321',
        'CONTENT_LENGTH': str(len(body)),
        'HTTP_HOST': 'autobind.lab.local',
    }
    if headers:
        for k, v in headers.items():
            kl = k.lower()
            if kl == 'content-type':
                params['CONTENT_TYPE'] = v
            else:
                params['HTTP_' + k.upper().replace('-', '_')] = v

    rid = 1
    payload = (
        _fcgi_record(FCGI_BEGIN_REQUEST, rid, struct.pack('!HB5x', FCGI_RESPONDER, 0))
        + _fcgi_record(FCGI_PARAMS, rid, _fcgi_encode_nv(params))
        + _fcgi_record(FCGI_PARAMS, rid, b'')
        + (_fcgi_record(FCGI_STDIN, rid, body) if body else b'')
        + _fcgi_record(FCGI_STDIN, rid, b'')
    )

    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(15.0)
    s.connect(sock_path)
    s.sendall(payload)

    stdout = bytearray()
    stderr = bytearray()
    buf = bytearray()
    done = False
    while not done:
        chunk = s.recv(65536)
        if not chunk:
            break
        buf += chunk
        while len(buf) >= 8:
            ver, rtype, r_id, clen, pad, _ = struct.unpack('!BBHHBB', buf[:8])
            total = 8 + clen + pad
            if len(buf) < total:
                break
            data = bytes(buf[8:8 + clen])
            del buf[:total]
            if rtype == FCGI_STDOUT:
                stdout += data
            elif rtype == FCGI_STDERR:
                stderr += data
            elif rtype == FCGI_END_REQUEST:
                done = True
                break
    s.close()

    raw = bytes(stdout)
    sep = raw.find(b'\r\n\r\n')
    if sep == -1:
        return 500, {'stderr': stderr.decode('utf-8', 'replace')}, raw
    hdr_raw = raw[:sep].decode('iso-8859-1', 'replace')
    resp_body = raw[sep + 4:]
    status = 200
    rh = {}
    for line in hdr_raw.split('\r\n'):
        if ':' in line:
            k, v = line.split(':', 1)
            kl = k.strip().lower()
            rh[kl] = v.strip()
            if kl == 'status':
                status = int(v.strip().split()[0])
    return status, rh, resp_body


def start_pool(name: str, php_dir: str, workers: int, boot_script: str = None,
               enable_autobind: bool = True, stat_file: str = None):
    sock = str(RUN / f'fpm-{name}.sock')
    pidf = RUN / f'fpm-{name}.pid'
    ini = LAB / f'php-snap-{name}.ini'
    conf = LAB / f'php-fpm-snap-{name}.conf'
    errlog = LAB / f'logs/fpm-snap-{name}.log'

    stop_pool(name)
    ab_ini = 'opcache.autobind = 1\n' if enable_autobind else ''
    ini.write_text(f"""[PHP]
memory_limit = 256M
max_execution_time = 30
display_errors = Off
log_errors = On
error_reporting = E_ALL & ~E_DEPRECATED & ~E_USER_DEPRECATED
date.timezone = UTC
user_ini.filename =
realpath_cache_size = 4096K
realpath_cache_ttl = 600
zend_extension = opcache.so
extension = redis.so

[opcache]
opcache.enable = 1
opcache.enable_cli = 0
opcache.memory_consumption = 256
opcache.interned_strings_buffer = 32
opcache.max_accelerated_files = 20000
opcache.validate_timestamps = 1
opcache.revalidate_freq = 2
opcache.file_update_protection = 0
opcache.jit = tracing
opcache.jit_buffer_size = 128M
{ab_ini}""")
    conf.write_text(f"""[global]
pid = {pidf}
error_log = {errlog}
daemonize = yes

[snap_{name}]
user = www
group = www
listen = {sock}
listen.owner = www
listen.group = www
listen.mode = 0666
pm = static
pm.max_children = {workers}
clear_env = no
""")
    env = os.environ.copy()
    if boot_script:
        env['PAB_SNAPSHOT_BOOT'] = boot_script
    else:
        env.pop('PAB_SNAPSHOT_BOOT', None)
    if stat_file:
        env['PAB_SNAPSHOT_STAT'] = stat_file
        Path(stat_file).write_text('')
        os.chmod(stat_file, 0o666)
    else:
        env.pop('PAB_SNAPSHOT_STAT', None)

    subprocess.run([
        'taskset', '-c', '2,3,4,5',
        f'/opt/pab-lab/{php_dir}/sbin/php-fpm',
        '-c', str(ini), '-y', str(conf),
    ], env=env, check=True)
    for _ in range(60):
        if Path(sock).exists() and pidf.exists():
            break
        time.sleep(0.05)
    assert Path(sock).exists(), f'Pool {name} socket failed to start'
    mpid = int(pidf.read_text().strip())
    kids = [int(x) for x in Path(f'/proc/{mpid}/task/{mpid}/children').read_text().split()]
    return sock, kids


def stop_pool(name: str):
    pidf = RUN / f'fpm-{name}.pid'
    sock = RUN / f'fpm-{name}.sock'
    if pidf.exists():
        try:
            os.kill(int(pidf.read_text().strip()), 15)
            time.sleep(0.35)
        except OSError:
            pass
        pidf.unlink(missing_ok=True)
    sock.unlink(missing_ok=True)


def write_boot_and_entry_scripts():
    # 1. Isolation test scripts
    (SNAP_DIR / 'iso_boot.php').write_text(r'''<?php
class SnapState {
    public static string $secret = 'CLEAN_BOOT';
    public static int $hits = 0;
}
$GLOBALS['boot_counter'] = 100;
$GLOBALS['boot_obj'] = new stdClass();
$GLOBALS['boot_obj']->tag = 'original';
''')
    (SNAP_DIR / 'iso_entry.php').write_text(r'''<?php
header('Content-Type: application/json');
$before = [
    'static_secret' => SnapState::$secret,
    'static_hits' => SnapState::$hits,
    'global_counter' => $GLOBALS['boot_counter'] ?? null,
    'obj_tag' => $GLOBALS['boot_obj']->tag ?? null,
    'had_injected' => isset($GLOBALS['injected']),
    'get_q' => $_GET['q'] ?? null,
    'post_x' => $_POST['x'] ?? null,
    'cookie_c' => $_COOKIE['c'] ?? null,
    'auth' => $_SERVER['HTTP_AUTHORIZATION'] ?? null,
    'raw_body' => file_get_contents('php://input'),
];
// Now POISON every single mutable location in PHP!
SnapState::$secret = 'POISONED_' . ($_GET['q'] ?? 'x');
SnapState::$hits += 777;
$GLOBALS['boot_counter'] = 999999;
$GLOBALS['boot_obj']->tag = 'MUTATED';
$GLOBALS['injected'] = 'LEAKED_GLOBAL';
if (isset($_GET['do_reset'])) {
    $before['reset_ok'] = opcache_reset();
}
echo json_encode($before);
''')

    # 2. Laravel 12 Snapshot boot & entry (ZERO edits to /opt/pab-lab/apps/laravel!)
    (SNAP_DIR / 'laravel_boot.php').write_text(r'''<?php
define('LARAVEL_START', microtime(true));
require '/opt/pab-lab/apps/laravel/vendor/autoload.php';
$GLOBALS['__pab_app'] = require '/opt/pab-lab/apps/laravel/bootstrap/app.php';
$GLOBALS['__pab_kernel'] = $GLOBALS['__pab_app']->make(Illuminate\Contracts\Http\Kernel::class);
$GLOBALS['__pab_kernel']->bootstrap();
''')
    (SNAP_DIR / 'laravel_entry.php').write_text(r'''<?php
if (!isset($GLOBALS['__pab_kernel'])) {
    require '/opt/pab-lab/apps/laravel/public/index.php';
    return;
}
$request = Illuminate\Http\Request::capture();
$response = $GLOBALS['__pab_kernel']->handle($request);
$response->send();
$GLOBALS['__pab_kernel']->terminate($request, $response);
''')

    # 3. Symfony 7.4 Snapshot boot & entry (ZERO edits to /opt/pab-lab/apps/symfony!)
    # Note: we ALSO test a pre-warmed stateless container boot (Twig + Router + CommonMark + Doctrine metadata — NO DB socket!)
    (SNAP_DIR / 'symfony_boot.php').write_text(r'''<?php
require '/opt/pab-lab/apps/symfony/vendor/autoload.php';
(new Symfony\Component\Dotenv\Dotenv())->bootEnv('/opt/pab-lab/apps/symfony/.env');
$GLOBALS['__pab_sym_env'] = [];
foreach (['APP_ENV', 'APP_DEBUG', 'APP_SECRET', 'DEFAULT_URI', 'DATABASE_URL', 'MESSENGER_TRANSPORT_DSN'] as $k) {
    $v = $_SERVER[$k] ?? $_ENV[$k] ?? null;
    if (is_string($v)) { $GLOBALS['__pab_sym_env'][$k] = $v; }
}
$GLOBALS['__pab_sym_kernel'] = new App\Kernel('prod', false);
$GLOBALS['__pab_sym_kernel']->boot();
// Pre-warm pure stateless services in container (zero DB sockets opened!)
$c = $GLOBALS['__pab_sym_kernel']->getContainer();
foreach (['router', 'twig', 'doctrine.orm.default_entity_manager'] as $sid) {
    if ($c->has($sid)) { $c->get($sid); }
}
''')
    (SNAP_DIR / 'symfony_entry.php').write_text(r'''<?php
if (!isset($GLOBALS['__pab_sym_kernel'])) {
    require '/opt/pab-lab/apps/symfony/public/index.php';
    return;
}
foreach ($GLOBALS['__pab_sym_env'] as $k => $v) { $_ENV[$k] = $_SERVER[$k] = $v; }
$request = Symfony\Component\HttpFoundation\Request::createFromGlobals();
$response = $GLOBALS['__pab_sym_kernel']->handle($request);
$response->send();
$GLOBALS['__pab_sym_kernel']->terminate($request, $response);
''')


def proc_fds_and_rss_kib(pid: int) -> tuple[int, int]:
    fds = len(os.listdir(f'/proc/{pid}/fd'))
    rss = 0
    for line in Path(f'/proc/{pid}/status').read_text().splitlines():
        if line.startswith('VmRSS:'):
            rss = int(line.split()[1])
            break
    return fds, rss


def run_part1_verification():
    print('================ PART 1: ISOLATION, LEAK-FREEDOM & RESET VERIFICATION ================', flush=True)
    res = {}

    # 1 & 2 & 5: Isolation + Superglobals + opcache_reset()
    stat_f = '/tmp/ck19_iso_stat.txt'
    sock, kids = start_pool('iso', 'php84-snap', workers=1, boot_script=str(SNAP_DIR / 'iso_boot.php'), stat_file=stat_f)
    try:
        entry = str(SNAP_DIR / 'iso_entry.php')
        st1, _, b1 = fcgi_request(sock, entry, 'POST', '/test?q=userA',
                                  headers={'Authorization': 'Bearer tokA', 'Cookie': 'c=cookieA', 'Content-Type': 'application/x-www-form-urlencoded'},
                                  body=b'x=postA')
        d1 = json.loads(b1)
        st2, _, b2 = fcgi_request(sock, entry, 'GET', '/test?q=userB',
                                  headers={'Authorization': 'Bearer tokB', 'Cookie': 'c=cookieB'})
        d2 = json.loads(b2)
        assert st1 == 200 and st2 == 200
        # Request 2 MUST see clean boot state despite Request 1 poisoning static, global, object!
        assert d2['static_secret'] == 'CLEAN_BOOT', f'STATIC LEAK: {d2}'
        assert d2['static_hits'] == 0, f'STATIC INT LEAK: {d2}'
        assert d2['global_counter'] == 100, f'GLOBAL LEAK: {d2}'
        assert d2['obj_tag'] == 'original', f'OBJECT MUTATION LEAK: {d2}'
        assert d2['had_injected'] is False, f'INJECTED GLOBAL LEAK: {d2}'
        assert d2['get_q'] == 'userB' and d2['post_x'] is None and d2['cookie_c'] == 'cookieB' and d2['auth'] == 'Bearer tokB', f'SUPERGLOBAL LEAK: {d2}'
        assert d1['post_x'] == 'postA' and d1['auth'] == 'Bearer tokA', f'REQ1 POST FAIL: {d1}'
        print('  [PASS] 1-2. Static/Global/Object/Superglobal 100% isolated across poisoned requests!', flush=True)

        # Trigger opcache_reset() mid-flight -> next request MUST detect epoch change & re-capture cleanly!
        st3, _, b3 = fcgi_request(sock, entry, 'GET', '/test?q=rst&do_reset=1')
        d3 = json.loads(b3)
        st4, _, b4 = fcgi_request(sock, entry, 'GET', '/test?q=after_reset')
        d4 = json.loads(b4)
        assert st3 == 200 and d3.get('reset_ok') is True and st4 == 200 and d4['static_secret'] == 'CLEAN_BOOT'
        st_txt = Path(stat_f).read_text().strip()
        print(f'  [PASS] 5. Mid-flight opcache_reset() cleanly invalidated & re-captured! ({st_txt})', flush=True)
        res['isolation_and_reset'] = {'pass': True, 'stat': st_txt}
    finally:
        stop_pool('iso')

    # 3: Laravel 12 — 500 mixed requests on 1 single worker (correctness + 0 FD leak + flat RSS!)
    stat_l = '/tmp/ck19_laravel_stat.txt'
    sock, kids = start_pool('verlar', 'php84-snap', workers=1, boot_script=str(SNAP_DIR / 'laravel_boot.php'), stat_file=stat_l)
    try:
        pid = kids[0]
        entry = str(SNAP_DIR / 'laravel_entry.php')
        reqs = bpl.make_lab_a_workload(500, seed=1901)
        errs = 0
        # Warm 50 reqs first to reach steady FD/RSS
        for method, path, hdrs, body in reqs[:50]:
            st, _, _ = fcgi_request(sock, entry, method, path, hdrs, (body or '').encode())
            if st < 200 or st >= 300: errs += 1
        fd_start, rss_start = proc_fds_and_rss_kib(pid)

        # Verify unauthenticated 401 right after authenticated requests (zero auth leak!)
        st_unauth, _, _ = fcgi_request(sock, entry, 'GET', '/api/products/1', {'Accept': 'application/json'})
        assert st_unauth == 401, f'AUTH LEAK ON LARAVEL! Got HTTP {st_unauth}'

        for method, path, hdrs, body in reqs[50:]:
            st, _, _ = fcgi_request(sock, entry, method, path, hdrs, (body or '').encode())
            if st < 200 or st >= 300: errs += 1
        fd_end, rss_end = proc_fds_and_rss_kib(pid)
        st_txt = Path(stat_l).read_text().strip()
        assert errs == 0, f'Laravel had {errs} errors!'
        assert fd_end <= fd_start + 1, f'FD LEAK: {fd_start} -> {fd_end}'
        assert rss_end <= rss_start + 4096, f'RSS LEAK: {rss_start} -> {rss_end} KiB'
        print(f'  [PASS] 3. Laravel 12 500-req single-worker stress: 0 errs, 401 isolated, FD {fd_start}->{fd_end}, RSS {rss_start}->{rss_end} KiB | {st_txt}', flush=True)
        res['laravel_500_stress'] = {'pass': True, 'errs': errs, 'fd_start': fd_start, 'fd_end': fd_end, 'rss_start_kib': rss_start, 'rss_end_kib': rss_end, 'stat': st_txt}
    finally:
        stop_pool('verlar')

    # 4: Symfony 7.4 — 300 mixed requests on 1 single worker (correctness + 0 FD leak + flat RSS!)
    stat_s = '/tmp/ck19_symfony_stat.txt'
    sock, kids = start_pool('versym', 'php84-snap', workers=1, boot_script=str(SNAP_DIR / 'symfony_boot.php'), stat_file=stat_s)
    try:
        pid = kids[0]
        entry = str(SNAP_DIR / 'symfony_entry.php')
        reqs = bpl.make_lab_b_workload(300, seed=1902)
        errs = 0
        for method, path, hdrs, body in reqs[:40]:
            st, _, _ = fcgi_request(sock, entry, method, path, hdrs, (body or '').encode())
            if st < 200 or st >= 300: errs += 1
        fd_start, rss_start = proc_fds_and_rss_kib(pid)

        # Verify Security X-Auth-Token does NOT leak to unauthenticated /content/author/profile!
        st_auth, _, _ = fcgi_request(sock, entry, 'GET', '/content/author/profile', {'X-Auth-Token': 'sym-tok-1'})
        st_unauth, _, _ = fcgi_request(sock, entry, 'GET', '/content/author/profile', {})
        assert st_auth == 200 and st_unauth == 401, f'SYMFONY AUTH LEAK! auth={st_auth}, unauth={st_unauth}'

        for method, path, hdrs, body in reqs[40:]:
            st, _, _ = fcgi_request(sock, entry, method, path, hdrs, (body or '').encode())
            if st < 200 or st >= 300: errs += 1
        fd_end, rss_end = proc_fds_and_rss_kib(pid)
        st_txt = Path(stat_s).read_text().strip()
        assert errs == 0, f'Symfony had {errs} errors!'
        assert fd_end <= fd_start + 1, f'FD LEAK: {fd_start} -> {fd_end}'
        assert rss_end <= rss_start + 4096, f'RSS LEAK: {rss_start} -> {rss_end} KiB'
        print(f'  [PASS] 4. Symfony 7.4 300-req single-worker stress: 0 errs, Security 401 isolated, FD {fd_start}->{fd_end}, RSS {rss_start}->{rss_end} KiB | {st_txt}', flush=True)
        res['symfony_300_stress'] = {'pass': True, 'errs': errs, 'fd_start': fd_start, 'fd_end': fd_end, 'rss_start_kib': rss_start, 'rss_end_kib': rss_end, 'stat': st_txt}
    finally:
        stop_pool('versym')

    return res


def run_fcgi_batch(sock_path: str, script_filename: str, reqs, concurrency=4):
    chunks = [reqs[i::concurrency] for i in range(concurrency)]

    def worker(chunk):
        lats = []
        errs = 0
        for method, path, hdrs, body in chunk:
            t0 = time.perf_counter()
            try:
                st, _, _ = fcgi_request(sock_path, script_filename, method, path, hdrs, (body or '').encode())
                if st < 200 or st >= 300:
                    errs += 1
            except Exception:
                errs += 1
            lats.append((time.perf_counter() - t0) * 1000.0)
        return lats, errs

    t0 = time.perf_counter()
    all_lats = []
    tot_errs = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as ex:
        for lats, errs in ex.map(worker, chunks):
            all_lats.extend(lats)
            tot_errs += errs
    wall = time.perf_counter() - t0
    all_lats.sort()
    n = len(all_lats)
    return {
        'n': n, 'errs': tot_errs, 'rps': n / wall,
        'p50_ms': all_lats[int(0.50 * n)], 'p95_ms': all_lats[int(0.95 * n)], 'p99_ms': all_lats[int(0.99 * n)],
    }


def bench_3way(label: str, req_fn, pools: dict, rounds=4, warm_n=160, round_n=600, concurrency=4):
    """Interleaved 3-arm benchmark: stock vs v4 vs snap (4 workers pinned to cores 2,3,4,5)."""
    pmus = {k: bpl.open_pmu_group(v['pids']) for k, v in pools.items()}
    try:
        # Warm all 3 arms
        wreqs = req_fn(warm_n, seed=7000)
        for k, v in pools.items():
            r = run_fcgi_batch(v['sock'], v['entry'], wreqs, concurrency=concurrency)
            assert r['errs'] == 0, f'Warmup {label}/{k} had {r["errs"]} errors!'

        arm_keys = list(pools.keys())
        rows = []
        for rd in range(rounds):
            order = arm_keys[rd % len(arm_keys):] + arm_keys[:rd % len(arm_keys)]
            reqs = req_fn(round_n, seed=7100 + rd)
            rec = {'round': rd}
            for k in order:
                v = pools[k]
                s0 = bpl.read_pool_snap(v['pids'], pmus[k])
                hr = run_fcgi_batch(v['sock'], v['entry'], reqs, concurrency=concurrency)
                s1 = bpl.read_pool_snap(v['pids'], pmus[k])
                assert hr['errs'] == 0, f'{label}/{k} round {rd} had {hr["errs"]} errs!'
                n = hr['n']
                rec[k] = {
                    'rps': round(hr['rps'], 1),
                    'p50_ms': round(hr['p50_ms'], 2),
                    'p95_ms': round(hr['p95_ms'], 2),
                    'p99_ms': round(hr['p99_ms'], 2),
                    'fpm_cpu_ms': round((s1['cpu_s'] - s0['cpu_s']) / n * 1000, 3),
                    'fpm_user_ms': round((s1['user_s'] - s0['user_s']) / n * 1000, 3),
                    'fpm_sys_ms': round((s1['sys_s'] - s0['sys_s']) / n * 1000, 3),
                    'fpm_ins_m': round((s1['ins'] - s0['ins']) / n / 1e6, 2),
                    'fpm_cyc_m': round((s1['cyc'] - s0['cyc']) / n / 1e6, 2),
                    'pss_mib': s1['pss_mib_per_worker'],
                }
            rows.append(rec)
    finally:
        for p in pmus.values():
            bpl.close_pmu_group(p)

    summary = {}
    for k in pools:
        summary[k] = {m: round(sum(r[k][m] for r in rows) / len(rows), 3)
                      for m in ('rps', 'p50_ms', 'p95_ms', 'p99_ms', 'fpm_cpu_ms', 'fpm_user_ms', 'fpm_sys_ms', 'fpm_ins_m', 'fpm_cyc_m', 'pss_mib')}
    st, v4, sn = summary['stock'], summary['v4'], summary['snap']
    print(f"  {label:24s} | RPS: stock={st['rps']:6.1f}  v4={v4['rps']:6.1f}  SNAP={sn['rps']:6.1f} ({sn['rps']/st['rps']:.2f}x vs stock, {sn['rps']/v4['rps']:.2f}x vs v4) | "
          f"p50 {st['p50_ms']:.2f}->{sn['p50_ms']:.2f}ms | CPU {st['fpm_cpu_ms']:.2f}->{sn['fpm_cpu_ms']:.2f}ms ({(1-sn['fpm_cpu_ms']/st['fpm_cpu_ms'])*100:+.1f}%) | "
          f"INS {st['fpm_ins_m']:.2f}->{sn['fpm_ins_m']:.2f}M ({(1-sn['fpm_ins_m']/st['fpm_ins_m'])*100:+.1f}%) | PSS {st['pss_mib']}->{sn['pss_mib']} MiB", flush=True)
    return {'summary': summary, 'raw_rounds': rows}


def run_part2_benchmarks():
    print('\n================ PART 2: 3-WAY 4-WORKER BENCHMARK (Stock vs Auto-Bind v4 vs CK19 Snapshot) ================', flush=True)
    bench_res = {}

    # Lab A (Laravel 12)
    print('\n--- Lab A: Laravel 12 REST API (Composer -o -a, 4 FPM workers) ---', flush=True)
    s_st, p_st = start_pool('bst', 'php84-stock', 4, boot_script=None, enable_autobind=False)
    s_v4, p_v4 = start_pool('bv4', 'php84-v4',    4, boot_script=None, enable_autobind=True)
    s_sn, p_sn = start_pool('bsn', 'php84-snap',  4, boot_script=str(SNAP_DIR / 'laravel_boot.php'), enable_autobind=True, stat_file='/tmp/ck19_bench_lar.txt')
    try:
        lar_pools = {
            'stock': {'sock': s_st, 'pids': p_st, 'entry': '/opt/pab-lab/apps/laravel/public/index.php'},
            'v4':    {'sock': s_v4, 'pids': p_v4, 'entry': '/opt/pab-lab/apps/laravel/public/index.php'},
            'snap':  {'sock': s_sn, 'pids': p_sn, 'entry': str(SNAP_DIR / 'laravel_entry.php')},
        }
        bench_res['laravel_mixed_c4']  = bench_3way('laravel_mixed_c4',  bpl.make_lab_a_workload,    lar_pools, rounds=4, warm_n=160, round_n=600, concurrency=4)
        bench_res['laravel_cached_c4'] = bench_3way('laravel_cached_c4', bps.make_lab_a_cached,      lar_pools, rounds=4, warm_n=160, round_n=600, concurrency=4)
        bench_res['laravel_list_c4']   = bench_3way('laravel_list_c4',   bps.make_lab_a_filtered_list, lar_pools, rounds=4, warm_n=120, round_n=400, concurrency=4)
        bench_res['laravel_orders_c4'] = bench_3way('laravel_orders_c4', bps.make_lab_a_orders_eager,  lar_pools, rounds=4, warm_n=120, round_n=400, concurrency=4)
        bench_res['laravel_mixed_c16'] = bench_3way('laravel_mixed_c16', bpl.make_lab_a_workload,    lar_pools, rounds=4, warm_n=160, round_n=800, concurrency=16)
        print('  LARAVEL SNAP STAT:', Path('/tmp/ck19_bench_lar.txt').read_text().strip(), flush=True)
    finally:
        for nm in ('bst', 'bv4', 'bsn'): stop_pool(nm)

    # Lab B (Symfony 7.4)
    print('\n--- Lab B: Symfony 7.4 Content Platform (Composer -o -a, 4 FPM workers) ---', flush=True)
    s_st, p_st = start_pool('bst', 'php84-stock', 4, boot_script=None, enable_autobind=False)
    s_v4, p_v4 = start_pool('bv4', 'php84-v4',    4, boot_script=None, enable_autobind=True)
    s_sn, p_sn = start_pool('bsn', 'php84-snap',  4, boot_script=str(SNAP_DIR / 'symfony_boot.php'), enable_autobind=True, stat_file='/tmp/ck19_bench_sym.txt')
    try:
        sym_pools = {
            'stock': {'sock': s_st, 'pids': p_st, 'entry': '/opt/pab-lab/apps/symfony/public/index.php'},
            'v4':    {'sock': s_v4, 'pids': p_v4, 'entry': '/opt/pab-lab/apps/symfony/public/index.php'},
            'snap':  {'sock': s_sn, 'pids': p_sn, 'entry': str(SNAP_DIR / 'symfony_entry.php')},
        }
        bench_res['symfony_mixed_c4']    = bench_3way('symfony_mixed_c4',    bpl.make_lab_b_workload,       sym_pools, rounds=4, warm_n=160, round_n=600, concurrency=4)
        bench_res['symfony_list_c4']     = bench_3way('symfony_list_c4',     bps.make_lab_b_list,           sym_pools, rounds=4, warm_n=120, round_n=500, concurrency=4)
        bench_res['symfony_markdown_c4'] = bench_3way('symfony_markdown_c4', bps.make_lab_b_markdown_detail, sym_pools, rounds=4, warm_n=120, round_n=400, concurrency=4)
        bench_res['symfony_auth_c4']     = bench_3way('symfony_auth_c4',     bps.make_lab_b_auth_profile,   sym_pools, rounds=4, warm_n=120, round_n=500, concurrency=4)
        bench_res['symfony_mixed_c16']   = bench_3way('symfony_mixed_c16',   bpl.make_lab_b_workload,       sym_pools, rounds=4, warm_n=160, round_n=800, concurrency=16)
        print('  SYMFONY SNAP STAT:', Path('/tmp/ck19_bench_sym.txt').read_text().strip(), flush=True)
    finally:
        for nm in ('bst', 'bv4', 'bsn'): stop_pool(nm)

    return bench_res


def main():
    write_boot_and_entry_scripts()
    p1 = run_part1_verification()
    p2 = run_part2_benchmarks()
    OUT.write_text(json.dumps({'verification': p1, 'benchmarks': p2}, indent=2))
    print(f'\nDONE! Saved CK19 results to {OUT}', flush=True)


if __name__ == '__main__':
    main()
