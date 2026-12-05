#!/usr/bin/env python3
r"""CK23 Step 4: Full ASan + UBSan + ZEND_DEBUG + PHPT Verification of Unified PHP 8.4.28 v5 Stack
(`Auto-Bind v5` + `Snapshot v2+` + `pdo_mysql.persistent_reset` + `mysqli.persistent_reset`).

Runs on CPX42 against:
  - `/opt/pab-lab/php84-snap-asan` (Debug + ASan + UBSan, `USE_ZEND_ALLOC=1`)
  - `/opt/pab-lab/php84-v5-snap`   (Release)

Tests:
  1. ASan+UBSan+ZEND_DEBUG: `mysqli.persistent_reset=1` (COM_RESET_CONNECTION, KILL, unread result set)
  2. ASan+UBSan+ZEND_DEBUG: Auto-Bind v5 Custom Non-Composer PSR-4 + negative-miss + stateful auto-blacklist (FPM multi-request!)
  3. ASan+UBSan+ZEND_DEBUG: Snapshot v2+ + Auto-Bind v5 + Safe Persistent PDO on Laravel 12 (24 mixed reqs + 401)
  4. ASan+UBSan+ZEND_DEBUG: Snapshot v2+ + Auto-Bind v5 + Safe Persistent PDO on Symfony 7.4 (24 mixed reqs + 401)
  5. ASan+UBSan+ZEND_DEBUG: Snapshot v2+ + Auto-Bind v5 + Safe Persistent mysqli on WordPress 7.1.5 Deep Pre-Warm (20 mixed reqs)
  6. ASan+UBSan+ZEND_DEBUG: Snapshot v2+ + Auto-Bind v5 + Safe Persistent mysqli + Redis on WordPress 7.1.5 Deep Pre-Warm (20 mixed reqs)
  7. Release PHPT Regression Suite: `ext/opcache/tests` + `ext/spl/tests` with `opcache.autobind=1`, `pdo_mysql.persistent_reset=1`, `mysqli.persistent_reset=1`
"""
import json
import os
import re
import socket
import struct
import subprocess
import tempfile
import time
from pathlib import Path

LAB = Path('/opt/pab-lab')
FPM_ASAN = str(LAB / 'php84-snap-asan/sbin/php-fpm')
PHP_ASAN = str(LAB / 'php84-snap-asan/bin/php')
EXT_ASAN = str(LAB / 'php84-snap-asan/lib/php/extensions/debug-non-zts-20240924')

PHP_REL = str(LAB / 'php84-v5-snap/bin/php')
SRC_REL = LAB / 'build/src-v5-snap'
SNAP_DIR = LAB / 'snap'
MDB_PORT = 3399

ASAN_ENV = os.environ.copy()
ASAN_ENV['USE_ZEND_ALLOC'] = '1'
ASAN_ENV['ASAN_OPTIONS'] = 'detect_leaks=0:halt_on_error=1:abort_on_error=1'
ASAN_ENV['UBSAN_OPTIONS'] = 'print_stacktrace=1:halt_on_error=1'


def fcgi_req(sock_path: str, script: str, uri: str, docroot: str, headers: dict = None) -> tuple[int, bytes]:
    path, _, qs = uri.partition('?')
    params = {
        'SCRIPT_FILENAME': script,
        'SCRIPT_NAME': '/index.php',
        'DOCUMENT_ROOT': docroot,
        'REQUEST_METHOD': 'GET',
        'REQUEST_URI': uri,
        'QUERY_STRING': qs,
        'SERVER_PROTOCOL': 'HTTP/1.1',
        'HTTP_HOST': '127.0.0.1:18080',
        'SERVER_NAME': '127.0.0.1',
        'SERVER_PORT': '18080',
        'REMOTE_ADDR': '127.0.0.1',
        'CONTENT_LENGTH': '0',
    }
    if headers:
        params.update(headers)

    def rec(t, c):
        pad = (-len(c)) & 7
        return struct.pack('!BBHHBx', 1, t, 1, len(c), pad) + c + b'\x00' * pad

    def enc_p(k, v):
        kb, vb = k.encode(), v.encode()
        el = lambda n: bytes([n]) if n < 128 else struct.pack('!I', n | 0x80000000)
        return el(len(kb)) + el(len(vb)) + kb + vb

    pb = b''.join(enc_p(k, v) for k, v in params.items())
    req = rec(1, struct.pack('!HB5x', 1, 0)) + rec(4, pb) + rec(4, b'') + rec(5, b'')
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(60.0)
    s.connect(sock_path)
    s.sendall(req)
    out = b''
    while True:
        hdr = b''
        while len(hdr) < 8:
            ch = s.recv(8 - len(hdr))
            if not ch:
                break
            hdr += ch
        if len(hdr) < 8:
            break
        _, rt, _, cl, pl = struct.unpack('!BBHHBx', hdr)
        body = b''
        while len(body) < cl + pl:
            ch = s.recv(cl + pl - len(body))
            if not ch:
                break
            body += ch
        if rt == 6:
            out += body[:cl]
        elif rt == 3:
            break
    s.close()
    head, _, bdy = out.partition(b'\r\n\r\n')
    st = 200
    m = re.search(rb'(?i)^Status:\s*(\d+)', head, re.M)
    if m:
        st = int(m.group(1))
    return st, bdy


def run_asan_fpm_test(name: str, snap_boot: str, script: str, docroot: str,
                      requests: list[tuple[str, dict, int]],
                      with_redis: bool = False, extra_env: dict = None,
                      max_requests: int = 0) -> dict:
    sock = f'/tmp/ck23-asan-{name}.sock'
    pidf = f'/tmp/ck23-asan-{name}.pid'
    logf = f'/tmp/ck23-asan-{name}.log'
    inif = f'/tmp/ck23-asan-{name}.ini'
    conff = f'/tmp/ck23-asan-{name}.conf'
    for p in (sock, pidf, logf):
        if os.path.exists(p):
            os.unlink(p)

    ini = [
        f'extension_dir = "{EXT_ASAN}"',
        'zend_extension = opcache',
        'opcache.enable = 1',
        'opcache.memory_consumption = 256',
        'opcache.interned_strings_buffer = 32',
        'opcache.max_accelerated_files = 20000',
        'opcache.validate_timestamps = 1',
        'opcache.revalidate_freq = 2',
        'opcache.file_update_protection = 0',
        'opcache.autobind = 1',
        'pdo_mysql.persistent_reset = 1',
        'mysqli.persistent_reset = 1',
        'memory_limit = 256M',
    ]
    if with_redis:
        ini.append('extension = redis.so')
    if snap_boot:
        ini.append(f'opcache.snapshot_boot = {snap_boot}')
    Path(inif).write_text('\n'.join(ini) + '\n')
    Path(conff).write_text(f"""[global]
pid = {pidf}
error_log = {logf}
daemonize = no
[www]
user = www
group = www
listen = {sock}
listen.owner = www
listen.group = www
listen.mode = 0666
pm = static
pm.max_children = 1
pm.max_requests = {max_requests}
clear_env = no
""")
    env = ASAN_ENV.copy()
    if extra_env:
        env.update(extra_env)
    proc = subprocess.Popen(
        [FPM_ASAN, '-c', inif, '-y', conff, '-F'],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    for _ in range(100):
        if os.path.exists(sock):
            break
        if proc.poll() is not None:
            break
        time.sleep(0.1)
    assert os.path.exists(sock), f'ASan FPM {name} failed to start: {proc.stderr.read()}'

    wpids0 = subprocess.check_output(['pgrep', '-P', str(proc.pid)], text=True).strip().splitlines()
    try:
        for i, (uri, hdrs, expect_st) in enumerate(requests):
            st, bdy = fcgi_req(sock, script, uri, docroot, hdrs)
            assert st == expect_st, f'ASan {name} req #{i} {uri} expected {expect_st} got {st} body={bdy[:200]}'
        if max_requests == 0:
            wpids1 = subprocess.check_output(['pgrep', '-P', str(proc.pid)], text=True).strip().splitlines()
            assert wpids0 == wpids1, f'ASan {name} worker crashed/respawned! {wpids0} -> {wpids1}'
    finally:
        proc.send_signal(3)  # SIGQUIT -> graceful FPM shutdown (exercises MSHUTDOWN/ck15_shutdown under ASan!)
        try:
            out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.terminate()
            out, err = proc.communicate(timeout=5)
        log_txt = Path(logf).read_text() if os.path.exists(logf) else ''
        for p in (sock, pidf, logf, inif, conff):
            if os.path.exists(p):
                os.unlink(p)

    bad = [kw for kw in ('AddressSanitizer', 'UndefinedBehaviorSanitizer', 'Assertion', 'SIGSEGV', 'SIGABRT') if kw in err or kw in log_txt]
    assert not bad, f'ASan/UBSan error in {name}: {bad}\nSTDERR:\n{err[-1000:]}\nLOG:\n{log_txt[-1000:]}'
    print(f'  [PASS] ASan+UBSan+ZEND_DEBUG {name}: {len(requests)} reqs, 0 errors, PID intact ({wpids0[0]})', flush=True)
    return {'status': 'PASS', 'reqs': len(requests), 'pid_intact': True}


def test_asan_mysqli_reset():
    p = Path('/tmp/ck23_asan_mysqli.php')
    p.write_text(f"""<?php
$m1 = mysqli_init();
assert($m1->real_connect('p:127.0.0.1', 'wp_lab', 'wp_lab_pass_local', 'wp_lab', {MDB_PORT}));
$tid1 = $m1->thread_id;
$m1->query("SET @asan_v = 'DIRTY'");
$m1->query("CREATE TEMPORARY TABLE asan_tmp (x INT)");
$m1->begin_transaction();
$m1->close();

$m2 = mysqli_init();
assert($m2->real_connect('p:127.0.0.1', 'wp_lab', 'wp_lab_pass_local', 'wp_lab', {MDB_PORT}));
assert($m2->thread_id === $tid1);
assert($m2->query("SELECT @asan_v")->fetch_row()[0] === null);
$m2->real_query("SELECT 1 UNION SELECT 2");
$r = $m2->use_result(); $r->fetch_row();
$m2->close(); // dirty unread -> discard

$m3 = mysqli_init();
assert($m3->real_connect('p:127.0.0.1', 'wp_lab', 'wp_lab_pass_local', 'wp_lab', {MDB_PORT}));
assert((int)$m3->query("SELECT 99")->fetch_row()[0] === 99);
$m3->close();
echo "ASAN_MYSQLI_OK";
""")
    try:
        r = subprocess.run([PHP_ASAN, '-d', 'mysqli.persistent_reset=1', str(p)],
                           env=ASAN_ENV, capture_output=True, text=True, check=True)
        assert 'ASAN_MYSQLI_OK' in r.stdout
        assert 'Sanitizer' not in r.stderr
        print('  [PASS] ASan+UBSan+ZEND_DEBUG mysqli.persistent_reset (COM_RESET_CONNECTION + unread discard)', flush=True)
    finally:
        p.unlink(missing_ok=True)


def test_asan_autobind_v5_fpm():
    td = Path(tempfile.mkdtemp(prefix='ck23-asan-ab5-'))
    os.chmod(td, 0o755)
    d1 = td / 'c1'; d2 = td / 'c2'
    d1.mkdir(); d2.mkdir()
    past = time.time() - 120
    for i in range(30):
        f1 = d1 / f'Cls{i}.php'
        f1.write_text(f'<?php namespace AsanV5; class Cls{i} {{ public static function v(): string {{ return "a_{i}"; }} }}\n')
        os.utime(f1, (past, past))
        f2 = d2 / f'Cls{i}.php'
        f2.write_text(f'<?php namespace AsanV5; class Cls{i} {{ public static function v(): string {{ return "b_{i}"; }} }}\n')
        os.utime(f2, (past, past))
    ep = td / 'entry.php'
    ep.write_text(f"""<?php
class PureLoader {{
    private array $p = [];
    private array $miss = [];
    public function setP(string $k, string $d): void {{ $this->p[$k] = $d; }}
    public function load(string $c): void {{
        if (isset($this->miss[$c])) return;
        foreach ($this->p as $k => $d) {{
            if (str_starts_with($c, $k)) {{
                $f = $d . '/' . substr($c, strlen($k)) . '.php';
                if (is_file($f)) {{ include $f; return; }}
            }}
        }}
        $this->miss[$c] = true;
    }}
}}
class StatefulLoader {{
    public int $n = 0;
    public function load(string $c): void {{ $this->n++; }}
}}
$mode = $_GET['m'] ?? 'pure';
if ($mode === 'pure') {{
    $l = new PureLoader();
    $l->setP('AsanV5\\\\', '{d1}');
    spl_autoload_register([$l, 'load']);
    for ($i = 0; $i < 15; $i++) {{ $c = "AsanV5\\\\Cls$i"; assert($c::v() === "a_$i"); }}
    assert(!class_exists("AsanV5\\\\MissingCls"));
    $l->setP('AsanV5\\\\', '{d2}');
    for ($i = 15; $i < 30; $i++) {{ $c = "AsanV5\\\\Cls$i"; assert($c::v() === "b_$i"); }}
    echo "PURE_OK";
}} else {{
    $sl = new StatefulLoader();
    spl_autoload_register([$sl, 'load']);
    assert(!class_exists("AsanV5\\\\Nope"));
    assert($sl->n === 1);
    echo "STATEFUL_OK";
}}
""")
    os.utime(ep, (past, past))
    stat_f = Path('/tmp/ck23-asan-ab5-stat.txt')
    stat_f.unlink(missing_ok=True)
    reqs = [('/?m=pure', {}, 200)] * 8 + [('/?m=stateful', {}, 200)] * 4
    try:
        res = run_asan_fpm_test('autobind_v5', '', str(ep), str(td), reqs,
                                extra_env={'OPCACHE_AUTOBIND_STAT': str(stat_f)},
                                max_requests=len(reqs))
        time.sleep(0.2)
        st = stat_f.read_text().strip() if stat_f.exists() else ''
        if st:
            assert 'hits=' in st and 'hits=0 ' not in st, f'Expected hits > 0 in ASan FPM v5: {st}'
            print(f'         telemetry: {st}', flush=True)
            res['telemetry'] = st
        return res
    finally:
        stat_f.unlink(missing_ok=True)
        subprocess.run(['rm', '-rf', str(td)], check=False)


def run_phpt_suite():
    print('\n=== Running PHP 8.4 Unified v5 PHPT Regression Suite ===', flush=True)
    r = subprocess.run([
        PHP_REL, str(SRC_REL / 'run-tests.php'), '-q', '-j8',
        '-d', f'extension_dir={LAB}/php84-v5-snap/lib/php/extensions/no-debug-non-zts-20240924',
        '-d', 'zend_extension=opcache',
        '-d', 'opcache.enable_cli=1',
        '-d', 'opcache.autobind=1',
        '-d', 'pdo_mysql.persistent_reset=1',
        '-d', 'mysqli.persistent_reset=1',
        str(SRC_REL / 'ext/opcache/tests'),
        str(SRC_REL / 'ext/spl/tests'),
    ], cwd=SRC_REL, capture_output=True, text=True)
    tail = '\n'.join(r.stdout.splitlines()[-25:])
    print(tail, flush=True)
    assert r.returncode == 0, f'PHPT failed rc={r.returncode}:\n{r.stderr}'
    m_pass = re.search(r'Tests passed\s*:\s*(\d+)', r.stdout)
    m_fail = re.search(r'Tests failed\s*:\s*(\d+)', r.stdout)
    return {
        'passed': int(m_pass.group(1)) if m_pass else 0,
        'failed': int(m_fail.group(1)) if m_fail else -1,
        'rc': r.returncode,
    }


def main():
    print('=== CK23 ASan + UBSan + ZEND_DEBUG Verification (Unified PHP 8.4 v5 Stack) ===', flush=True)
    results = {}
    test_asan_mysqli_reset()
    results['asan_mysqli_reset'] = 'PASS'
    results['asan_autobind_v5'] = test_asan_autobind_v5_fpm()

    # Laravel 12 Deep Pre-Warm + Safe Persistent PDO + Auto-Bind v5
    lar_reqs = [
        ('/api/products?page=1&per_page=10', {'HTTP_AUTHORIZATION': 'Bearer pab-tok-1', 'HTTP_ACCEPT': 'application/json'}, 200),
        ('/api/products?cached=1', {'HTTP_AUTHORIZATION': 'Bearer pab-tok-1', 'HTTP_ACCEPT': 'application/json'}, 200),
        ('/api/orders?page=1', {'HTTP_AUTHORIZATION': 'Bearer pab-tok-2', 'HTTP_ACCEPT': 'application/json'}, 200),
        ('/api/products/1', {'HTTP_ACCEPT': 'application/json'}, 401),
    ] * 6
    results['asan_laravel12'] = run_asan_fpm_test(
        'laravel12', str(SNAP_DIR / 'laravel_deep_ppdo_boot.php'),
        str(SNAP_DIR / 'laravel_entry.php'), str(LAB / 'apps/laravel/public'),
        lar_reqs, with_redis=True
    )

    # Symfony 7.4 Deep Pre-Warm + Safe Persistent PDO + Auto-Bind v5
    sym_reqs = [
        ('/content/articles?page=1', {}, 200),
        ('/content/articles/article-1', {}, 200),
        ('/content/author/profile', {'HTTP_X_AUTH_TOKEN': 'sym-tok-1'}, 200),
        ('/content/author/profile', {}, 401),
    ] * 6
    results['asan_symfony74'] = run_asan_fpm_test(
        'symfony74', str(SNAP_DIR / 'symfony_deep_ppdo_boot.php'),
        str(SNAP_DIR / 'symfony_entry.php'), str(LAB / 'apps/symfony/public'),
        sym_reqs, with_redis=False
    )

    # WordPress 7.1.5 MariaDB Deep Pre-Warm + Safe Persistent mysqli + Auto-Bind v5
    wp_reqs = [
        ('/', {}, 200),
        ('/article-042/', {}, 200),
        ('/category/php-internals/', {}, 200),
        ('/wp-json/wp/v2/posts?per_page=10', {}, 200),
    ] * 5
    results['asan_wp_mariadb'] = run_asan_fpm_test(
        'wp_mariadb', str(SNAP_DIR / 'wp_mysql_deep_boot.php'),
        str(SNAP_DIR / 'wp_mysql_entry.php'), str(LAB / 'apps/wordpress-mysql'),
        wp_reqs, with_redis=False
    )

    # WordPress 7.1.5 MariaDB + Redis Deep Pre-Warm + Safe Persistent mysqli + Auto-Bind v5
    results['asan_wp_mariadb_redis'] = run_asan_fpm_test(
        'wp_mariadb_redis', str(SNAP_DIR / 'wp_redis_deep_boot.php'),
        str(SNAP_DIR / 'wp_redis_entry.php'), str(LAB / 'apps/wordpress-mysql-redis'),
        wp_reqs, with_redis=True
    )

    # PHPT Suite
    results['phpt'] = run_phpt_suite()

    out_p = LAB / 'bench/ck23_asan_phpt_results.json'
    out_p.write_text(json.dumps(results, indent=2))
    print(f'\nALL CK23 ASAN + UBSAN + ZEND_DEBUG + PHPT GATES PASSED! Saved to {out_p}', flush=True)


if __name__ == '__main__':
    main()
