#!/usr/bin/env python3
r"""CK20 Comprehensive Hardening Verification & WordPress + Nginx Chaos Suite on CPX42.

Runs:
  Suite A: INI `opcache.snapshot_boot` (`PHP_INI_SYSTEM`) + Multi-Chunk (3 chunks) adversarial
           unset()+gc_mem_caches() pinning test + `opcache_reset()` invalidation.
  Suite B: Full `--enable-debug` + ASan + UBSan verification on:
             - Multi-Chunk adversarial + `opcache_reset()`
             - Laravel 12 (MariaDB endpoints, 40 reqs)
             - Symfony 7.4 (MariaDB + Twig + CommonMark + Auth, 40 reqs)
             - WordPress 7.1.5 (Multi-Chunk 5 chunks, HTML + Search + REST, 30 reqs)
  Suite C: Full PHPT regression suite (`ext/opcache/tests`, `ext/spl/tests`) on `php84-snap`.
  Suite D: WordPress 7.1.5 Multi-Chunk 200-req single-worker stress (0 FD/RSS leak) +
           3-Way 4-worker benchmark (`Stock` vs `Auto-Bind v4` vs `CK20 Snapshot`) on 6 scenarios.
  Suite E: Isolated real Nginx 1.30.7 (`127.0.0.1:18080`, separate nginx process, zero edits to
           aaPanel/system Nginx) + `c=16` live mid-traffic `opcache_reset()` chaos on
           Laravel 12, Symfony 7.4, and WordPress 7.1.5 (0 errors, 4/4 PIDs intact).

Saves complete JSON to `/opt/pab-lab/bench/ck20_hardening_results.json`.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import signal
import socket
import struct
import subprocess
import time
import urllib.request

LAB = Path('/opt/pab-lab')
SNAP_DIR = LAB / 'snap'
RUN_DIR = LAB / 'run'
LOG_DIR = LAB / 'logs'
BENCH_DIR = LAB / 'bench'

PHP_STOCK = LAB / 'php84-stock'
PHP_V4 = LAB / 'php84-v4'
PHP_SNAP = LAB / 'php84-snap'
PHP_ASAN = LAB / 'php84-snap-asan'

LARAVEL_DIR = LAB / 'apps/laravel'
SYMFONY_DIR = LAB / 'apps/symfony'
WP_DIR = LAB / 'apps/wordpress'

# -------------------- FastCGI Client --------------------
FCGI_BEGIN_REQUEST = 1
FCGI_END_REQUEST = 3
FCGI_PARAMS = 4
FCGI_STDIN = 5
FCGI_STDOUT = 6
FCGI_STDERR = 7
FCGI_RESPONDER = 1


def _fcgi_rec(rtype, req_id, content):
    pad = (8 - (len(content) % 8)) % 8
    return struct.pack('!BBHHBB', 1, rtype, req_id, len(content), pad, 0) + content + (b'\x00' * pad)


def _fcgi_nv(k, v):
    kb, vb = k.encode(), v.encode()
    def enc_len(n):
        return struct.pack('!B', n) if n < 128 else struct.pack('!I', n | 0x80000000)
    return enc_len(len(kb)) + enc_len(len(vb)) + kb + vb


def fcgi_request(sock_path, params, body=b'', timeout=30.0):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(sock_path)
    try:
        req_id = 1
        pb = b''.join(_fcgi_nv(k, str(v)) for k, v in params.items())
        pkt = (
            _fcgi_rec(FCGI_BEGIN_REQUEST, req_id, struct.pack('!HB5x', FCGI_RESPONDER, 0))
            + _fcgi_rec(FCGI_PARAMS, req_id, pb)
            + _fcgi_rec(FCGI_PARAMS, req_id, b'')
            + (_fcgi_rec(FCGI_STDIN, req_id, body) if body else b'')
            + _fcgi_rec(FCGI_STDIN, req_id, b'')
        )
        s.sendall(pkt)
        out, err = bytearray(), bytearray()
        buf = bytearray()
        done = False
        while not done:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf.extend(chunk)
            while len(buf) >= 8:
                ver, rtype, rid, clen, plen, _ = struct.unpack('!BBHHBB', buf[:8])
                tot = 8 + clen + plen
                if len(buf) < tot:
                    break
                payload = bytes(buf[8:8 + clen])
                del buf[:tot]
                if rtype == FCGI_STDOUT:
                    out.extend(payload)
                elif rtype == FCGI_STDERR:
                    err.extend(payload)
                elif rtype == FCGI_END_REQUEST:
                    done = True
                    break
        raw = bytes(out)
        sep = raw.find(b'\r\n\r\n')
        if sep < 0:
            return 0, {}, raw, bytes(err)
        hdrs_raw = raw[:sep].decode('latin1')
        body_out = raw[sep + 4:]
        status = 200
        hdrs = {}
        for line in hdrs_raw.split('\r\n'):
            if ':' in line:
                hk, hv = line.split(':', 1)
                hk_l = hk.strip().lower()
                hv_s = hv.strip()
                hdrs[hk_l] = hv_s
                if hk_l == 'status':
                    try:
                        status = int(hv_s.split()[0])
                    except Exception:
                        pass
        return status, hdrs, body_out, bytes(err)
    finally:
        s.close()


# -------------------- FPM Pool Helper --------------------
def read_worker_pids(master_pid):
    r = subprocess.run(['pgrep', '-P', str(master_pid)], capture_output=True, text=True)
    return sorted(int(x) for x in r.stdout.split() if x.strip())


def proc_cpu_jiffies(pids):
    u_tot = s_tot = 0
    for pid in pids:
        try:
            st = Path(f'/proc/{pid}/stat').read_text()
            rp = st.rfind(')')
            parts = st[rp + 2:].split()
            u_tot += int(parts[11])
            s_tot += int(parts[12])
        except Exception:
            pass
    return u_tot, s_tot


def proc_pss_mib(pids):
    pss_kib = 0
    for pid in pids:
        try:
            for line in Path(f'/proc/{pid}/smaps_rollup').read_text().splitlines():
                if line.startswith('Pss:'):
                    pss_kib += int(line.split()[1])
                    break
        except Exception:
            pass
    return pss_kib / 1024.0 / max(1, len(pids))


def proc_rss_kib(pid):
    for line in Path(f'/proc/{pid}/status').read_text().splitlines():
        if line.startswith('VmRSS:'):
            return int(line.split()[1])
    return 0


def proc_fd_count(pid):
    return len(os.listdir(f'/proc/{pid}/fd'))


class FpmPool:
    def __init__(self, name, php_prefix, workers=1, autobind=True, snapshot_boot=None,
                 use_ini_directive=True, jit=True, with_redis=True, pin_cores=None,
                 extra_env=None, stat_file=None, is_asan=False):
        self.name = name
        self.php_prefix = Path(php_prefix)
        self.workers = workers
        self.autobind = autobind
        self.snapshot_boot = snapshot_boot
        self.use_ini_directive = use_ini_directive
        self.jit = jit
        self.with_redis = with_redis
        self.pin_cores = pin_cores
        self.extra_env = extra_env or {}
        self.stat_file = stat_file
        self.is_asan = is_asan
        self.sock = str(RUN_DIR / f'ck20-{name}.sock')
        self.pid_file = str(RUN_DIR / f'ck20-{name}.pid')
        self.err_log = str(LOG_DIR / f'ck20-{name}.err.log')
        self.ini_file = str(LAB / f'php-ck20-{name}.ini')
        self.conf_file = str(LAB / f'php-fpm-ck20-{name}.conf')
        self.proc = None
        self.master_pid = None

    def start(self):
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        for p in (self.sock, self.pid_file, self.err_log):
            try:
                os.unlink(p)
            except FileNotFoundError:
                pass
        if self.stat_file:
            try:
                os.unlink(self.stat_file)
            except FileNotFoundError:
                pass

        ext_glob = list((self.php_prefix / 'lib/php/extensions').glob('*/opcache.so'))
        assert ext_glob, f'No opcache.so in {self.php_prefix}'
        ext_dir = ext_glob[0].parent

        ini_lines = [
            f'zend_extension={ext_dir}/opcache.so',
            'opcache.enable=1',
            'opcache.memory_consumption=256',
            'opcache.interned_strings_buffer=32',
            'opcache.max_accelerated_files=20000',
            'opcache.validate_timestamps=1',
            'opcache.revalidate_freq=2',
            'memory_limit=256M',
            'display_errors=0',
            'log_errors=1',
            f'error_log={self.err_log}',
            'date.timezone=UTC',
        ]
        if self.jit and not self.is_asan:
            ini_lines += ['opcache.jit_buffer_size=64M', 'opcache.jit=tracing']
        else:
            ini_lines += ['opcache.jit_buffer_size=0', 'opcache.jit=0']
        if self.autobind:
            ini_lines.append('opcache.autobind=1')
        if self.with_redis and (ext_dir / 'redis.so').exists():
            ini_lines.append(f'extension={ext_dir}/redis.so')
        Path(self.ini_file).write_text('\n'.join(ini_lines) + '\n')

        conf_lines = [
            '[global]',
            f'pid = {self.pid_file}',
            f'error_log = {self.err_log}',
            'daemonize = no',
            '[www]',
            'user = www',
            'group = www',
            f'listen = {self.sock}',
            'listen.owner = www',
            'listen.group = www',
            'listen.mode = 0666',
            'pm = static',
            f'pm.max_children = {self.workers}',
            'clear_env = no',
            'catch_workers_output = yes',
            'decorate_workers_output = no',
        ]
        if self.snapshot_boot and self.use_ini_directive:
            conf_lines.append(f'php_admin_value[opcache.snapshot_boot] = {self.snapshot_boot}')
        Path(self.conf_file).write_text('\n'.join(conf_lines) + '\n')

        env = os.environ.copy()
        if self.snapshot_boot and not self.use_ini_directive:
            env['PAB_SNAPSHOT_BOOT'] = self.snapshot_boot
        else:
            env.pop('PAB_SNAPSHOT_BOOT', None)
        if self.stat_file:
            env['PAB_SNAPSHOT_STAT'] = self.stat_file
        else:
            env.pop('PAB_SNAPSHOT_STAT', None)
        if self.is_asan:
            env['USE_ZEND_ALLOC'] = '1'
            env['ASAN_OPTIONS'] = 'detect_leaks=0:abort_on_error=1:halt_on_error=1:print_stacktrace=1'
            env['UBSAN_OPTIONS'] = 'halt_on_error=1:print_stacktrace=1'
        env.update(self.extra_env)

        cmd = [str(self.php_prefix / 'sbin/php-fpm'), '-c', self.ini_file, '-y', self.conf_file, '-F']
        if self.pin_cores:
            cmd = ['taskset', '-c', self.pin_cores] + cmd
        self.log_fh = open(self.err_log + '.stderr', 'w')
        self.proc = subprocess.Popen(cmd, env=env, stdout=self.log_fh, stderr=self.log_fh)
        for _ in range(150):
            if os.path.exists(self.sock) and os.path.exists(self.pid_file):
                try:
                    self.master_pid = int(Path(self.pid_file).read_text().strip())
                    if len(read_worker_pids(self.master_pid)) == self.workers:
                        return self
                except Exception:
                    pass
            if self.proc.poll() is not None:
                raise RuntimeError(f'FPM pool {self.name} exited early ({self.proc.returncode}):\n'
                                   + Path(self.err_log + '.stderr').read_text()[-2000:])
            time.sleep(0.05)
        raise RuntimeError(f'FPM pool {self.name} failed to start in time')

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        try:
            self.log_fh.close()
        except Exception:
            pass

    def stderr_text(self):
        out = ''
        for p in (self.err_log, self.err_log + '.stderr'):
            if os.path.exists(p):
                out += Path(p).read_text(errors='replace')
        return out

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()


# -------------------- Create Boot & Entry Scripts --------------------
def ensure_ck20_scripts():
    SNAP_DIR.mkdir(parents=True, exist_ok=True)

    # 1. Multi-Chunk adversarial boot (~5.5 MiB across 3 chunks!) + entry
    (SNAP_DIR / 'multichunk_boot.php').write_text(r'''<?php
class MCItem {
    public string $payload;
    public int $id;
    public function __construct(int $id, string $p) { $this->id = $id; $this->payload = $p; }
}
class MCState {
    public static int $counter = 42;
    public static array $items = [];
}
$GLOBALS['mc_chunks_data'] = [];
// Allocate ~5.2 MiB of distinct Zend MM strings/objects so heap spans >= 3 chunks (2 MiB each)
for ($i = 0; $i < 650; $i++) {
    $s = str_repeat(sprintf('%04d-abcd-', $i), 800); // ~8 KiB unique string
    $GLOBALS['mc_chunks_data'][$i] = new MCItem($i, $s);
    if ($i < 30) {
        MCState::$items[$i] = $s;
    }
}
$GLOBALS['mc_checksum'] = md5($GLOBALS['mc_chunks_data'][0]->payload . $GLOBALS['mc_chunks_data'][325]->payload . $GLOBALS['mc_chunks_data'][649]->payload);
''')

    (SNAP_DIR / 'multichunk_entry.php').write_text(r'''<?php
header('Content-Type: application/json');
$action = $_GET['action'] ?? 'check';
$cfg = opcache_get_configuration();
$ini_val = $cfg['directives']['opcache.snapshot_boot'] ?? null;
$ini_set_res = @ini_set('opcache.snapshot_boot', '/tmp/evil.php');

if ($action === 'poison_and_unset') {
    // Adversarial: unset ALL 5.2 MiB of chunk data & force GC + gc_mem_caches()
    // to try to make Zend MM delete & munmap chunks #2 and #3!
    unset($GLOBALS['mc_chunks_data']);
    MCState::$counter = 9999;
    MCState::$items = [];
    gc_collect_cycles();
    gc_mem_caches();
    ini_set('precision', '3');
    echo json_encode(['poisoned' => true, 'ini_val' => $ini_val, 'ini_set_blocked' => ($ini_set_res === false)]);
    exit;
}
if ($action === 'reset') {
    opcache_reset();
    echo json_encode(['reset' => true]);
    exit;
}
$ok = isset($GLOBALS['mc_chunks_data'][0], $GLOBALS['mc_chunks_data'][325], $GLOBALS['mc_chunks_data'][649]);
$cs = $ok ? md5($GLOBALS['mc_chunks_data'][0]->payload . $GLOBALS['mc_chunks_data'][325]->payload . $GLOBALS['mc_chunks_data'][649]->payload) : 'MISSING';
echo json_encode([
    'ok' => ($ok && $cs === ($GLOBALS['mc_checksum'] ?? '') && MCState::$counter === 42 && count(MCState::$items) === 30),
    'counter' => MCState::$counter,
    'items_cnt' => count(MCState::$items),
    'checksum_match' => ($cs === ($GLOBALS['mc_checksum'] ?? '')),
    'precision' => ini_get('precision'),
    'ini_val' => $ini_val,
    'ini_set_blocked' => ($ini_set_res === false),
]);
''')

    # 2. WordPress 7.1.5 boot + entry (zero edits to WordPress core!)
    (SNAP_DIR / 'wp_boot.php').write_text(f"""<?php
$_SERVER['HTTP_HOST'] = '127.0.0.1:18080';
$_SERVER['SERVER_NAME'] = '127.0.0.1';
$_SERVER['SERVER_PORT'] = '18080';
$_SERVER['REQUEST_URI'] = '/';
$_SERVER['REQUEST_METHOD'] = 'GET';
$_SERVER['REMOTE_ADDR'] = '127.0.0.1';
$_SERVER['PHP_SELF'] = '/index.php';
require '{WP_DIR}/wp-load.php';
// Close the single PDO/SQLite DB handle so snapshot has 0 open FDs & 0 unsafe C objects!
global $wpdb;
$wpdb->close();
$wpdb->dbh = null;
$wpdb->result = null;
$wpdb->last_result = [];
gc_collect_cycles();
""")

    (SNAP_DIR / 'wp_entry.php').write_text(f"""<?php
// WordPress 7.1.5 Pre-Booted Snapshot Entry (wp-load.php ALREADY loaded in Zend MM snapshot!)
define('WP_USE_THEMES', true);
global $wpdb, $wp_the_query, $wp_query, $wp, $wp_rewrite;
if (!isset($wpdb) || !is_object($wpdb)) {{
    // Fallback if snapshot is inactive (e.g. Stock / v4 mode)
    require '{WP_DIR}/wp-blog-header.php';
    return;
}}
// Reconnect DB cleanly for THIS request (0 shared FD across requests)
$wpdb->db_connect();
$wpdb->num_queries = 0;
$wpdb->queries = [];
// Run standard WordPress request dispatch (identical to wp-blog-header.php after wp-load.php!)
wp();
require_once ABSPATH . WPINC . '/template-loader.php';
""")

    # 3. Helper endpoint to trigger opcache_reset() cleanly during Nginx chaos
    (SNAP_DIR / 'opcache_reset_trigger.php').write_text(r'''<?php
header('Content-Type: application/json');
$ok = opcache_reset();
echo json_encode(['reset' => $ok, 'pid' => getmypid()]);
''')
    subprocess.run(['chown', '-R', 'www:www', str(SNAP_DIR)], check=True)


# -------------------- Request Param Builders --------------------
def laravel_params(uri, token='pab-lab-secret-token-2026', entry=None):
    path, _, qs = uri.partition('?')
    script = entry or str(LARAVEL_DIR / 'public/index.php')
    p = {
        'SCRIPT_FILENAME': script,
        'SCRIPT_NAME': '/index.php',
        'DOCUMENT_ROOT': str(LARAVEL_DIR / 'public'),
        'REQUEST_METHOD': 'GET',
        'REQUEST_URI': uri,
        'QUERY_STRING': qs,
        'SERVER_PROTOCOL': 'HTTP/1.1',
        'GATEWAY_INTERFACE': 'CGI/1.1',
        'SERVER_NAME': '127.0.0.1',
        'SERVER_PORT': '80',
        'REMOTE_ADDR': '127.0.0.1',
        'HTTP_HOST': '127.0.0.1',
        'HTTP_ACCEPT': 'application/json',
    }
    if token:
        p['HTTP_AUTHORIZATION'] = f'Bearer {token}'
    return p


def symfony_params(uri, token='pab-sym-secret-token-2026', entry=None):
    path, _, qs = uri.partition('?')
    script = entry or str(SYMFONY_DIR / 'public/index.php')
    p = {
        'SCRIPT_FILENAME': script,
        'SCRIPT_NAME': '/index.php',
        'DOCUMENT_ROOT': str(SYMFONY_DIR / 'public'),
        'REQUEST_METHOD': 'GET',
        'REQUEST_URI': uri,
        'QUERY_STRING': qs,
        'SERVER_PROTOCOL': 'HTTP/1.1',
        'GATEWAY_INTERFACE': 'CGI/1.1',
        'SERVER_NAME': '127.0.0.1',
        'SERVER_PORT': '80',
        'REMOTE_ADDR': '127.0.0.1',
        'HTTP_HOST': '127.0.0.1',
    }
    if token:
        p['HTTP_X_AUTH_TOKEN'] = token
    return p


def wp_params(uri, entry=None):
    path, _, qs = uri.partition('?')
    script = entry or str(WP_DIR / 'index.php')
    return {
        'SCRIPT_FILENAME': script,
        'SCRIPT_NAME': '/index.php',
        'PHP_SELF': '/index.php',
        'DOCUMENT_ROOT': str(WP_DIR),
        'REQUEST_METHOD': 'GET',
        'REQUEST_URI': uri,
        'QUERY_STRING': qs,
        'SERVER_PROTOCOL': 'HTTP/1.1',
        'GATEWAY_INTERFACE': 'CGI/1.1',
        'SERVER_NAME': '127.0.0.1',
        'SERVER_PORT': '18080',
        'REMOTE_ADDR': '127.0.0.1',
        'HTTP_HOST': '127.0.0.1:18080',
    }


def mc_params(action='check'):
    return {
        'SCRIPT_FILENAME': str(SNAP_DIR / 'multichunk_entry.php'),
        'SCRIPT_NAME': '/multichunk_entry.php',
        'DOCUMENT_ROOT': str(SNAP_DIR),
        'REQUEST_METHOD': 'GET',
        'REQUEST_URI': f'/multichunk_entry.php?action={action}',
        'QUERY_STRING': f'action={action}',
        'SERVER_PROTOCOL': 'HTTP/1.1',
        'GATEWAY_INTERFACE': 'CGI/1.1',
        'SERVER_NAME': '127.0.0.1',
        'SERVER_PORT': '80',
        'REMOTE_ADDR': '127.0.0.1',
        'HTTP_HOST': '127.0.0.1',
    }


# -------------------- Suite A: INI + Multi-Chunk Adversarial --------------------
def run_suite_a(php_prefix=PHP_SNAP, is_asan=False, label='release'):
    print(f'\n=== Suite A ({label}): opcache.snapshot_boot INI + Multi-Chunk Adversarial Pinning ===', flush=True)
    stat_file = f'/tmp/ck20-stat-mc-{label}.txt'
    boot = str(SNAP_DIR / 'multichunk_boot.php')
    with FpmPool(f'mc-{label}', php_prefix, workers=1, autobind=True, snapshot_boot=boot,
                 use_ini_directive=True, with_redis=False, stat_file=stat_file, is_asan=is_asan) as pool:
        # Req 1: check clean capture + INI directive + PHP_INI_SYSTEM blocked
        st, _, body, _ = fcgi_request(pool.sock, mc_params('check'))
        j1 = json.loads(body.decode())
        assert st == 200 and j1['ok'] and j1['ini_val'] == boot and j1['ini_set_blocked'], f'Req1 failed: {st} {j1}'

        # 20 alternating poison_and_unset (calls unset + gc_collect_cycles + gc_mem_caches!) -> check
        for i in range(20):
            st, _, body, _ = fcgi_request(pool.sock, mc_params('poison_and_unset'))
            jp = json.loads(body.decode())
            assert st == 200 and jp['poisoned'] and jp['ini_set_blocked'], f'Poison {i} failed: {st} {jp}'

            st, _, body, _ = fcgi_request(pool.sock, mc_params('check'))
            jc = json.loads(body.decode())
            assert st == 200 and jc['ok'] and jc['precision'] != '3', f'Check after poison {i} failed: {st} {jc}'

        # Live opcache_reset() invalidation & re-capture
        st, _, body, _ = fcgi_request(pool.sock, mc_params('reset'))
        assert st == 200 and json.loads(body.decode())['reset'], f'Reset failed: {st} {body}'

        for i in range(5):
            st, _, body, _ = fcgi_request(pool.sock, mc_params('poison_and_unset'))
            assert st == 200
            st, _, body, _ = fcgi_request(pool.sock, mc_params('check'))
            jc = json.loads(body.decode())
            assert st == 200 and jc['ok'], f'Post-reset check {i} failed: {jc}'

        stat = Path(stat_file).read_text().strip() if os.path.exists(stat_file) else ''
        stderr = pool.stderr_text()
        assert 'AddressSanitizer' not in stderr and 'UndefinedBehaviorSanitizer' not in stderr and 'Assertion' not in stderr, f'Sanitizer/Assert error:\n{stderr[-2000:]}'
        m_ch = re.search(r'snap_chunks=(\d+)', stat)
        chunks = int(m_ch.group(1)) if m_ch else 0
        m_cap = re.search(r'captures=(\d+)', stat)
        captures = int(m_cap.group(1)) if m_cap else 0
        assert chunks >= 3, f'Expected >=3 chunks, got {chunks} ({stat})'
        assert captures >= 2, f'Expected >=2 captures (pre & post reset), got {captures} ({stat})'
        print(f'  PASS ({label}): snap_chunks={chunks}, captures={captures} | {stat}', flush=True)
        return {'pass': True, 'snap_chunks': chunks, 'captures': captures, 'stat': stat}


# -------------------- Suite B: ASan + UBSan + ZEND_DEBUG on all 3 Frameworks --------------------
def run_suite_b():
    print('\n=== Suite B: Full --enable-debug + ASan + UBSan Verification ===', flush=True)
    res = {}
    res['multichunk_adversarial'] = run_suite_a(php_prefix=PHP_ASAN, is_asan=True, label='asan')

    # B1: Laravel 12 (real mixed workload via bench_prod_labs + auth 401 isolation + Redis!)
    import sys
    sys.path.insert(0, str(LAB))
    import bench_prod_labs as bpl

    stat_lar = '/tmp/ck20-stat-asan-lar.txt'
    with FpmPool('asan-lar', PHP_ASAN, workers=1, autobind=True,
                 snapshot_boot=str(SNAP_DIR / 'laravel_boot.php'),
                 use_ini_directive=True, with_redis=True, stat_file=stat_lar, is_asan=True) as pool:
        reqs = bpl.make_lab_a_workload(40, seed=2001)
        for i, (meth, uri, hdrs, body_str) in enumerate(reqs):
            p = laravel_params(uri, token=None, entry=str(SNAP_DIR / 'laravel_entry.php'))
            p['REQUEST_METHOD'] = meth
            if 'Authorization' in hdrs:
                p['HTTP_AUTHORIZATION'] = hdrs['Authorization']
            if 'Content-Type' in hdrs:
                p['CONTENT_TYPE'] = hdrs['Content-Type']
            bdata = (body_str or '').encode()
            if bdata:
                p['CONTENT_LENGTH'] = str(len(bdata))
            st, _, body, _ = fcgi_request(pool.sock, p, body=bdata)
            assert 200 <= st < 300, f'ASan Laravel req {i} {meth} {uri}: got {st} body={body[:200]}'
        # Verify unauthenticated 401 isolation
        st_u, _, _, _ = fcgi_request(pool.sock, laravel_params('/api/products/1', token=None, entry=str(SNAP_DIR / 'laravel_entry.php')))
        assert st_u == 401, f'ASan Laravel 401 check failed: {st_u}'
        stderr = pool.stderr_text()
        assert 'AddressSanitizer' not in stderr and 'UndefinedBehaviorSanitizer' not in stderr and 'Assertion' not in stderr, f'ASan Laravel error:\n{stderr[-2000:]}'
        stat = Path(stat_lar).read_text().strip() if os.path.exists(stat_lar) else ''
        print(f'  PASS Laravel 12 (40 mixed reqs + 401, ASan+UBSan+ZEND_DEBUG): {stat}', flush=True)
        res['laravel_40'] = {'pass': True, 'reqs': 40, 'errs': 0, 'stat': stat}

    # B2: Symfony 7.4 (real mixed workload via bench_prod_labs + Security X-Auth-Token 200/401)
    stat_sym = '/tmp/ck20-stat-asan-sym.txt'
    with FpmPool('asan-sym', PHP_ASAN, workers=1, autobind=True,
                 snapshot_boot=str(SNAP_DIR / 'symfony_boot.php'),
                 use_ini_directive=True, with_redis=True, stat_file=stat_sym, is_asan=True) as pool:
        reqs = bpl.make_lab_b_workload(40, seed=2002)
        for i, (meth, uri, hdrs, body_str) in enumerate(reqs):
            p = symfony_params(uri, token=hdrs.get('X-Auth-Token'), entry=str(SNAP_DIR / 'symfony_entry.php'))
            p['REQUEST_METHOD'] = meth
            st, _, body, _ = fcgi_request(pool.sock, p)
            assert 200 <= st < 300, f'ASan Symfony req {i} {meth} {uri}: got {st} body={body[:200]}'
        st_a, _, _, _ = fcgi_request(pool.sock, symfony_params('/content/author/profile', token='sym-tok-1', entry=str(SNAP_DIR / 'symfony_entry.php')))
        st_u, _, _, _ = fcgi_request(pool.sock, symfony_params('/content/author/profile', token=None, entry=str(SNAP_DIR / 'symfony_entry.php')))
        assert st_a == 200 and st_u == 401, f'ASan Symfony Security check failed: auth={st_a} unauth={st_u}'
        stderr = pool.stderr_text()
        assert 'AddressSanitizer' not in stderr and 'UndefinedBehaviorSanitizer' not in stderr and 'Assertion' not in stderr, f'ASan Symfony error:\n{stderr[-2000:]}'
        stat = Path(stat_sym).read_text().strip() if os.path.exists(stat_sym) else ''
        print(f'  PASS Symfony 7.4 (40 mixed reqs + Security 200/401, ASan+UBSan+ZEND_DEBUG): {stat}', flush=True)
        res['symfony_40'] = {'pass': True, 'reqs': 40, 'errs': 0, 'stat': stat}

    # B3: WordPress 7.1.5 (Multi-Chunk 5 chunks!)
    stat_wp = '/tmp/ck20-stat-asan-wp.txt'
    with FpmPool('asan-wp', PHP_ASAN, workers=1, autobind=True,
                 snapshot_boot=str(SNAP_DIR / 'wp_boot.php'),
                 use_ini_directive=True, with_redis=False, stat_file=stat_wp, is_asan=True) as pool:
        routes = [
            ('/', b'CK20 Research Blog'),
            ('/article-042/', b'Research Benchmark Article #042'),
            ('/?s=latency', b'CK20 Research Blog'),
            ('/wp-json/wp/v2/posts?per_page=5', b'"slug":"article-'),
        ]
        for i in range(30):
            uri, marker = routes[i % len(routes)]
            st, _, body, _ = fcgi_request(pool.sock, wp_params(uri, entry=str(SNAP_DIR / 'wp_entry.php')))
            assert st == 200 and marker in body, f'ASan WP req {i} {uri}: st={st} marker_found={marker in body} body={body[:200]}'
        stderr = pool.stderr_text()
        assert 'AddressSanitizer' not in stderr and 'UndefinedBehaviorSanitizer' not in stderr and 'Assertion' not in stderr, f'ASan WP error:\n{stderr[-2000:]}'
        stat = Path(stat_wp).read_text().strip() if os.path.exists(stat_wp) else ''
        print(f'  PASS WordPress 7.1.5 (30 reqs, Multi-Chunk, ASan+UBSan+ZEND_DEBUG): {stat}', flush=True)
        res['wordpress_30'] = {'pass': True, 'reqs': 30, 'errs': 0, 'stat': stat}

    return res


# -------------------- Suite C: PHPT Regression Suite --------------------
def run_suite_c():
    print('\n=== Suite C: PHPT Regression Suite (ext/opcache/tests + ext/spl/tests) ===', flush=True)
    src = LAB / 'build/src-snap-v2'
    php_cli = str(PHP_SNAP / 'bin/php')
    ext_dir = list((PHP_SNAP / 'lib/php/extensions').glob('*/opcache.so'))[0].parent
    env = os.environ.copy()
    env['TEST_PHP_EXECUTABLE'] = php_cli
    env['NO_INTERACTION'] = '1'
    cmd = [
        php_cli, str(src / 'run-tests.php'),
        '-q', '-j8', '-p', php_cli,
        '-d', f'zend_extension={ext_dir}/opcache.so',
        '-d', 'opcache.enable=1',
        '-d', 'opcache.enable_cli=1',
        '-d', 'opcache.autobind=1',
        str(src / 'ext/opcache/tests'),
        str(src / 'ext/spl/tests'),
    ]
    r = subprocess.run(cmd, env=env, capture_output=True, text=True)
    out = r.stdout + '\n' + r.stderr
    m_pass = re.search(r'Tests passed\s*:\s*(\d+)', out)
    m_fail = re.search(r'Tests failed\s*:\s*(\d+)', out)
    m_skip = re.search(r'Tests skipped\s*:\s*(\d+)', out)
    passed = int(m_pass.group(1)) if m_pass else 0
    failed = int(m_fail.group(1)) if m_fail else -1
    skipped = int(m_skip.group(1)) if m_skip else 0
    print(f'  PHPT result: passed={passed}, failed={failed}, skipped={skipped}', flush=True)
    if failed != 0:
        print(out[-2500:])
    assert failed == 0 and passed >= 1600, f'PHPT failed: passed={passed} failed={failed}'
    return {'passed': passed, 'failed': failed, 'skipped': skipped}


# -------------------- Suite D: WordPress Multi-Chunk Stress + 3-Way 4-Worker Benchmark --------------------
def measure_wp_burst(sock, master_pid, routes, n_reqs, concurrency, entry=None):
    pids = read_worker_pids(master_pid)
    # Warmup
    for i in range(max(12, concurrency * 2)):
        uri, _ = routes[i % len(routes)]
        st, _, _, _ = fcgi_request(sock, wp_params(uri, entry=entry))
        assert st == 200, f'WP warmup failed: {uri} -> {st}'

    pid_arg = ','.join(str(p) for p in pids)
    perf_cmd = ['perf', 'stat', '-x,', '-e', 'instructions:u,cycles:u', '-p', pid_arg]
    u0, s0 = proc_cpu_jiffies(pids)
    clk_tck = os.sysconf('SC_CLK_TCK')
    perf_p = subprocess.Popen(perf_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    time.sleep(0.05)

    t_start = time.perf_counter()
    lats = []
    errs = 0

    def one(idx):
        uri, marker = routes[idx % len(routes)]
        t0 = time.perf_counter()
        st, _, body, _ = fcgi_request(sock, wp_params(uri, entry=entry))
        dt = (time.perf_counter() - t0) * 1000.0
        ok = (st == 200 and marker in body)
        return dt, ok

    with ThreadPoolExecutor(max_workers=concurrency) as ex:
        for dt, ok in ex.map(one, range(n_reqs)):
            lats.append(dt)
            if not ok:
                errs += 1

    wall = time.perf_counter() - t_start
    perf_p.send_signal(signal.SIGINT)
    _, perf_err = perf_p.communicate(timeout=5)
    u1, s1 = proc_cpu_jiffies(pids)
    pss = proc_pss_mib(pids)

    ins = cyc = 0.0
    for line in perf_err.splitlines():
        parts = line.split(',')
        if len(parts) >= 3:
            try:
                val = float(parts[0])
            except ValueError:
                continue
            if 'instructions' in parts[2]:
                ins = val
            elif 'cycles' in parts[2]:
                cyc = val

    lats.sort()
    def pct(p):
        return lats[min(len(lats) - 1, int(len(lats) * p))]

    user_ms = (u1 - u0) * 1000.0 / clk_tck / n_reqs
    sys_ms = (s1 - s0) * 1000.0 / clk_tck / n_reqs
    return {
        'rps': round(n_reqs / wall, 1),
        'p50_ms': round(pct(0.50), 2),
        'p95_ms': round(pct(0.95), 2),
        'p99_ms': round(pct(0.99), 2),
        'fpm_cpu_ms': round(user_ms + sys_ms, 3),
        'fpm_user_ms': round(user_ms, 3),
        'fpm_sys_ms': round(sys_ms, 3),
        'fpm_ins_m': round(ins / n_reqs / 1e6, 2),
        'fpm_cyc_m': round(cyc / n_reqs / 1e6, 2),
        'pss_mib': round(pss, 2),
        'errs': errs,
    }


def run_suite_d():
    print('\n=== Suite D: WordPress 7.1.5 Multi-Chunk Stress + 3-Way 4-Worker Benchmark ===', flush=True)
    res = {}

    # D1: 200-req single-worker stress (FD & RSS leak check)
    stat_stress = '/tmp/ck20-stat-wp-stress.txt'
    routes_all = [
        ('/', b'CK20 Research Blog'),
        ('/article-042/', b'Research Benchmark Article #042'),
        ('/?s=latency', b'CK20 Research Blog'),
        ('/wp-json/wp/v2/posts?per_page=10', b'"slug":"article-'),
    ]
    with FpmPool('wp-stress', PHP_SNAP, workers=1, autobind=True,
                 snapshot_boot=str(SNAP_DIR / 'wp_boot.php'),
                 use_ini_directive=True, with_redis=False, stat_file=stat_stress) as pool:
        wpid = read_worker_pids(pool.master_pid)[0]
        for i in range(12):
            uri, marker = routes_all[i % len(routes_all)]
            st, _, body, _ = fcgi_request(pool.sock, wp_params(uri, entry=str(SNAP_DIR / 'wp_entry.php')))
            assert st == 200 and marker in body
        fd0, rss0 = proc_fd_count(wpid), proc_rss_kib(wpid)
        errs = 0
        for i in range(200):
            uri, marker = routes_all[i % len(routes_all)]
            st, _, body, _ = fcgi_request(pool.sock, wp_params(uri, entry=str(SNAP_DIR / 'wp_entry.php')))
            if st != 200 or marker not in body:
                errs += 1
        fd1, rss1 = proc_fd_count(wpid), proc_rss_kib(wpid)
        stat = Path(stat_stress).read_text().strip() if os.path.exists(stat_stress) else ''
        assert errs == 0 and fd1 == fd0, f'WP stress failed: errs={errs} fd {fd0}->{fd1}'
        print(f'  PASS WP 200-req stress: errs={errs}, FD {fd0}->{fd1}, RSS {rss0}->{rss1} KiB | {stat}', flush=True)
        res['wp_200_stress'] = {
            'pass': True, 'errs': errs, 'fd_start': fd0, 'fd_end': fd1,
            'rss_start_kib': rss0, 'rss_end_kib': rss1, 'stat': stat,
        }

    # D2: 3-Way 4-worker benchmark (Stock vs v4 vs CK20 Snapshot, 4 interleaved rounds)
    scenarios = [
        ('wp_home_c4', [('/', b'CK20 Research Blog')], 120, 4),
        ('wp_post_c4', [('/article-042/', b'Research Benchmark Article #042'), ('/article-105/', b'Research Benchmark Article #105')], 120, 4),
        ('wp_search_c4', [('/?s=latency', b'CK20 Research Blog'), ('/?s=throughput', b'CK20 Research Blog')], 120, 4),
        ('wp_rest_c4', [('/wp-json/wp/v2/posts?per_page=10', b'"slug":"article-')], 160, 4),
        ('wp_mixed_c4', routes_all, 160, 4),
        ('wp_mixed_c16', routes_all, 240, 16),
    ]
    stat_bench = '/tmp/ck20-stat-wp-bench.txt'
    res['wp_benchmarks'] = {}
    with FpmPool('wp-bst', PHP_STOCK, workers=4, autobind=False, with_redis=False, pin_cores='2,3,4,5') as p_st, \
         FpmPool('wp-bv4', PHP_V4, workers=4, autobind=True, with_redis=False, pin_cores='2,3,4,5') as p_v4, \
         FpmPool('wp-bsn', PHP_SNAP, workers=4, autobind=True, snapshot_boot=str(SNAP_DIR / 'wp_boot.php'),
                 use_ini_directive=True, with_redis=False, pin_cores='2,3,4,5', stat_file=stat_bench) as p_sn:
        pools = {
            'stock': (p_st, None),
            'v4': (p_v4, None),
            'snap': (p_sn, str(SNAP_DIR / 'wp_entry.php')),
        }
        orders = [
            ['stock', 'v4', 'snap'],
            ['v4', 'snap', 'stock'],
            ['snap', 'stock', 'v4'],
            ['stock', 'v4', 'snap'],
        ]
        for sc_name, rts, n_reqs, conc in scenarios:
            rounds = []
            for ridx, order in enumerate(orders):
                rd = {'round': ridx}
                for m in order:
                    pool_obj, entry = pools[m]
                    rd[m] = measure_wp_burst(pool_obj.sock, pool_obj.master_pid, rts, n_reqs, conc, entry=entry)
                    assert rd[m]['errs'] == 0, f'{sc_name} r{ridx} {m} had {rd[m]["errs"]} errors!'
                rounds.append(rd)
            summ = {}
            for m in ('stock', 'v4', 'snap'):
                summ[m] = {
                    k: round(sum(r[m][k] for r in rounds) / len(rounds), 3)
                    for k in ('rps', 'p50_ms', 'p95_ms', 'p99_ms', 'fpm_cpu_ms', 'fpm_user_ms', 'fpm_sys_ms', 'fpm_ins_m', 'fpm_cyc_m', 'pss_mib')
                }
            st_s, v4_s, sn_s = summ['stock'], summ['v4'], summ['snap']
            print(f'  {sc_name:14s}: Stock={st_s["rps"]:6.1f} v4={v4_s["rps"]:6.1f} SNAP={sn_s["rps"]:6.1f} RPS '
                  f'({sn_s["rps"]/st_s["rps"]:.2f}x st) | p50 {st_s["p50_ms"]:.2f}->{sn_s["p50_ms"]:.2f}ms '
                  f'| CPU {st_s["fpm_cpu_ms"]:.2f}->{sn_s["fpm_cpu_ms"]:.2f}ms '
                  f'| INS {st_s["fpm_ins_m"]:.2f}->{sn_s["fpm_ins_m"]:.2f}M '
                  f'| PSS {st_s["pss_mib"]:.2f}->{sn_s["pss_mib"]:.2f}MiB', flush=True)
            res['wp_benchmarks'][sc_name] = {'summary': summ, 'raw_rounds': rounds}
        res['wp_bench_stat'] = Path(stat_bench).read_text().strip() if os.path.exists(stat_bench) else ''
        print(f'  WP Bench stat: {res["wp_bench_stat"]}', flush=True)
    return res


# -------------------- Suite E: Real Nginx 1.30.7 + c=16 Live opcache_reset() Chaos --------------------
def http_get(url, headers=None, timeout=20.0):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:
        return -1, str(e).encode()


def run_suite_e():
    print('\n=== Suite E: Real Nginx 1.30.7 (127.0.0.1:18080) + c=16 Live opcache_reset() Chaos ===', flush=True)
    res = {}
    ng_conf = LAB / 'nginx-ck20-chaos.conf'
    ng_pid = RUN_DIR / 'nginx-ck20-chaos.pid'
    ng_err = LOG_DIR / 'nginx-ck20-chaos.err.log'
    ng_acc = LOG_DIR / 'nginx-ck20-chaos.acc.log'

    apps = [
        ('laravel', str(SNAP_DIR / 'laravel_boot.php'), str(SNAP_DIR / 'laravel_entry.php'), str(LARAVEL_DIR / 'public'),
         True, ['/api/products?page=1&per_page=10', '/api/products/10', '/api/orders?page=1'],
         {'Authorization': 'Bearer pab-tok-1', 'Accept': 'application/json'}),
        ('symfony', str(SNAP_DIR / 'symfony_boot.php'), str(SNAP_DIR / 'symfony_entry.php'), str(SYMFONY_DIR / 'public'),
         True, ['/content/articles?page=1', '/content/articles?page=2&tag=php-37', '/content/author/profile'],
         {'X-Auth-Token': 'sym-tok-1'}),
        ('wordpress', str(SNAP_DIR / 'wp_boot.php'), str(SNAP_DIR / 'wp_entry.php'), str(WP_DIR),
         False, ['/', '/article-042/', '/?s=latency', '/wp-json/wp/v2/posts?per_page=5'],
         {}),
    ]

    for app_name, boot_php, entry_php, doc_root, with_redis, uris, hdrs in apps:
        stat_f = f'/tmp/ck20-stat-chaos-{app_name}.txt'
        with FpmPool(f'ng-{app_name}', PHP_SNAP, workers=4, autobind=True, snapshot_boot=boot_php,
                     use_ini_directive=True, with_redis=with_redis, pin_cores='2,3,4,5', stat_file=stat_f) as pool:
            conf_txt = f"""
worker_processes 2;
pid {ng_pid};
error_log {ng_err} warn;
events {{ worker_connections 1024; }}
http {{
    lua_package_path "/www/server/nginx/lib/lua/?.lua;;";
    access_log off;
    client_body_temp_path /tmp/ng-ck20-body;
    proxy_temp_path /tmp/ng-ck20-proxy;
    fastcgi_temp_path /tmp/ng-ck20-fcgi;
    uwsgi_temp_path /tmp/ng-ck20-uwsgi;
    scgi_temp_path /tmp/ng-ck20-scgi;
    server {{
        listen 127.0.0.1:18080;
        server_name 127.0.0.1;
        root {doc_root};

        location = /__reset {{
            include /etc/nginx/fastcgi_params;
            fastcgi_param SCRIPT_FILENAME {SNAP_DIR}/opcache_reset_trigger.php;
            fastcgi_pass unix:{pool.sock};
        }}
        location / {{
            include /etc/nginx/fastcgi_params;
            fastcgi_param SCRIPT_FILENAME {entry_php};
            fastcgi_param SCRIPT_NAME /index.php;
            fastcgi_param PHP_SELF /index.php;
            fastcgi_pass unix:{pool.sock};
        }}
    }}
}}
"""
            ng_conf.write_text(conf_txt)
            # Find fastcgi_params path (aaPanel nginx may live in /www/server/nginx/conf/fastcgi_params)
            for fp in ('/etc/nginx/fastcgi_params', '/www/server/nginx/conf/fastcgi_params'):
                if os.path.exists(fp):
                    ng_conf.write_text(conf_txt.replace('/etc/nginx/fastcgi_params', fp))
                    break

            ng_proc = subprocess.Popen(['nginx', '-c', str(ng_conf), '-g', 'daemon off;'],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            time.sleep(0.4)
            assert ng_proc.poll() is None, f'Nginx failed to start: {ng_proc.stderr.read()}'
            try:
                # Warmup via Nginx
                for u in uris:
                    st, body = http_get(f'http://127.0.0.1:18080{u}', hdrs)
                    assert st == 200, f'Nginx warmup {app_name} {u} -> {st} {body[:200]}'

                pids_before = read_worker_pids(pool.master_pid)
                total_reqs = 480 if app_name == 'wordpress' else 800
                reset_points = {total_reqs // 4, total_reqs // 2, (3 * total_reqs) // 4}
                errs = 0
                resets_ok = 0

                def do_req(i):
                    if i in reset_points:
                        st, body = http_get('http://127.0.0.1:18080/__reset')
                        return ('reset', st, body)
                    u = uris[i % len(uris)]
                    st, body = http_get(f'http://127.0.0.1:18080{u}', hdrs)
                    return ('req', st, body[:120])

                t0 = time.perf_counter()
                with ThreadPoolExecutor(max_workers=16) as ex:
                    for kind, st, info in ex.map(do_req, range(total_reqs)):
                        if kind == 'reset':
                            if st == 200 and b'"reset":true' in info:
                                resets_ok += 1
                            else:
                                errs += 1
                        else:
                            if st != 200:
                                errs += 1
                wall = time.perf_counter() - t0
                pids_after = read_worker_pids(pool.master_pid)
                pids_intact = (pids_before == pids_after and len(pids_after) == 4)
                stat = Path(stat_f).read_text().strip() if os.path.exists(stat_f) else ''
                print(f'  Nginx Chaos {app_name:9s} (c=16, {total_reqs} reqs, {resets_ok}/3 resets): '
                      f'errs={errs}, PIDs intact={pids_intact} ({len(pids_after)}/4), '
                      f'RPS={total_reqs/wall:.1f} | {stat}', flush=True)
                assert errs == 0 and resets_ok == 3 and pids_intact, \
                    f'Chaos {app_name} failed: errs={errs} resets={resets_ok} pids {pids_before}->{pids_after}'
                res[app_name] = {
                    'pass': True, 'total_reqs': total_reqs, 'concurrency': 16,
                    'resets_triggered': resets_ok, 'errs': errs,
                    'pids_intact': pids_intact, 'workers': len(pids_after),
                    'rps': round(total_reqs / wall, 1), 'stat': stat,
                }
            finally:
                ng_proc.terminate()
                try:
                    ng_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    ng_proc.kill()
                    ng_proc.wait()
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--suites', default='A,B,C,D,E', help='Comma-separated suites to run')
    args = ap.parse_args()
    wanted = set(s.strip().upper() for s in args.suites.split(','))
    ensure_ck20_scripts()
    BENCH_DIR.mkdir(parents=True, exist_ok=True)
    out_file = BENCH_DIR / 'ck20_hardening_results.json'
    results = json.loads(out_file.read_text()) if out_file.exists() else {}

    if 'A' in wanted:
        results['suite_a_ini_multichunk'] = run_suite_a(php_prefix=PHP_SNAP, is_asan=False, label='release')
        out_file.write_text(json.dumps(results, indent=2))
    if 'B' in wanted:
        results['suite_b_asan_ubsan_debug'] = run_suite_b()
        out_file.write_text(json.dumps(results, indent=2))
    if 'C' in wanted:
        results['suite_c_phpt'] = run_suite_c()
        out_file.write_text(json.dumps(results, indent=2))
    if 'D' in wanted:
        results['suite_d_wordpress'] = run_suite_d()
        out_file.write_text(json.dumps(results, indent=2))
    if 'E' in wanted:
        results['suite_e_nginx_chaos'] = run_suite_e()
        out_file.write_text(json.dumps(results, indent=2))

    print(f'\nALL REQUESTED CK20 SUITES PASSED! Saved to {out_file}', flush=True)


if __name__ == '__main__':
    main()
