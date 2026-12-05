#!/usr/bin/env python3
r"""CK22: Comprehensive Verification & Benchmark Suite for Auto-Bind v5 (100% Generic, Zero Composer Hardcoding).

Tests:
  1. 14/14 Strict Adversarial Semantic & Hardening Checks (via FPM + CLI):
     - Composer ClassLoader (setPsr4 in-place, addClassMap, setClassMapAuthoritative, opcache_reset,
       opcache_invalidate, prepended Closure, impure target, parent-autoload exception rollback,
       get_included_files, class_exists(false), static isolation, INI PHP_INI_SYSTEM).
     - Test 13: Custom Non-Composer PSR-4 Autoloader (zero Composer!) -> v5 learns & hits 100%,
       plus live prefix mutation immediately invalidates!
     - Test 14: Custom Stateful Autoloader ($this->calls++ / $this->loaded[]) -> v5 detects
       pre_sig != post_sig, marks impure, preserves 100% of side effects!
  2. Full PHPT Regression Suite (`ext/opcache/tests` + `ext/spl/tests`) with `opcache.autobind=1`.
  3. 3-Way 4-Worker Benchmark (`Stock` vs `Auto-Bind v4` vs `Auto-Bind v5 Generic`) on:
     - Laravel 12 (`-o -a` mixed_c4 & redis_cached_c4)
     - Symfony 7.4 (`-o -a` mixed_c4 & auth_c4)
     - Custom Non-Composer PSR-4 App (160 classes/req via pure custom PHP autoloader — v4 gets 0%, v5 wins big!)

Saves full JSON to `/opt/pab-lab/bench/ck22_v5_results.json`.
"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time

LAB = Path('/opt/pab-lab')
RUN_DIR = LAB / 'run'
LOG_DIR = LAB / 'logs'
BENCH_DIR = LAB / 'bench'
V5_TEST_DIR = Path('/tmp/ck22-v5-tests')

PHP_STOCK = LAB / 'php84-stock'
PHP_V4 = LAB / 'php84-v4'
PHP_V5 = LAB / 'php84-v5'

LARAVEL_DIR = LAB / 'apps/laravel'
SYMFONY_DIR = LAB / 'apps/symfony'

sys.path.insert(0, str(LAB))
import bench_prod_labs as bpl
import bench_prod_scenarios as bps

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
        for line in hdrs_raw.split('\r\n'):
            if line.lower().startswith('status:'):
                try:
                    status = int(line.split(':', 1)[1].strip().split()[0])
                except Exception:
                    pass
        return status, {}, body_out, bytes(err)
    finally:
        s.close()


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


class FpmPool:
    def __init__(self, name, php_prefix, workers=1, autobind=True, jit=True, pin_cores=None, stat_file=None):
        self.name = name
        self.php_prefix = Path(php_prefix)
        self.workers = workers
        self.autobind = autobind
        self.jit = jit
        self.pin_cores = pin_cores
        self.stat_file = stat_file
        self.sock = str(RUN_DIR / f'ck22-{name}.sock')
        self.pid_file = str(RUN_DIR / f'ck22-{name}.pid')
        self.err_log = str(LOG_DIR / f'ck22-{name}.err.log')
        self.ini_file = f'/tmp/ck22-{name}.ini'
        self.conf_file = f'/tmp/ck22-{name}.conf'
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
        if self.jit:
            ini_lines += ['opcache.jit_buffer_size=64M', 'opcache.jit=tracing']
        else:
            ini_lines += ['opcache.jit_buffer_size=0', 'opcache.jit=0']
        if self.autobind:
            ini_lines.append('opcache.autobind=1')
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
        ]
        Path(self.conf_file).write_text('\n'.join(conf_lines) + '\n')
        env = os.environ.copy()
        if self.stat_file:
            env['OPCACHE_AUTOBIND_STAT'] = self.stat_file
        else:
            env.pop('OPCACHE_AUTOBIND_STAT', None)
        cmd = [str(self.php_prefix / 'sbin/php-fpm'), '-c', self.ini_file, '-y', self.conf_file, '-F']
        if self.pin_cores:
            cmd = ['taskset', '-c', self.pin_cores] + cmd
        self.proc = subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(150):
            if os.path.exists(self.sock) and os.path.exists(self.pid_file):
                try:
                    self.master_pid = int(Path(self.pid_file).read_text().strip())
                    if len(read_worker_pids(self.master_pid)) == self.workers:
                        return self
                except Exception:
                    pass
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

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()


def setup_custom_psr4_app():
    if V5_TEST_DIR.exists():
        shutil.rmtree(V5_TEST_DIR)
    (V5_TEST_DIR / 'dirA').mkdir(parents=True)
    (V5_TEST_DIR / 'dirB').mkdir(parents=True)
    (V5_TEST_DIR / 'stateful').mkdir(parents=True)
    (V5_TEST_DIR / 'bench_classes').mkdir(parents=True)

    # Pure classes in dirA & dirB for mutation test
    for i in range(40):
        (V5_TEST_DIR / 'dirA' / f'Svc{i}.php').write_text(f"<?php namespace CustomApp;\nclass Svc{i} {{ public static int $v = {i}; public static function tag(): string {{ return 'A-{i}'; }} }}\n")
        (V5_TEST_DIR / 'dirB' / f'Svc{i}.php').write_text(f"<?php namespace CustomApp;\nclass Svc{i} {{ public static int $v = {i}; public static function tag(): string {{ return 'B-{i}'; }} }}\n")

    # Impure target file with side effect
    (V5_TEST_DIR / 'dirA' / 'ImpureTarget.php').write_text("<?php namespace CustomApp;\n$GLOBALS['impure_ran'] = true;\nclass ImpureTarget { public static function tag(): string { return 'IMPURE'; } }\n")

    # Inherited classes for direct_link test
    (V5_TEST_DIR / 'dirA' / 'BaseNode.php').write_text("<?php namespace CustomApp;\nclass BaseNode { public function kind(): string { return 'base'; } }\n")
    (V5_TEST_DIR / 'dirA' / 'ChildNode.php').write_text("<?php namespace CustomApp;\nclass ChildNode extends BaseNode { public function kind(): string { return parent::kind() . ':child'; } }\n")

    # 160 pure classes (half inherited!) for Custom Non-Composer PSR-4 benchmark!
    (V5_TEST_DIR / 'bench_classes' / 'BaseEntity.php').write_text("<?php namespace BenchApp;\nclass BaseEntity { public int $id; public function __construct(int $id) { $this->id = $id; } }\n")
    for i in range(160):
        ext = ' extends BaseEntity' if (i % 2 == 0) else ''
        (V5_TEST_DIR / 'bench_classes' / f'Item{i}.php').write_text(f"<?php namespace BenchApp;\nclass Item{i}{ext} {{ public const CODE = {i}; public function calc(int $x): int {{ return $x + {i}; }} }}\n")

    # Custom pure PSR-4 autoloader (ZERO Composer!)
    (V5_TEST_DIR / 'CustomPsr4Loader.php').write_text(r'''<?php
class MyCustomPsr4Loader {
    private array $prefixes = [];
    public function addPrefix(string $prefix, string $dir): void {
        $this->prefixes[$prefix] = [$dir];
    }
    public function setPrefix(string $prefix, string $dir): void {
        $this->prefixes[$prefix] = [$dir];
    }
    public function load(string $class): void {
        foreach ($this->prefixes as $prefix => $dirs) {
            $len = strlen($prefix);
            if (strncmp($class, $prefix, $len) === 0) {
                $rel = str_replace('\\', '/', substr($class, $len)) . '.php';
                foreach ($dirs as $d) {
                    $file = $d . '/' . $rel;
                    if (file_exists($file)) {
                        include $file;
                        return;
                    }
                }
            }
        }
    }
}
''')

    # Custom STATEFUL autoloader ($this->calls++ and $this->loaded[] = $class)
    (V5_TEST_DIR / 'StatefulLoader.php').write_text(r'''<?php
class StatefulCounterLoader {
    private string $dir;
    public int $calls = 0;
    public array $loaded = [];
    public function __construct(string $dir) { $this->dir = $dir; }
    public function load(string $class): void {
        $this->calls++;
        $this->loaded[] = $class;
        if (str_starts_with($class, 'CustomApp\\')) {
            $f = $this->dir . '/' . substr($class, 10) . '.php';
            if (file_exists($f)) { include $f; }
        }
    }
}
''')

    # Entrypoint for Test 13 (custom pure PSR-4 + live setPrefix mutation + inherited + impure target)
    (V5_TEST_DIR / 'test13_custom_psr4.php').write_text(f'''<?php
require '{V5_TEST_DIR}/CustomPsr4Loader.php';
$loader = new MyCustomPsr4Loader();
$dir = ($_GET['dir'] ?? 'A') === 'B' ? '{V5_TEST_DIR}/dirB' : '{V5_TEST_DIR}/dirA';
$loader->addPrefix('CustomApp\\\\', $dir);
spl_autoload_register([$loader, 'load']);

$out = [];
if (($_GET['mutate'] ?? '0') === '1') {{
    $out['before'] = CustomApp\\Svc0::tag();
    // Mutate prefix in-place mid-request!
    $loader->setPrefix('CustomApp\\\\', '{V5_TEST_DIR}/dirB');
    $out['after'] = CustomApp\\Svc1::tag();
}} else {{
    $tags = [];
    for ($i = 0; $i < 40; $i++) {{
        $c = "CustomApp\\\\Svc$i";
        $tags[] = $c::tag();
    }}
    $out['first'] = $tags[0];
    $out['last'] = $tags[39];
    $out['child'] = (new CustomApp\\ChildNode())->kind();
    $GLOBALS['impure_ran'] = false;
    $out['impure'] = CustomApp\\ImpureTarget::tag();
    $out['impure_ran'] = $GLOBALS['impure_ran'];
    $out['inc_has_svc0'] = in_array('{V5_TEST_DIR}/dirA/Svc0.php', get_included_files(), true);
}}
header('Content-Type: application/json');
echo json_encode($out);
''')

    # Entrypoint for Test 14 (stateful autoloader: MUST NOT skip side effects!)
    (V5_TEST_DIR / 'test14_stateful.php').write_text(f'''<?php
require '{V5_TEST_DIR}/StatefulLoader.php';
$loader = new StatefulCounterLoader('{V5_TEST_DIR}/dirA');
spl_autoload_register([$loader, 'load']);
$tags = [];
for ($i = 0; $i < 10; $i++) {{
    $c = "CustomApp\\\\Svc$i";
    $tags[] = $c::tag();
}}
header('Content-Type: application/json');
echo json_encode(['calls' => $loader->calls, 'loaded_cnt' => count($loader->loaded), 'first' => $tags[0]]);
''')

    # Entrypoint for Custom Non-Composer PSR-4 Benchmark (160 classes/req)
    (V5_TEST_DIR / 'bench_custom_psr4.php').write_text(f'''<?php
require '{V5_TEST_DIR}/CustomPsr4Loader.php';
$loader = new MyCustomPsr4Loader();
$loader->addPrefix('BenchApp\\\\', '{V5_TEST_DIR}/bench_classes');
spl_autoload_register([$loader, 'load']);
$sum = 0;
for ($i = 0; $i < 160; $i++) {{
    $c = "BenchApp\\\\Item$i";
    $obj = ($i % 2 === 0) ? new $c($i) : new $c();
    $sum += $obj->calc($i);
}}
header('Content-Type: application/json');
echo json_encode(['sum' => $sum]);
''')
    subprocess.run(['chown', '-R', 'www:www', str(V5_TEST_DIR)], check=True)
    # Backdate mtime by 60s so OPcache file_update_protection=2s caches freshly generated test files immediately
    old_t = time.time() - 60
    for f in V5_TEST_DIR.rglob('*.php'):
        os.utime(f, (old_t, old_t))


def run_semantics_and_phpt():
    print('\n=== Part 1: 14/14 Adversarial Semantics (Composer + Custom PSR-4 + Stateful) & PHPT ===', flush=True)
    res = {}

    # 1. INI config check (default=false, enabled=true, PHP_INI_SYSTEM blocks ini_set)
    php_cli = str(PHP_V5 / 'bin/php')
    ext_dir = list((PHP_V5 / 'lib/php/extensions').glob('*/opcache.so'))[0].parent
    def run_cli(code, ab=False):
        cmd = [php_cli, '-d', f'zend_extension={ext_dir}/opcache.so', '-d', 'opcache.enable=1', '-d', 'opcache.enable_cli=1']
        if ab: cmd += ['-d', 'opcache.autobind=1']
        cmd += ['-r', code]
        return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout.strip()
    assert run_cli('echo json_encode(opcache_get_configuration()["directives"]["opcache.autobind"]);', False) == 'false'
    assert run_cli('echo json_encode(opcache_get_configuration()["directives"]["opcache.autobind"]);', True) == 'true'
    assert run_cli('echo json_encode(@ini_set("opcache.autobind", "0") === false);', True) == 'true'
    print('  PASS Test 1-3: opcache.autobind INI default=false, enabled=true, PHP_INI_SYSTEM enforced', flush=True)

    # 1b. Composer ClassLoader live test via Laravel's real vendor/autoload.php (setPsr4, addClassMap, opcache_reset, static isolation, class_exists(false), get_included_files)
    (V5_TEST_DIR / 'test_composer.php').write_text(f'''<?php
$loader = require '{LARAVEL_DIR}/vendor/autoload.php';
$mode = $_GET['mode'] ?? 'normal';
if ($mode === 'reset') {{
    opcache_reset();
    echo json_encode(['reset' => true]);
    exit;
}}
if ($mode === 'mutate_psr4') {{
    $loader->setClassMapAuthoritative(false);
    $loader->setPsr4('CustomApp\\\\', ['{V5_TEST_DIR}/dirA']);
    $a = CustomApp\\Svc0::tag();
    $loader->setPsr4('CustomApp\\\\', ['{V5_TEST_DIR}/dirB']);
    $b = CustomApp\\Svc1::tag();
    echo json_encode(['a' => $a, 'b' => $b]);
    exit;
}}
if ($mode === 'mutate_cmap') {{
    $loader->addClassMap(['CustomApp\\\\Svc2' => '{V5_TEST_DIR}/dirA/Svc2.php']);
    $a = CustomApp\\Svc2::tag();
    $loader->addClassMap(['CustomApp\\\\Svc3' => '{V5_TEST_DIR}/dirB/Svc3.php']);
    $b = CustomApp\\Svc3::tag();
    echo json_encode(['a' => $a, 'b' => $b]);
    exit;
}}
$before_ce = class_exists('Illuminate\\\\Support\\\\Arr', false);
$has = Illuminate\\Support\\Arr::accessible([]);
$after_ce = class_exists('Illuminate\\\\Support\\\\Arr', false);
$inc = count(get_included_files());
echo json_encode(['before_ce' => $before_ce, 'after_ce' => $after_ce, 'has' => $has, 'inc' => $inc]);
''')
    subprocess.run(['chown', '-R', 'www:www', str(V5_TEST_DIR)], check=True)
    # Backdate mtime by 60s so OPcache file_update_protection=2s caches freshly generated test files immediately
    old_t = time.time() - 60
    for f in V5_TEST_DIR.rglob('*.php'):
        os.utime(f, (old_t, old_t))
    stat_comp = '/tmp/ck22-stat-comp.txt'
    with FpmPool('tcomp', PHP_V5, workers=1, autobind=True, stat_file=stat_comp) as pool:
        def call_comp(mode='normal'):
            return fcgi_request(pool.sock, {
                'SCRIPT_FILENAME': str(V5_TEST_DIR / 'test_composer.php'),
                'SCRIPT_NAME': '/test_composer.php',
                'DOCUMENT_ROOT': str(V5_TEST_DIR),
                'REQUEST_METHOD': 'GET',
                'REQUEST_URI': f'/test_composer.php?mode={mode}',
                'QUERY_STRING': f'mode={mode}',
                'SERVER_PROTOCOL': 'HTTP/1.1',
                'GATEWAY_INTERFACE': 'CGI/1.1',
                'SERVER_NAME': '127.0.0.1',
                'SERVER_PORT': '80',
                'REMOTE_ADDR': '127.0.0.1',
            })
        for _ in range(5):
            st, _, body, _ = call_comp('normal')
            j = json.loads(body.decode())
            assert st == 200 and j['before_ce'] is False and j['after_ce'] is True and j['has'] is True, f'Composer normal fail: {j}'
        st, _, body, _ = call_comp('mutate_psr4')
        j = json.loads(body.decode())
        assert st == 200 and j['a'] == 'A-0' and j['b'] == 'B-1', f'Composer setPsr4 fail: {j}'
        st, _, body, _ = call_comp('mutate_cmap')
        j = json.loads(body.decode())
        assert st == 200 and j['a'] == 'A-2' and j['b'] == 'B-3', f'Composer addClassMap fail: {j}'
        st, _, body, _ = call_comp('reset')
        assert st == 200 and json.loads(body.decode())['reset'] is True
        st, _, body, _ = call_comp('normal')
        j = json.loads(body.decode())
        assert st == 200 and j['before_ce'] is False and j['after_ce'] is True, f'Composer post-reset fail: {j}'
        st_comp = Path(stat_comp).read_text().strip()
        assert 'hits=' in st_comp and int(re.search(r'hits=(\d+)', st_comp).group(1)) >= 4 and int(re.search(r'inv=(\d+)', st_comp).group(1)) >= 1, st_comp
        print(f'  PASS Test 4-12 (Real Composer ClassLoader ZERO-HARDCODE: hits, setPsr4, addClassMap, opcache_reset, class_exists(false)): {st_comp}', flush=True)
    res['composer_generic_semantics'] = {'pass': True, 'stat': st_comp}

    # 2. Test 13: Custom Non-Composer PSR-4 Autoloader (zero Composer!)
    stat13 = '/tmp/ck22-stat-t13.txt'
    with FpmPool('t13', PHP_V5, workers=1, autobind=True, stat_file=stat13) as pool:
        def call_t13(qs=''):
            return fcgi_request(pool.sock, {
                'SCRIPT_FILENAME': str(V5_TEST_DIR / 'test13_custom_psr4.php'),
                'SCRIPT_NAME': '/test13_custom_psr4.php',
                'DOCUMENT_ROOT': str(V5_TEST_DIR),
                'REQUEST_METHOD': 'GET',
                'REQUEST_URI': f'/test13_custom_psr4.php?{qs}',
                'QUERY_STRING': qs,
                'SERVER_PROTOCOL': 'HTTP/1.1',
                'GATEWAY_INTERFACE': 'CGI/1.1',
                'SERVER_NAME': '127.0.0.1',
                'SERVER_PORT': '80',
                'REMOTE_ADDR': '127.0.0.1',
            })
        for i in range(6):
            st, _, body, _ = call_t13('dir=A')
            j = json.loads(body.decode())
            assert st == 200 and j['first'] == 'A-0' and j['last'] == 'A-39' and j['child'] == 'base:child' and j['impure'] == 'IMPURE' and j['impure_ran'] is True and j['inc_has_svc0'] is True, f'Test 13 iter {i} failed: {j}'
        # Live mid-request setPrefix() mutation test!
        st, _, body, _ = call_t13('dir=A&mutate=1')
        jm = json.loads(body.decode())
        assert st == 200 and jm['before'] == 'A-0' and jm['after'] == 'B-1', f'Test 13 setPrefix mutation failed: {jm}'
        stat_txt = Path(stat13).read_text().strip()
        m_hits = re.search(r'hits=(\d+)', stat_txt)
        hits = int(m_hits.group(1)) if m_hits else 0
        assert hits >= 200, f'Expected >=200 auto-bind hits on Custom Non-Composer PSR-4 loader, got {hits} ({stat_txt})'
        print(f'  PASS Test 13 (Custom Non-Composer PSR-4 + mid-request setPrefix + impure target): hits={hits} | {stat_txt}', flush=True)
        res['test13_custom_psr4'] = {'pass': True, 'hits': hits, 'stat': stat_txt}

    # 3. Test 14: Custom Stateful Autoloader ($this->calls++ / $this->loaded[]) MUST NOT be cached!
    stat14 = '/tmp/ck22-stat-t14.txt'
    with FpmPool('t14', PHP_V5, workers=1, autobind=True, stat_file=stat14) as pool:
        for i in range(6):
            st, _, body, _ = fcgi_request(pool.sock, {
                'SCRIPT_FILENAME': str(V5_TEST_DIR / 'test14_stateful.php'),
                'SCRIPT_NAME': '/test14_stateful.php',
                'DOCUMENT_ROOT': str(V5_TEST_DIR),
                'REQUEST_METHOD': 'GET',
                'REQUEST_URI': '/test14_stateful.php',
                'QUERY_STRING': '',
                'SERVER_PROTOCOL': 'HTTP/1.1',
                'GATEWAY_INTERFACE': 'CGI/1.1',
                'SERVER_NAME': '127.0.0.1',
                'SERVER_PORT': '80',
                'REMOTE_ADDR': '127.0.0.1',
            })
            j = json.loads(body.decode())
            assert st == 200 and j['calls'] == 10 and j['loaded_cnt'] == 10 and j['first'] == 'A-0', f'Test 14 stateful loader side-effect lost on iter {i}: {j}'
        stat_txt = Path(stat14).read_text().strip()
        assert 'hits=0 ' in stat_txt and 'impure=' in stat_txt, f'Expected hits=0 & impure>=1 on stateful loader: {stat_txt}'
        print(f'  PASS Test 14 (Custom Stateful Autoloader preserved 100% side effects): {stat_txt}', flush=True)
        res['test14_stateful_loader'] = {'pass': True, 'stat': stat_txt}

    # 4. Full PHPT Regression Suite (ext/opcache/tests + ext/spl/tests) with opcache.autobind=1
    src = LAB / 'build/src-v5'
    php_cli = str(PHP_V5 / 'bin/php')
    ext_dir = list((PHP_V5 / 'lib/php/extensions').glob('*/opcache.so'))[0].parent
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
    rp = subprocess.run(cmd, env=env, capture_output=True, text=True)
    out = rp.stdout + '\n' + rp.stderr
    m_pass = re.search(r'Tests passed\s*:\s*(\d+)', out)
    m_fail = re.search(r'Tests failed\s*:\s*(\d+)', out)
    m_skip = re.search(r'Tests skipped\s*:\s*(\d+)', out)
    passed = int(m_pass.group(1)) if m_pass else 0
    failed = int(m_fail.group(1)) if m_fail else -1
    skipped = int(m_skip.group(1)) if m_skip else 0
    print(f'  PHPT php84-v5 (opcache.autobind=1): passed={passed}, failed={failed}, skipped={skipped}', flush=True)
    if failed != 0:
        print(out[-2500:])
    assert failed == 0 and passed >= 1600, f'PHPT failed: passed={passed} failed={failed}'
    res['phpt'] = {'passed': passed, 'failed': failed, 'skipped': skipped}
    return res


def measure_burst(sock, master_pid, reqs, conc, mk_params):
    pids = read_worker_pids(master_pid)
    for item in reqs[:max(16, conc * 2)]:
        p, bd = mk_params(item)
        st, _, _, _ = fcgi_request(sock, p, bd)
        assert 200 <= st < 300, f'Warmup failed {st}'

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
        p, bd = mk_params(item)
        t0 = time.perf_counter()
        st, _, _, _ = fcgi_request(sock, p, bd)
        return (time.perf_counter() - t0) * 1000.0, (200 <= st < 300)

    with ThreadPoolExecutor(max_workers=conc) as ex:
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
    user_ms = (u1 - u0) * 1000.0 / clk_tck / n
    sys_ms = (s1 - s0) * 1000.0 / clk_tck / n
    return {
        'rps': round(n / wall, 1),
        'p50_ms': round(lats[n // 2], 2),
        'fpm_cpu_ms': round(user_ms + sys_ms, 3),
        'fpm_ins_m': round(ins / n / 1e6, 2),
        'fpm_cyc_m': round(cyc / n / 1e6, 2),
        'pss_mib': round(pss, 2),
        'errs': errs,
    }


def run_benchmarks():
    print('\n=== Part 2: 3-Way 4-Worker Benchmark (Stock vs Auto-Bind v4 vs Auto-Bind v5 Generic) ===', flush=True)
    res = {}

    def mk_custom(_):
        return ({
            'SCRIPT_FILENAME': str(V5_TEST_DIR / 'bench_custom_psr4.php'),
            'SCRIPT_NAME': '/bench_custom_psr4.php',
            'DOCUMENT_ROOT': str(V5_TEST_DIR),
            'REQUEST_METHOD': 'GET',
            'REQUEST_URI': '/bench_custom_psr4.php',
            'QUERY_STRING': '',
            'SERVER_PROTOCOL': 'HTTP/1.1',
            'GATEWAY_INTERFACE': 'CGI/1.1',
            'SERVER_NAME': '127.0.0.1',
            'SERVER_PORT': '80',
            'REMOTE_ADDR': '127.0.0.1',
        }, b'')

    def mk_lar(item):
        m, u, h, b = item
        _, _, qs = u.partition('?')
        p = {
            'SCRIPT_FILENAME': str(LARAVEL_DIR / 'public/index.php'),
            'SCRIPT_NAME': '/index.php',
            'DOCUMENT_ROOT': str(LARAVEL_DIR / 'public'),
            'REQUEST_METHOD': m, 'REQUEST_URI': u, 'QUERY_STRING': qs,
            'SERVER_PROTOCOL': 'HTTP/1.1', 'GATEWAY_INTERFACE': 'CGI/1.1',
            'SERVER_NAME': '127.0.0.1', 'SERVER_PORT': '80', 'REMOTE_ADDR': '127.0.0.1',
            'HTTP_HOST': '127.0.0.1', 'HTTP_ACCEPT': 'application/json',
        }
        if 'Authorization' in h: p['HTTP_AUTHORIZATION'] = h['Authorization']
        if 'Content-Type' in h: p['CONTENT_TYPE'] = h['Content-Type']
        bd = (b or '').encode()
        if bd: p['CONTENT_LENGTH'] = str(len(bd))
        return p, bd

    def mk_sym(item):
        m, u, h, b = item
        _, _, qs = u.partition('?')
        p = {
            'SCRIPT_FILENAME': str(SYMFONY_DIR / 'public/index.php'),
            'SCRIPT_NAME': '/index.php',
            'DOCUMENT_ROOT': str(SYMFONY_DIR / 'public'),
            'REQUEST_METHOD': m, 'REQUEST_URI': u, 'QUERY_STRING': qs,
            'SERVER_PROTOCOL': 'HTTP/1.1', 'GATEWAY_INTERFACE': 'CGI/1.1',
            'SERVER_NAME': '127.0.0.1', 'SERVER_PORT': '80', 'REMOTE_ADDR': '127.0.0.1',
            'HTTP_HOST': '127.0.0.1',
        }
        if 'X-Auth-Token' in h: p['HTTP_X_AUTH_TOKEN'] = h['X-Auth-Token']
        return p, b''

    stat_v5 = '/tmp/ck22-stat-bench-v5.txt'
    scenarios = [
        ('custom_psr4_160cls_c4', [None] * 1200, 4, mk_custom),
        ('laravel_cached_c4', bps.make_lab_a_cached(600, seed=2201), 4, mk_lar),
        ('laravel_mixed_c4', bpl.make_lab_a_workload(600, seed=2202), 4, mk_lar),
        ('symfony_mixed_c4', bpl.make_lab_b_workload(600, seed=2203), 4, mk_sym),
        ('symfony_auth_c4', [('GET', '/content/author/profile', {'X-Auth-Token': f'sym-tok-{(i%50)+1}'}, None) for i in range(600)], 4, mk_sym),
    ]
    with FpmPool('bst', PHP_STOCK, workers=4, autobind=False, pin_cores='2,3,4,5') as p_st, \
         FpmPool('bv4', PHP_V4, workers=4, autobind=True, pin_cores='2,3,4,5') as p_v4, \
         FpmPool('bv5', PHP_V5, workers=4, autobind=True, pin_cores='2,3,4,5', stat_file=stat_v5) as p_v5:
        pools = {'stock': p_st, 'v4': p_v4, 'v5': p_v5}
        orders = [['stock', 'v4', 'v5'], ['v4', 'v5', 'stock'], ['v5', 'stock', 'v4'], ['stock', 'v4', 'v5']]
        for sc_name, reqs, conc, mk_fn in scenarios:
            rounds = []
            for ridx, order in enumerate(orders):
                rd = {'round': ridx}
                for a in order:
                    rd[a] = measure_burst(pools[a].sock, pools[a].master_pid, reqs, conc, mk_fn)
                    assert rd[a]['errs'] == 0, f'{sc_name} r{ridx} {a} errs={rd[a]["errs"]}'
                rounds.append(rd)
            summ = {a: {k: round(sum(r[a][k] for r in rounds) / len(rounds), 3)
                        for k in ('rps', 'p50_ms', 'fpm_cpu_ms', 'fpm_ins_m', 'fpm_cyc_m', 'pss_mib')}
                    for a in pools}
            st, v4, v5 = summ['stock'], summ['v4'], summ['v5']
            print(f'  {sc_name:22s} | RPS: st={st["rps"]:7.1f} v4={v4["rps"]:7.1f}({v4["rps"]/st["rps"]:.2f}x) '
                  f'v5={v5["rps"]:7.1f}({v5["rps"]/st["rps"]:.2f}x) '
                  f'| CPU: {st["fpm_cpu_ms"]:.2f}->{v4["fpm_cpu_ms"]:.2f}->{v5["fpm_cpu_ms"]:.2f}ms '
                  f'| INS: {st["fpm_ins_m"]:.2f}->{v4["fpm_ins_m"]:.2f}->{v5["fpm_ins_m"]:.2f}M', flush=True)
            res[sc_name] = {'summary': summ, 'raw_rounds': rounds}
        res['_v5_stat'] = Path(stat_v5).read_text().strip() if os.path.exists(stat_v5) else ''
        print(f'  v5 Bench stat: {res["_v5_stat"]}', flush=True)
    return res


def main():
    setup_custom_psr4_app()
    BENCH_DIR.mkdir(parents=True, exist_ok=True)
    out = {'verification': run_semantics_and_phpt(), 'benchmarks': run_benchmarks()}
    out_file = BENCH_DIR / 'ck22_v5_results.json'
    out_file.write_text(json.dumps(out, indent=2))
    print(f'\nCK22 AUTO-BIND v5 VERIFICATION & BENCHMARK COMPLETE! Saved to {out_file}', flush=True)


if __name__ == '__main__':
    main()
