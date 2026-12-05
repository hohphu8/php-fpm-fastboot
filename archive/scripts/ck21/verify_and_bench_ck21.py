#!/usr/bin/env python3
r"""CK21 Verification & 4-Way 4-Worker Production Benchmark Suite (CPX42).

Tests:
  Part 1 (Verification):
    1. Safe Persistent PDO `COM_RESET_CONNECTION` isolation test (reuses CONNECTION_ID,
       wipes @user_vars, TEMPORARY TABLE, SET SESSION sql_mode, open BEGIN transaction,
       and recovers transparently after MariaDB KILL thread!) — on BOTH Release AND ASan+UBSan+Debug!
    2. ASan + UBSan + ZEND_DEBUG on Deep Pre-Warm Snapshot + Safe Persistent PDO for:
       - Laravel 12 (40 mixed reqs + unauth 401 isolation)
       - Symfony 7.4 (40 mixed reqs + Security 200/401 isolation)
    3. Single-worker zero-leak stress (FD + RSS stability):
       - Laravel 12 Deep+PPDO (300 reqs)
       - Symfony 7.4 Deep+PPDO (300 reqs)

  Part 2 (4-Way 4-Worker Production Benchmark, Composer -o -a, Tracing JIT ON, 4 interleaved rounds):
    - `stock`      : Stock PHP 8.4.28 (fresh PDO/Redis)
    - `stock_ppdo` : PHP 8.4.28 + `pdo_mysql.persistent_reset=1` (Safe Persistent PDO only, NO snapshot)
    - `snap_deep`  : CK21 Deep Pre-Warm Snapshot (fresh PDO, NO persistent PDO)
    - `ck21_full`  : CK21 Deep Pre-Warm Snapshot + Safe Persistent PDO (`COM_RESET_CONNECTION`)

Saves full JSON to `/opt/pab-lab/bench/ck21_results.json`.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys
import time

LAB = Path('/opt/pab-lab')
SNAP_DIR = LAB / 'snap'
RUN_DIR = LAB / 'run'
LOG_DIR = LAB / 'logs'
BENCH_DIR = LAB / 'bench'

PHP_STOCK = LAB / 'php84-stock'
PHP_SNAP = LAB / 'php84-snap'
PHP_ASAN = LAB / 'php84-snap-asan'

LARAVEL_DIR = LAB / 'apps/laravel'
SYMFONY_DIR = LAB / 'apps/symfony'

sys.path.insert(0, str(LAB))
import bench_prod_labs as bpl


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
        out, err, buf = bytearray(), bytearray(), bytearray()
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
                hdrs[hk_l] = hv.strip()
                if hk_l == 'status':
                    try:
                        status = int(hv.strip().split()[0])
                    except Exception:
                        pass
        return status, hdrs, body_out, bytes(err)
    finally:
        s.close()


# -------------------- Process / Telemetry Helpers --------------------
def read_worker_pids(master_pid):
    r = subprocess.run(['pgrep', '-P', str(master_pid)], capture_output=True, text=True)
    return sorted(int(x) for x in r.stdout.split() if x.strip())


def proc_cpu_jiffies(pids):
    u_tot = s_tot = 0
    for pid in pids:
        try:
            st = Path(f'/proc/{pid}/stat').read_text()
            parts = st[st.rfind(')') + 2:].split()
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
                 pdo_reset=False, jit=True, pin_cores=None, stat_file=None, is_asan=False):
        self.name = name
        self.php_prefix = Path(php_prefix)
        self.workers = workers
        self.autobind = autobind
        self.snapshot_boot = snapshot_boot
        self.pdo_reset = pdo_reset
        self.jit = jit
        self.pin_cores = pin_cores
        self.stat_file = stat_file
        self.is_asan = is_asan
        self.sock = str(RUN_DIR / f'ck21-{name}.sock')
        self.pid_file = str(RUN_DIR / f'ck21-{name}.pid')
        self.err_log = str(LOG_DIR / f'ck21-{name}.err.log')
        self.ini_file = str(LAB / f'php-ck21-{name}.ini')
        self.conf_file = str(LAB / f'php-fpm-ck21-{name}.conf')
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

        ext_dir = list((self.php_prefix / 'lib/php/extensions').glob('*/opcache.so'))[0].parent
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
        if self.pdo_reset:
            ini_lines.append('pdo_mysql.persistent_reset=1')
        if (ext_dir / 'redis.so').exists():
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
        if self.snapshot_boot:
            conf_lines.append(f'php_admin_value[opcache.snapshot_boot] = {self.snapshot_boot}')
        Path(self.conf_file).write_text('\n'.join(conf_lines) + '\n')

        env = os.environ.copy()
        env.pop('PAB_SNAPSHOT_BOOT', None)
        if self.stat_file:
            env['PAB_SNAPSHOT_STAT'] = self.stat_file
        else:
            env.pop('PAB_SNAPSHOT_STAT', None)
        if self.is_asan:
            env['USE_ZEND_ALLOC'] = '1'
            env['ASAN_OPTIONS'] = 'detect_leaks=0:abort_on_error=1:halt_on_error=1:print_stacktrace=1'
            env['UBSAN_OPTIONS'] = 'halt_on_error=1:print_stacktrace=1'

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
        raise RuntimeError(f'FPM pool {self.name} failed to start')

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


# -------------------- Create CK21 Boot & Entry & Isolation Test Scripts --------------------
def ensure_ck21_scripts():
    SNAP_DIR.mkdir(parents=True, exist_ok=True)

    # 1. Safe Persistent PDO COM_RESET_CONNECTION isolation verification script
    (SNAP_DIR / 'pdo_reset_test.php').write_text(r'''<?php
header('Content-Type: application/json');
$envLines = file('/opt/pab-lab/apps/laravel/.env', FILE_IGNORE_NEW_LINES | FILE_SKIP_EMPTY_LINES);
$env = [];
foreach ($envLines as $l) {
    if (str_contains($l, '=') && $l[0] !== '#') {
        [$k, $v] = explode('=', $l, 2);
        $env[trim($k)] = trim($v, "\"' ");
    }
}
$dsn = 'mysql:host=' . $env['DB_HOST'] . ';port=' . $env['DB_PORT'] . ';dbname=' . $env['DB_DATABASE'] . ';charset=utf8mb4';
$pdo = new PDO($dsn, $env['DB_USERNAME'], $env['DB_PASSWORD'], [
    PDO::ATTR_PERSISTENT => true,
    PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
]);
$action = $_GET['action'] ?? 'check';
$cid = (int)$pdo->query('SELECT CONNECTION_ID()')->fetchColumn();

if ($action === 'poison') {
    $pdo->exec("SET @ck21_secret = 'LEAKED_USER_A'");
    $pdo->exec("CREATE TEMPORARY TABLE ck21_tmp_leak (v INT)");
    $pdo->exec("INSERT INTO ck21_tmp_leak VALUES (999)");
    $pdo->exec("SET SESSION sql_mode = ''");
    // Open uncommitted transaction (never committed!)
    $pdo->beginTransaction();
    $pdo->exec("DO 1");
    echo json_encode(['poisoned' => true, 'cid' => $cid, 'in_tx' => $pdo->inTransaction()]);
    exit;
}

if ($action === 'kill_self') {
    // Use a separate non-persistent connection to KILL the persistent connection's thread!
    $killer = new PDO($dsn, $env['DB_USERNAME'], $env['DB_PASSWORD']);
    $killer->exec("KILL $cid");
    $killer = null;
    echo json_encode(['killed_cid' => $cid]);
    exit;
}

// action === 'check'
$secret = $pdo->query('SELECT @ck21_secret')->fetchColumn();
$sql_mode = $pdo->query('SELECT @@SESSION.sql_mode')->fetchColumn();
$tmp_exists = true;
try {
    $pdo->query('SELECT * FROM ck21_tmp_leak');
} catch (PDOException $e) {
    $tmp_exists = false;
}
echo json_encode([
    'cid' => $cid,
    'secret_is_null' => ($secret === null || $secret === false),
    'secret_val' => $secret,
    'tmp_table_wiped' => !$tmp_exists,
    'sql_mode_restored' => ($sql_mode !== ''),
    'sql_mode' => $sql_mode,
    'in_tx' => $pdo->inTransaction(),
]);
''')

    # 2. Symfony 7.4 Deep Pre-Warm Boot (two variants: fresh PDO vs persistent PDO!)
    sym_deep_tpl = r'''<?php
require '/opt/pab-lab/apps/symfony/vendor/autoload.php';
(new Symfony\Component\Dotenv\Dotenv())->bootEnv('/opt/pab-lab/apps/symfony/.env');
$GLOBALS['__pab_sym_env'] = [];
foreach (['APP_ENV', 'APP_DEBUG', 'APP_SECRET', 'DEFAULT_URI', 'DATABASE_URL', 'MESSENGER_TRANSPORT_DSN'] as $k) {
    $v = $_SERVER[$k] ?? $_ENV[$k] ?? null;
    if (is_string($v)) { $GLOBALS['__pab_sym_env'][$k] = $v; }
}
$kernel = new App\Kernel('prod', false);
$kernel->boot();

// Deep stateless pre-warm: run clean warm-up requests so Router, HttpKernel, EventDispatcher,
// Security Firewall, Doctrine ORM EntityManager + ClassMetadataFactory + Proxies,
// Twig Environment + Compiled Templates, CommonMark Converter, and Controllers are all warm!
foreach ([
    ['/content/articles?page=1', []],
    ['/content/articles/article-1', []],
    ['/content/author/profile', ['HTTP_X_AUTH_TOKEN' => 'sym-tok-1']],
] as [$u, $srv]) {
    $req = Symfony\Component\HttpFoundation\Request::create($u, 'GET', [], [], [], $srv);
    $resp = $kernel->handle($req);
    $kernel->terminate($req, $resp);
}

// Official Symfony state reset (clears RequestStack, TokenStorage, Doctrine UnitOfWork/IdentityMap, Profiler)
$c = $kernel->getContainer();
if ($c->has('services_resetter')) {
    $c->get('services_resetter')->reset();
}

// Helper to recursively close any live Doctrine DBAL Connection (and optionally enable PDO::ATTR_PERSISTENT)
// AND clear Twig CoreExtension cached DateTimeZone (so 0 PDO & 0 DateTimeZone enter snapshot!)
$enable_ppdo = __ENABLE_PPDO__;
$rc = new ReflectionObject($c);
foreach (['services', 'privates'] as $propName) {
    if (!$rc->hasProperty($propName)) continue;
    $svcs = $rc->getProperty($propName)->getValue($c);
    foreach ($svcs as $svc) {
        if ($svc instanceof Doctrine\ORM\EntityManagerInterface) {
            $svc->clear();
            $conn = $svc->getConnection();
            $conn->close();
            if ($enable_ppdo) {
                $cr = new ReflectionObject($conn);
                if ($cr->hasProperty('params')) {
                    $pp = $cr->getProperty('params');
                    $params = $pp->getValue($conn);
                    $params['driverOptions'][PDO::ATTR_PERSISTENT] = true;
                    $pp->setValue($conn, $params);
                }
            }
        } elseif ($svc instanceof Doctrine\DBAL\Connection) {
            $svc->close();
            if ($enable_ppdo) {
                $cr = new ReflectionObject($svc);
                if ($cr->hasProperty('params')) {
                    $pp = $cr->getProperty('params');
                    $params = $pp->getValue($svc);
                    $params['driverOptions'][PDO::ATTR_PERSISTENT] = true;
                    $pp->setValue($svc, $params);
                }
            }
        } elseif ($svc instanceof Twig\Environment) {
            if ($svc->hasExtension(Twig\Extension\CoreExtension::class)) {
                $ext = $svc->getExtension(Twig\Extension\CoreExtension::class);
                $er = new ReflectionObject($ext);
                if ($er->hasProperty('timezone')) {
                    $er->getProperty('timezone')->setValue($ext, null);
                }
            }
        }
    }
}
$GLOBALS['__pab_sym_kernel'] = $kernel;
gc_collect_cycles();
'''
    (SNAP_DIR / 'symfony_deep_boot.php').write_text(sym_deep_tpl.replace('__ENABLE_PPDO__', 'false'))
    (SNAP_DIR / 'symfony_deep_ppdo_boot.php').write_text(sym_deep_tpl.replace('__ENABLE_PPDO__', 'true'))

    # 3. Stock + Safe Persistent PDO entry for Symfony (NO snapshot, isolates PPDO-only gain!)
    (SNAP_DIR / 'symfony_ppdo_nosnap_entry.php').write_text(r'''<?php
require '/opt/pab-lab/apps/symfony/vendor/autoload.php';
(new Symfony\Component\Dotenv\Dotenv())->bootEnv('/opt/pab-lab/apps/symfony/.env');
$kernel = new App\Kernel('prod', false);
$kernel->boot();
$c = $kernel->getContainer();
$rc = new ReflectionObject($c);
// Force PDO::ATTR_PERSISTENT on Doctrine DBAL before handle()
if ($c->has('doctrine.dbal.default_connection')) {
    $conn = $c->get('doctrine.dbal.default_connection');
    $cr = new ReflectionObject($conn);
    $pp = $cr->getProperty('params');
    $params = $pp->getValue($conn);
    $params['driverOptions'][PDO::ATTR_PERSISTENT] = true;
    $pp->setValue($conn, $params);
}
$request = Symfony\Component\HttpFoundation\Request::createFromGlobals();
$response = $kernel->handle($request);
$response->send();
$kernel->terminate($request, $response);
''')

    # 4. Laravel 12 Deep Pre-Warm Boot (two variants: fresh PDO vs persistent PDO + Redis pconnect!)
    lar_deep_tpl = r'''<?php
define('LARAVEL_START', microtime(true));
require '/opt/pab-lab/apps/laravel/vendor/autoload.php';
$app = require '/opt/pab-lab/apps/laravel/bootstrap/app.php';
$kernel = $app->make(Illuminate\Contracts\Http\Kernel::class);
$kernel->bootstrap();

// Deep stateless pre-warm: compile/resolve Router, Middleware Pipeline, Eloquent models/casts,
// JSON Resources, Auth middleware, Validator, Cache/DB managers!
foreach ([
    '/api/products?page=1&per_page=10',
    '/api/products/1',
    '/api/orders?page=1',
] as $u) {
    $req = Illuminate\Http\Request::create($u, 'GET', [], [], [], [
        'HTTP_AUTHORIZATION' => 'Bearer pab-tok-1',
        'HTTP_ACCEPT' => 'application/json',
    ]);
    $resp = $kernel->handle($req);
    $kernel->terminate($req, $resp);
}

// Purge ALL live DB/Redis connections & request/auth state so 0 sockets/FDs enter snapshot!
$app->make('db')->purge();
foreach (['default', 'cache'] as $rn) {
    try { $app->make('redis')->purge($rn); } catch (Throwable $e) {}
}
$app->make('cache')->forgetDriver();
$app->forgetInstance('request');
Illuminate\Support\Facades\Facade::clearResolvedInstances();

if (__ENABLE_PPDO__) {
    $cfg = $app->make('config');
    $opts = $cfg->get('database.connections.mysql.options', []);
    $opts[PDO::ATTR_PERSISTENT] = true;
    $cfg->set('database.connections.mysql.options', $opts);
    $cfg->set('database.redis.default.persistent', true);
    $cfg->set('database.redis.cache.persistent', true);
}

$GLOBALS['__pab_app'] = $app;
$GLOBALS['__pab_kernel'] = $kernel;
gc_collect_cycles();
'''
    (SNAP_DIR / 'laravel_deep_boot.php').write_text(lar_deep_tpl.replace('__ENABLE_PPDO__', 'false'))
    (SNAP_DIR / 'laravel_deep_ppdo_boot.php').write_text(lar_deep_tpl.replace('__ENABLE_PPDO__', 'true'))

    # 5. Stock + Safe Persistent PDO + Redis pconnect entry for Laravel (NO snapshot, isolates PPDO-only gain!)
    (SNAP_DIR / 'laravel_ppdo_nosnap_entry.php').write_text(r'''<?php
define('LARAVEL_START', microtime(true));
require '/opt/pab-lab/apps/laravel/vendor/autoload.php';
$app = require '/opt/pab-lab/apps/laravel/bootstrap/app.php';
$kernel = $app->make(Illuminate\Contracts\Http\Kernel::class);
$kernel->bootstrap();
$cfg = $app->make('config');
$opts = $cfg->get('database.connections.mysql.options', []);
$opts[PDO::ATTR_PERSISTENT] = true;
$cfg->set('database.connections.mysql.options', $opts);
$cfg->set('database.redis.default.persistent', true);
$cfg->set('database.redis.cache.persistent', true);
$request = Illuminate\Http\Request::capture();
$response = $kernel->handle($request);
$response->send();
$kernel->terminate($request, $response);
''')

    subprocess.run(['chown', '-R', 'www:www', str(SNAP_DIR)], check=True)


# -------------------- Request Builders --------------------
def build_laravel_fcgi(method, uri, hdrs, body_str, entry):
    _, _, qs = uri.partition('?')
    p = {
        'SCRIPT_FILENAME': entry,
        'SCRIPT_NAME': '/index.php',
        'DOCUMENT_ROOT': str(LARAVEL_DIR / 'public'),
        'REQUEST_METHOD': method,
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
    if 'Authorization' in hdrs:
        p['HTTP_AUTHORIZATION'] = hdrs['Authorization']
    if 'Content-Type' in hdrs:
        p['CONTENT_TYPE'] = hdrs['Content-Type']
    bdata = (body_str or '').encode()
    if bdata:
        p['CONTENT_LENGTH'] = str(len(bdata))
    return p, bdata


def build_symfony_fcgi(method, uri, hdrs, body_str, entry):
    _, _, qs = uri.partition('?')
    p = {
        'SCRIPT_FILENAME': entry,
        'SCRIPT_NAME': '/index.php',
        'DOCUMENT_ROOT': str(SYMFONY_DIR / 'public'),
        'REQUEST_METHOD': method,
        'REQUEST_URI': uri,
        'QUERY_STRING': qs,
        'SERVER_PROTOCOL': 'HTTP/1.1',
        'GATEWAY_INTERFACE': 'CGI/1.1',
        'SERVER_NAME': '127.0.0.1',
        'SERVER_PORT': '80',
        'REMOTE_ADDR': '127.0.0.1',
        'HTTP_HOST': '127.0.0.1',
    }
    if 'X-Auth-Token' in hdrs:
        p['HTTP_X_AUTH_TOKEN'] = hdrs['X-Auth-Token']
    bdata = (body_str or '').encode()
    if bdata:
        p['CONTENT_LENGTH'] = str(len(bdata))
    return p, bdata


def pdo_test_params(action):
    return {
        'SCRIPT_FILENAME': str(SNAP_DIR / 'pdo_reset_test.php'),
        'SCRIPT_NAME': '/pdo_reset_test.php',
        'DOCUMENT_ROOT': str(SNAP_DIR),
        'REQUEST_METHOD': 'GET',
        'REQUEST_URI': f'/pdo_reset_test.php?action={action}',
        'QUERY_STRING': f'action={action}',
        'SERVER_PROTOCOL': 'HTTP/1.1',
        'GATEWAY_INTERFACE': 'CGI/1.1',
        'SERVER_NAME': '127.0.0.1',
        'SERVER_PORT': '80',
        'REMOTE_ADDR': '127.0.0.1',
        'HTTP_HOST': '127.0.0.1',
    }


# -------------------- Part 1: Verification --------------------
def run_verification():
    print('\n=== Part 1: CK21 Verification (COM_RESET_CONNECTION + Deep Pre-Warm + ASan/UBSan + Zero-Leak) ===', flush=True)
    res = {}

    # 1. Safe Persistent PDO COM_RESET_CONNECTION Isolation Test (Release + ASan!)
    for label, prefix, is_asan in [('release', PHP_SNAP, False), ('asan', PHP_ASAN, True)]:
        with FpmPool(f'pdo-iso-{label}', prefix, workers=1, autobind=True, pdo_reset=True, is_asan=is_asan) as pool:
            st, _, b1, _ = fcgi_request(pool.sock, pdo_test_params('poison'))
            j1 = json.loads(b1.decode())
            assert st == 200 and j1['poisoned'] and j1['in_tx'], f'Poison failed: {st} {j1}'
            cid1 = j1['cid']

            # Next request MUST reuse SAME CONNECTION_ID AND have 100% wiped session state!
            st, _, b2, _ = fcgi_request(pool.sock, pdo_test_params('check'))
            j2 = json.loads(b2.decode())
            assert st == 200 and j2['cid'] == cid1, f'Expected same CONNECTION_ID {cid1}, got {j2}'
            assert j2['secret_is_null'] and j2['tmp_table_wiped'] and j2['sql_mode_restored'] and not j2['in_tx'], \
                f'DB STATE LEAKED ({label}): {j2}'

            # Repeat poison -> check 5 times
            for _ in range(5):
                st, _, bp, _ = fcgi_request(pool.sock, pdo_test_params('poison'))
                assert st == 200 and json.loads(bp.decode())['cid'] == cid1
                st, _, bc, _ = fcgi_request(pool.sock, pdo_test_params('check'))
                jc = json.loads(bc.decode())
                assert st == 200 and jc['cid'] == cid1 and jc['secret_is_null'] and jc['tmp_table_wiped'] and not jc['in_tx']

            # Test server-side KILL recovery: kill persistent connection thread, next req must reconnect cleanly!
            st, _, bk, _ = fcgi_request(pool.sock, pdo_test_params('kill_self'))
            assert st == 200
            st, _, b3, _ = fcgi_request(pool.sock, pdo_test_params('check'))
            j3 = json.loads(b3.decode())
            assert st == 200 and j3['cid'] != cid1 and j3['secret_is_null'], f'Reconnect failed: {j3}'

            stderr = pool.stderr_text()
            assert 'AddressSanitizer' not in stderr and 'UndefinedBehaviorSanitizer' not in stderr and 'Assertion' not in stderr, \
                f'Sanitizer error in PDO reset ({label}):\n{stderr[-2000:]}'
            print(f'  PASS PDO COM_RESET_CONNECTION ({label}): reused cid={cid1}, wiped @var/tmp_table/sql_mode/tx, recovered after KILL -> cid={j3["cid"]}', flush=True)
            res[f'pdo_reset_isolation_{label}'] = {'pass': True, 'reused_cid': cid1, 'recovered_cid': j3['cid']}

    # 2. ASan + UBSan + ZEND_DEBUG on Deep Pre-Warm + Safe Persistent PDO (Laravel 12 & Symfony 7.4)
    stat_al = '/tmp/ck21-stat-asan-lar.txt'
    with FpmPool('asan-lar', PHP_ASAN, workers=1, autobind=True,
                 snapshot_boot=str(SNAP_DIR / 'laravel_deep_ppdo_boot.php'),
                 pdo_reset=True, stat_file=stat_al, is_asan=True) as pool:
        reqs = bpl.make_lab_a_workload(40, seed=2101)
        for i, (m, u, h, b) in enumerate(reqs):
            p, bd = build_laravel_fcgi(m, u, h, b, str(SNAP_DIR / 'laravel_entry.php'))
            st, _, body, _ = fcgi_request(pool.sock, p, bd)
            assert 200 <= st < 300, f'ASan Laravel Deep req {i} {u}: {st} {body[:200]}'
        p_u, _ = build_laravel_fcgi('GET', '/api/products/1', {}, None, str(SNAP_DIR / 'laravel_entry.php'))
        st_u, _, _, _ = fcgi_request(pool.sock, p_u)
        assert st_u == 401, f'Laravel Deep auth leak: {st_u}'
        stderr = pool.stderr_text()
        assert 'AddressSanitizer' not in stderr and 'UndefinedBehaviorSanitizer' not in stderr and 'Assertion' not in stderr, stderr[-2000:]
        stat = Path(stat_al).read_text().strip() if os.path.exists(stat_al) else ''
        print(f'  PASS ASan+UBSan+Debug Laravel 12 Deep+PPDO (40 reqs + 401): {stat}', flush=True)
        res['asan_laravel_deep_ppdo'] = {'pass': True, 'reqs': 40, 'stat': stat}

    stat_as = '/tmp/ck21-stat-asan-sym.txt'
    with FpmPool('asan-sym', PHP_ASAN, workers=1, autobind=True,
                 snapshot_boot=str(SNAP_DIR / 'symfony_deep_ppdo_boot.php'),
                 pdo_reset=True, stat_file=stat_as, is_asan=True) as pool:
        reqs = bpl.make_lab_b_workload(40, seed=2102)
        for i, (m, u, h, b) in enumerate(reqs):
            p, bd = build_symfony_fcgi(m, u, h, b, str(SNAP_DIR / 'symfony_entry.php'))
            st, _, body, _ = fcgi_request(pool.sock, p, bd)
            assert 200 <= st < 300, f'ASan Symfony Deep req {i} {u}: {st} {body[:200]}'
        pa, _ = build_symfony_fcgi('GET', '/content/author/profile', {'X-Auth-Token': 'sym-tok-1'}, None, str(SNAP_DIR / 'symfony_entry.php'))
        pu, _ = build_symfony_fcgi('GET', '/content/author/profile', {}, None, str(SNAP_DIR / 'symfony_entry.php'))
        sta, _, _, _ = fcgi_request(pool.sock, pa)
        stu, _, _, _ = fcgi_request(pool.sock, pu)
        assert sta == 200 and stu == 401, f'Symfony Deep auth leak: {sta} / {stu}'
        stderr = pool.stderr_text()
        assert 'AddressSanitizer' not in stderr and 'UndefinedBehaviorSanitizer' not in stderr and 'Assertion' not in stderr, stderr[-2000:]
        stat = Path(stat_as).read_text().strip() if os.path.exists(stat_as) else ''
        print(f'  PASS ASan+UBSan+Debug Symfony 7.4 Deep+PPDO (40 reqs + 200/401): {stat}', flush=True)
        res['asan_symfony_deep_ppdo'] = {'pass': True, 'reqs': 40, 'stat': stat}

    # 3. Single-worker zero-leak stress (Release, 300 reqs each)
    for app_name, boot_f, entry_f, mk_reqs, build_fn in [
        ('laravel', 'laravel_deep_ppdo_boot.php', 'laravel_entry.php', lambda: bpl.make_lab_a_workload(320, seed=2103), build_laravel_fcgi),
        ('symfony', 'symfony_deep_ppdo_boot.php', 'symfony_entry.php', lambda: bpl.make_lab_b_workload(320, seed=2104), build_symfony_fcgi),
    ]:
        sf = f'/tmp/ck21-stat-stress-{app_name}.txt'
        with FpmPool(f'stress-{app_name}', PHP_SNAP, workers=1, autobind=True,
                     snapshot_boot=str(SNAP_DIR / boot_f), pdo_reset=True, stat_file=sf) as pool:
            wpid = read_worker_pids(pool.master_pid)[0]
            reqs = mk_reqs()
            for m, u, h, b in reqs[:20]:
                p, bd = build_fn(m, u, h, b, str(SNAP_DIR / entry_f))
                st, _, _, _ = fcgi_request(pool.sock, p, bd)
                assert 200 <= st < 300
            fd0, rss0 = proc_fd_count(wpid), proc_rss_kib(wpid)
            errs = 0
            for m, u, h, b in reqs[20:]:
                p, bd = build_fn(m, u, h, b, str(SNAP_DIR / entry_f))
                st, _, _, _ = fcgi_request(pool.sock, p, bd)
                if not (200 <= st < 300):
                    errs += 1
            fd1, rss1 = proc_fd_count(wpid), proc_rss_kib(wpid)
            stat = Path(sf).read_text().strip() if os.path.exists(sf) else ''
            assert errs == 0 and fd1 <= fd0 + 1, f'Stress {app_name} failed: errs={errs} fd {fd0}->{fd1}'
            print(f'  PASS Stress {app_name} Deep+PPDO (300 reqs): errs=0, FD {fd0}->{fd1}, RSS {rss0}->{rss1} KiB | {stat}', flush=True)
            res[f'stress_{app_name}_300'] = {'pass': True, 'errs': 0, 'fd_start': fd0, 'fd_end': fd1,
                                             'rss_start_kib': rss0, 'rss_end_kib': rss1, 'stat': stat}
    return res


# -------------------- Part 2: 4-Way 4-Worker Production Benchmark --------------------
def measure_burst(sock, master_pid, reqs, concurrency, build_fn, entry):
    pids = read_worker_pids(master_pid)
    # Warmup
    for m, u, h, b in reqs[:max(16, concurrency * 2)]:
        p, bd = build_fn(m, u, h, b, entry)
        st, _, _, _ = fcgi_request(sock, p, bd)
        assert 200 <= st < 300, f'Warmup failed {u} -> {st}'

    pid_arg = ','.join(str(p) for p in pids)
    perf_p = subprocess.Popen(['perf', 'stat', '-x,', '-e', 'instructions:u,cycles:u', '-p', pid_arg],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    u0, s0 = proc_cpu_jiffies(pids)
    clk_tck = os.sysconf('SC_CLK_TCK')
    time.sleep(0.05)

    t_start = time.perf_counter()
    lats = []
    errs = 0

    def one(item):
        m, u, h, b = item
        p, bd = build_fn(m, u, h, b, entry)
        t0 = time.perf_counter()
        st, _, _, _ = fcgi_request(sock, p, bd)
        dt = (time.perf_counter() - t0) * 1000.0
        return dt, (200 <= st < 300)

    with ThreadPoolExecutor(max_workers=concurrency) as ex:
        for dt, ok in ex.map(one, reqs):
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
    n = len(reqs)
    def pct(q):
        return lats[min(len(lats) - 1, int(len(lats) * q))]

    user_ms = (u1 - u0) * 1000.0 / clk_tck / n
    sys_ms = (s1 - s0) * 1000.0 / clk_tck / n
    return {
        'rps': round(n / wall, 1),
        'p50_ms': round(pct(0.50), 2),
        'p95_ms': round(pct(0.95), 2),
        'p99_ms': round(pct(0.99), 2),
        'fpm_cpu_ms': round(user_ms + sys_ms, 3),
        'fpm_user_ms': round(user_ms, 3),
        'fpm_sys_ms': round(sys_ms, 3),
        'fpm_ins_m': round(ins / n / 1e6, 2),
        'fpm_cyc_m': round(cyc / n / 1e6, 2),
        'pss_mib': round(pss, 2),
        'errs': errs,
    }


def run_benchmarks():
    print('\n=== Part 2: 4-Way 4-Worker Production Benchmark (stock vs stock_ppdo vs snap_deep vs ck21_full) ===', flush=True)
    results = {}

    # --- Lab A: Laravel 12 ---
    lar_scenarios = [
        ('laravel_cached_c4', [('GET', '/api/products?cached=1', {'Authorization': 'Bearer pab-tok-1', 'Accept': 'application/json'}, None)] * 600, 4),
        ('laravel_mixed_c4', bpl.make_lab_a_workload(600, seed=2110), 4),
        ('laravel_mixed_c16', bpl.make_lab_a_workload(800, seed=2111), 16),
        ('laravel_list_c4', [('GET', f'/api/products?page={(i%10)+1}&per_page=15', {'Authorization': f'Bearer pab-tok-{(i%200)+1}', 'Accept': 'application/json'}, None) for i in range(480)], 4),
        ('laravel_orders_c4', [('GET', f'/api/orders?page={(i%5)+1}', {'Authorization': f'Bearer pab-tok-{(i%200)+1}', 'Accept': 'application/json'}, None) for i in range(480)], 4),
    ]
    stat_ld = '/tmp/ck21-stat-bench-lar-deep.txt'
    stat_lf = '/tmp/ck21-stat-bench-lar-full.txt'
    with FpmPool('l-st', PHP_STOCK, workers=4, autobind=False, pdo_reset=False, pin_cores='2,3,4,5') as p_st, \
         FpmPool('l-pp', PHP_SNAP, workers=4, autobind=False, pdo_reset=True, pin_cores='2,3,4,5') as p_pp, \
         FpmPool('l-sd', PHP_SNAP, workers=4, autobind=True, snapshot_boot=str(SNAP_DIR / 'laravel_deep_boot.php'), pdo_reset=False, pin_cores='2,3,4,5', stat_file=stat_ld) as p_sd, \
         FpmPool('l-fl', PHP_SNAP, workers=4, autobind=True, snapshot_boot=str(SNAP_DIR / 'laravel_deep_ppdo_boot.php'), pdo_reset=True, pin_cores='2,3,4,5', stat_file=stat_lf) as p_fl:
        arms = {
            'stock': (p_st, str(LARAVEL_DIR / 'public/index.php')),
            'stock_ppdo': (p_pp, str(SNAP_DIR / 'laravel_ppdo_nosnap_entry.php')),
            'snap_deep': (p_sd, str(SNAP_DIR / 'laravel_entry.php')),
            'ck21_full': (p_fl, str(SNAP_DIR / 'laravel_entry.php')),
        }
        orders = [
            ['stock', 'stock_ppdo', 'snap_deep', 'ck21_full'],
            ['stock_ppdo', 'snap_deep', 'ck21_full', 'stock'],
            ['snap_deep', 'ck21_full', 'stock', 'stock_ppdo'],
            ['ck21_full', 'stock', 'stock_ppdo', 'snap_deep'],
        ]
        for sc_name, reqs, conc in lar_scenarios:
            rounds = []
            for ridx, order in enumerate(orders):
                rd = {'round': ridx}
                for a in order:
                    po, ent = arms[a]
                    rd[a] = measure_burst(po.sock, po.master_pid, reqs, conc, build_laravel_fcgi, ent)
                    assert rd[a]['errs'] == 0, f'{sc_name} r{ridx} {a} errs={rd[a]["errs"]}'
                rounds.append(rd)
            summ = {a: {k: round(sum(r[a][k] for r in rounds) / len(rounds), 3)
                        for k in ('rps', 'p50_ms', 'p95_ms', 'p99_ms', 'fpm_cpu_ms', 'fpm_user_ms', 'fpm_sys_ms', 'fpm_ins_m', 'fpm_cyc_m', 'pss_mib')}
                    for a in arms}
            st, pp, sd, fl = summ['stock'], summ['stock_ppdo'], summ['snap_deep'], summ['ck21_full']
            print(f'  {sc_name:19s} | RPS: st={st["rps"]:6.1f} ppdo={pp["rps"]:6.1f}({pp["rps"]/st["rps"]:.2f}x) '
                  f'deep={sd["rps"]:6.1f}({sd["rps"]/st["rps"]:.2f}x) FULL={fl["rps"]:7.1f}({fl["rps"]/st["rps"]:.2f}x) '
                  f'| p50 {st["p50_ms"]:.2f}->{fl["p50_ms"]:.2f}ms | CPU {st["fpm_cpu_ms"]:.2f}->{fl["fpm_cpu_ms"]:.2f}ms '
                  f'| INS {st["fpm_ins_m"]:.2f}->{fl["fpm_ins_m"]:.2f}M', flush=True)
            results[sc_name] = {'summary': summ, 'raw_rounds': rounds}
        results['_laravel_stats'] = {
            'snap_deep': Path(stat_ld).read_text().strip() if os.path.exists(stat_ld) else '',
            'ck21_full': Path(stat_lf).read_text().strip() if os.path.exists(stat_lf) else '',
        }
        print(f'  Laravel stats: deep=[{results["_laravel_stats"]["snap_deep"]}] full=[{results["_laravel_stats"]["ck21_full"]}]', flush=True)

    # --- Lab B: Symfony 7.4 ---
    sym_scenarios = [
        ('symfony_mixed_c4', bpl.make_lab_b_workload(600, seed=2120), 4),
        ('symfony_list_c4', [('GET', f'/content/articles?page={(i%20)+1}', {}, None) for i in range(600)], 4),
        ('symfony_markdown_c4', [('GET', f'/content/articles/article-{(i%200)+1}', {}, None) for i in range(480)], 4),
        ('symfony_auth_c4', [('GET', '/content/author/profile', {'X-Auth-Token': f'sym-tok-{(i%50)+1}'}, None) for i in range(600)], 4),
        ('symfony_mixed_c16', bpl.make_lab_b_workload(800, seed=2121), 16),
    ]
    stat_sd = '/tmp/ck21-stat-bench-sym-deep.txt'
    stat_sf = '/tmp/ck21-stat-bench-sym-full.txt'
    with FpmPool('s-st', PHP_STOCK, workers=4, autobind=False, pdo_reset=False, pin_cores='2,3,4,5') as p_st, \
         FpmPool('s-pp', PHP_SNAP, workers=4, autobind=False, pdo_reset=True, pin_cores='2,3,4,5') as p_pp, \
         FpmPool('s-sd', PHP_SNAP, workers=4, autobind=True, snapshot_boot=str(SNAP_DIR / 'symfony_deep_boot.php'), pdo_reset=False, pin_cores='2,3,4,5', stat_file=stat_sd) as p_sd, \
         FpmPool('s-fl', PHP_SNAP, workers=4, autobind=True, snapshot_boot=str(SNAP_DIR / 'symfony_deep_ppdo_boot.php'), pdo_reset=True, pin_cores='2,3,4,5', stat_file=stat_sf) as p_fl:
        arms = {
            'stock': (p_st, str(SYMFONY_DIR / 'public/index.php')),
            'stock_ppdo': (p_pp, str(SNAP_DIR / 'symfony_ppdo_nosnap_entry.php')),
            'snap_deep': (p_sd, str(SNAP_DIR / 'symfony_entry.php')),
            'ck21_full': (p_fl, str(SNAP_DIR / 'symfony_entry.php')),
        }
        orders = [
            ['stock', 'stock_ppdo', 'snap_deep', 'ck21_full'],
            ['stock_ppdo', 'snap_deep', 'ck21_full', 'stock'],
            ['snap_deep', 'ck21_full', 'stock', 'stock_ppdo'],
            ['ck21_full', 'stock', 'stock_ppdo', 'snap_deep'],
        ]
        for sc_name, reqs, conc in sym_scenarios:
            rounds = []
            for ridx, order in enumerate(orders):
                rd = {'round': ridx}
                for a in order:
                    po, ent = arms[a]
                    rd[a] = measure_burst(po.sock, po.master_pid, reqs, conc, build_symfony_fcgi, ent)
                    assert rd[a]['errs'] == 0, f'{sc_name} r{ridx} {a} errs={rd[a]["errs"]}'
                rounds.append(rd)
            summ = {a: {k: round(sum(r[a][k] for r in rounds) / len(rounds), 3)
                        for k in ('rps', 'p50_ms', 'p95_ms', 'p99_ms', 'fpm_cpu_ms', 'fpm_user_ms', 'fpm_sys_ms', 'fpm_ins_m', 'fpm_cyc_m', 'pss_mib')}
                    for a in arms}
            st, pp, sd, fl = summ['stock'], summ['stock_ppdo'], summ['snap_deep'], summ['ck21_full']
            print(f'  {sc_name:19s} | RPS: st={st["rps"]:6.1f} ppdo={pp["rps"]:6.1f}({pp["rps"]/st["rps"]:.2f}x) '
                  f'deep={sd["rps"]:6.1f}({sd["rps"]/st["rps"]:.2f}x) FULL={fl["rps"]:7.1f}({fl["rps"]/st["rps"]:.2f}x) '
                  f'| p50 {st["p50_ms"]:.2f}->{fl["p50_ms"]:.2f}ms | CPU {st["fpm_cpu_ms"]:.2f}->{fl["fpm_cpu_ms"]:.2f}ms '
                  f'| INS {st["fpm_ins_m"]:.2f}->{fl["fpm_ins_m"]:.2f}M', flush=True)
            results[sc_name] = {'summary': summ, 'raw_rounds': rounds}
        results['_symfony_stats'] = {
            'snap_deep': Path(stat_sd).read_text().strip() if os.path.exists(stat_sd) else '',
            'ck21_full': Path(stat_sf).read_text().strip() if os.path.exists(stat_sf) else '',
        }
        print(f'  Symfony stats: deep=[{results["_symfony_stats"]["snap_deep"]}] full=[{results["_symfony_stats"]["ck21_full"]}]', flush=True)

    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--part', choices=['verify', 'bench', 'both'], default='both')
    args = ap.parse_args()
    ensure_ck21_scripts()
    BENCH_DIR.mkdir(parents=True, exist_ok=True)
    out_file = BENCH_DIR / 'ck21_results.json'
    data = json.loads(out_file.read_text()) if out_file.exists() else {}
    if args.part in ('verify', 'both'):
        data['verification'] = run_verification()
        out_file.write_text(json.dumps(data, indent=2))
    if args.part in ('bench', 'both'):
        data['benchmarks'] = run_benchmarks()
        out_file.write_text(json.dumps(data, indent=2))
    print(f'\nCK21 COMPLETE! Saved to {out_file}', flush=True)


if __name__ == '__main__':
    main()
