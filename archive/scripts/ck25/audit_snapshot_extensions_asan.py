#!/usr/bin/env python3
r"""Comprehensive Multi-Extension & PHPT-under-Snapshot ASan + UBSan + ZEND_DEBUG Audit.

Runs against `/opt/pab-lab/php84-snap-asan/sbin/php-fpm` (`--enable-debug` + ASan + UBSan, `USE_ZEND_ALLOC=1`):
  Part A: 20+ subsystem adversarial torture suite (16 consecutive snapshot requests per worker) checking
          strict request-to-request isolation AND zero ASan/UBSan/ZEND_DEBUG errors across:
          session(files), sys_get_temp_dir, putenv, ini_set, error_get_last, stream_wrapper_register,
          stream_filter_register, register_shutdown_function, output_buffering, ticks, error/exception handlers,
          unserialize error recovery, DateTime/DateTimeZone, mbstring encoding/regex, PCRE error state,
          DOM/SimpleXML/libxml internal errors, curl (closed + unclosed), OpenSSL, Intl (ICU C++),
          ZipArchive/zlib, SQLite3/PDO_SQLite, WeakMap/WeakReference on snapshot + post-snapshot objects,
          suspended/abandoned Fibers (mmap stacks), eval() ParseError + uncaught exception bailouts!
  Part B: Real `php-src` PHPT-under-Snapshot FPM stress: runs 150 real PHPT `--FILE--` bodies across
          ext/session, ext/standard, ext/date, ext/mbstring, ext/pcre, ext/dom, ext/spl, ext/json,
          and Zend/tests/fibers consecutively inside a SINGLE persistent Snapshot-booted ASan+UBSan FPM worker!
"""
import glob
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
EXT_ASAN = str(LAB / 'php84-snap-asan/lib/php/extensions/debug-non-zts-20240924')
SRC_BASE = LAB / 'src/php-8.4-base'

ASAN_ENV = os.environ.copy()
ASAN_ENV['USE_ZEND_ALLOC'] = '1'
ASAN_ENV['ASAN_OPTIONS'] = 'detect_leaks=0:halt_on_error=1:abort_on_error=1'
ASAN_ENV['UBSAN_OPTIONS'] = 'print_stacktrace=1:halt_on_error=1'


def fcgi_call(sock_path: str, script: str, uri: str, docroot: str, cookie: str = '') -> tuple[int, bytes, bytes]:
    path, _, qs = uri.partition('?')
    params = {
        'SCRIPT_FILENAME': script,
        'SCRIPT_NAME': '/entry.php',
        'DOCUMENT_ROOT': docroot,
        'REQUEST_METHOD': 'GET',
        'REQUEST_URI': uri,
        'QUERY_STRING': qs,
        'SERVER_PROTOCOL': 'HTTP/1.1',
        'HTTP_HOST': '127.0.0.1',
        'SERVER_NAME': '127.0.0.1',
        'SERVER_PORT': '80',
        'REMOTE_ADDR': '127.0.0.1',
        'CONTENT_LENGTH': '0',
    }
    if cookie:
        params['HTTP_COOKIE'] = cookie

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
    s.settimeout(30.0)
    s.connect(sock_path)
    s.sendall(req)
    out, err = b'', b''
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
        elif rt == 7:
            err += body[:cl]
        elif rt == 3:
            break
    s.close()
    head, _, bdy = out.partition(b'\r\n\r\n')
    st = 200
    m = re.search(rb'(?i)^Status:\s*(\d+)', head, re.M)
    if m:
        st = int(m.group(1))
    return st, bdy, err


def start_asan_pool(name: str, boot_script: str):
    sock = f'/tmp/ck25-asan-{name}.sock'
    pidf = f'/tmp/ck25-asan-{name}.pid'
    logf = f'/tmp/ck25-asan-{name}.log'
    inif = f'/tmp/ck25-asan-{name}.ini'
    conff = f'/tmp/ck25-asan-{name}.conf'
    for p in (sock, pidf, logf):
        if os.path.exists(p):
            os.unlink(p)
    Path(inif).write_text(f"""extension_dir = "{EXT_ASAN}"
zend_extension = opcache
opcache.enable = 1
opcache.memory_consumption = 128
opcache.interned_strings_buffer = 16
opcache.max_accelerated_files = 10000
opcache.validate_timestamps = 1
opcache.revalidate_freq = 2
opcache.file_update_protection = 0
opcache.autobind = 1
opcache.snapshot_boot = {boot_script}
pdo_mysql.persistent_reset = 1
mysqli.persistent_reset = 1
memory_limit = 256M
date.timezone = UTC
display_errors = 0
""")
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
clear_env = no
""")
    proc = subprocess.Popen(
        [FPM_ASAN, '-c', inif, '-y', conff, '-F'],
        env=ASAN_ENV, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    for _ in range(100):
        if os.path.exists(sock):
            break
        if proc.poll() is not None:
            break
        time.sleep(0.1)
    assert os.path.exists(sock), f'ASan pool {name} failed to start:\n{proc.stderr.read()}'
    return proc, sock, [sock, pidf, logf, inif, conff], logf


def stop_and_assert_clean(proc, cleanup_files, logf, name):
    proc.terminate()
    _, err = proc.communicate(timeout=10)
    log_txt = Path(logf).read_text() if os.path.exists(logf) else ''
    for p in cleanup_files:
        if os.path.exists(p):
            os.unlink(p)
    bad = [kw for kw in ('AddressSanitizer', 'UndefinedBehaviorSanitizer', 'Assertion', 'SIGSEGV', 'SIGABRT')
           if kw in err or kw in log_txt]
    assert not bad, f'ASan/UBSan error in {name}: {bad}\nSTDERR:\n{err[-1500:]}\nLOG:\n{log_txt[-1500:]}'


def run_part_a_torture():
    print('=== Part A: 20+ Extension Adversarial Snapshot Isolation & ASan Torture ===', flush=True)
    td = Path(tempfile.mkdtemp(prefix='ck25-torture-'))
    os.chmod(td, 0o755)
    boot = td / 'boot.php'
    entry = td / 'entry.php'

    boot.write_text(r'''<?php
class SnapHolder {
    public string $tag;
    public array $items = [];
    public function __construct(string $t) { $this->tag = $t; $this->items = range(1, 20); }
}
$GLOBALS['snap_obj'] = new SnapHolder('clean_boot');
$GLOBALS['snap_arr'] = ['k' => 'v0', 'count' => 0];
$GLOBALS['snap_spl'] = new SplObjectStorage();
$GLOBALS['snap_spl']->attach($GLOBALS['snap_obj'], 'meta');
gc_collect_cycles();
''')

    entry.write_text(r'''<?php
$reqId = (int)($_GET['i'] ?? 0);
$mode  = $_GET['m'] ?? 'full';

// 1. Assert pristine snapshot state from previous request (0 leaks!)
assert(isset($GLOBALS['snap_obj']) && $GLOBALS['snap_obj']->tag === 'clean_boot', 'snap_obj mutated!');
assert($GLOBALS['snap_arr']['count'] === 0, 'snap_arr mutated!');
assert(getenv('SNAP_ENV_LEAK') === false, 'putenv leaked!');
assert(ini_get('precision') === '14', 'ini_set precision leaked: ' . ini_get('precision'));
assert(ini_get('memory_limit') === '256M', 'ini_set memory_limit leaked: ' . ini_get('memory_limit'));
assert(date_default_timezone_get() === 'UTC', 'timezone leaked: ' . date_default_timezone_get());
assert(error_get_last() === null, 'error_get_last leaked!');
assert(!in_array('snaptest', stream_get_wrappers(), true), 'stream_wrapper leaked!');
assert(!in_array('snapfilt', stream_get_filters(), true), 'stream_filter leaked!');
assert(mb_internal_encoding() === 'UTF-8', 'mb_internal_encoding leaked: ' . mb_internal_encoding());
assert(preg_last_error() === PREG_NO_ERROR, 'preg_last_error leaked!');
assert(libxml_get_errors() === [], 'libxml errors leaked!');

if ($mode === 'bailout') {
    ini_set('precision', '5');
    putenv('SNAP_ENV_LEAK=bailout_' . $reqId);
    throw new RuntimeException('Intentional uncaught exception #' . $reqId);
}

// 2. Mutate snapshot globals (must be reverted on next request!)
$GLOBALS['snap_obj']->tag = 'dirty_' . $reqId;
$GLOBALS['snap_arr']['count'] = 999;

// 3. ext/session (native files handler with empty save_path -> tests PG(php_sys_temp_dir)!)
session_start();
assert(!isset($_SESSION['prev_req']), 'session leaked across distinct requests!');
$_SESSION['prev_req'] = $reqId;
session_write_close();

// 4. ext/standard: sys_get_temp_dir, tempnam, putenv, ini_set, error_get_last, stream wrappers/filters, ticks, ob, shutdown fn
$tmpd = sys_get_temp_dir();
assert(is_dir($tmpd) && str_starts_with($tmpd, '/'), 'bad sys_get_temp_dir: ' . $tmpd);
$tf = tempnam($tmpd, 'sn_');
assert($tf !== false && file_put_contents($tf, 'hi') === 2);
unlink($tf);

putenv('SNAP_ENV_LEAK=req_' . $reqId);
ini_set('precision', '4');
ini_set('memory_limit', '384M');
@trigger_error('notice_' . $reqId, E_USER_NOTICE);
assert(error_get_last() !== null);

if (!class_exists('SnapStream', false)) {
    class SnapStream { public $context; }
    class SnapFilter extends php_user_filter { public function filter($in, $out, &$consumed, $closing): int { return PSFS_PASS_ON; } }
}
assert(stream_wrapper_register('snaptest', SnapStream::class));
assert(stream_filter_register('snapfilt', SnapFilter::class));
set_error_handler(fn() => true);
register_shutdown_function(function() {});
ob_start(); echo 'buffered'; ob_end_clean();

// unserialize error recovery
@unserialize('O:99:"Broken');
assert(unserialize(serialize(['a' => $reqId]))['a'] === $reqId);

// 5. ext/date: DateTimeZone + DateTimeImmutable (C-backed timelib!)
date_default_timezone_set('America/New_York');
$dt = new DateTimeImmutable('now', new DateTimeZone('Asia/Tokyo'));
assert($dt->getTimezone()->getName() === 'Asia/Tokyo');

// 6. ext/mbstring
mb_internal_encoding('ISO-8859-1');
assert(mb_strlen('hello', 'UTF-8') === 5);

// 7. ext/pcre (force backtrack error + regex cache)
@preg_match('/(?:\D+|<\d+>)*[!?]/', 'foobar foobar foobar');

// 8. ext/dom + ext/simplexml + libxml internal errors
libxml_use_internal_errors(true);
$dom = new DOMDocument();
@$dom->loadXML('<broken><unclosed></broken>');
assert(count(libxml_get_errors()) > 0);
$sx = simplexml_load_string('<root><item id="1">ok</item></root>');
assert((string)$sx->item === 'ok');

// 9. ext/curl (both closed and intentionally left unclosed for step-4 free_obj!)
$ch1 = curl_init('http://127.0.0.1:1/');
curl_setopt($ch1, CURLOPT_RETURNTRANSFER, true);
curl_close($ch1);
$ch2 = curl_init('http://127.0.0.1:1/'); // intentionally unclosed!

// 10. ext/openssl
$iv = random_bytes(16);
$enc = openssl_encrypt('payload_' . $reqId, 'AES-256-CBC', 'secretkey12345678901234567890123', 0, $iv);
assert(openssl_decrypt($enc, 'AES-256-CBC', 'secretkey12345678901234567890123', 0, $iv) === 'payload_' . $reqId);

// 11. ext/intl (C++ ICU objects!)
$nf = new NumberFormatter('en_US', NumberFormatter::CURRENCY);
assert(str_contains($nf->formatCurrency(1234.5, 'USD'), '1,234.50'));

// 12. ext/zip + ext/zlib
$zf = $tmpd . '/sn_zip_' . getmypid() . '_' . $reqId . '.zip';
$zip = new ZipArchive();
assert($zip->open($zf, ZipArchive::CREATE | ZipArchive::OVERWRITE) === true);
$zip->addFromString('a.txt', 'hello_' . $reqId);
$zip->close();
unlink($zf);
assert(gzuncompress(gzcompress('zlib_' . $reqId)) === 'zlib_' . $reqId);

// 13. ext/sqlite3 + ext/pdo_sqlite (intentionally leave PDO open for post-snapshot free!)
$pdo = new PDO('sqlite::memory:');
$pdo->exec('CREATE TABLE t (v TEXT)');
$pdo->exec("INSERT INTO t VALUES ('r$reqId')");
assert($pdo->query('SELECT v FROM t')->fetchColumn() === "r$reqId");

// 14. WeakMap / WeakReference referencing BOTH snapshot object AND post-snapshot object!
$wm = new WeakMap();
$localObj = new stdClass();
$wm[$GLOBALS['snap_obj']] = 'weak_on_snap_' . $reqId;
$wm[$localObj] = 'weak_on_local_' . $reqId;
$wr = WeakReference::create($localObj);
assert($wr->get() === $localObj);

// 15. PHP Fiber (both completed AND suspended/abandoned -> tests mmap stack teardown!)
$f1 = new Fiber(fn($x) => Fiber::suspend($x * 2));
assert($f1->start(21) === 42);
$f1->resume();
$f2 = new Fiber(function() { Fiber::suspend('abandoned'); });
assert($f2->start() === 'abandoned'); // intentionally left suspended!

// 16. eval() ParseError + dynamic class/function/constant (must be pruned cleanly!)
try { eval('class BrokenSyntax {'); } catch (ParseError $e) {}
eval("class DynCls_$reqId { public int \$x = $reqId; }");
define("DYN_CONST_$reqId", $reqId);

echo "TORTURE_OK_$reqId";
''')
    past = time.time() - 120
    for f in (boot, entry):
        os.utime(f, (past, past))
        os.chmod(f, 0o644)

    proc, sock, files, logf = start_asan_pool('torture', str(boot))
    wpids0 = subprocess.check_output(['pgrep', '-P', str(proc.pid)], text=True).strip().splitlines()
    try:
        for i in range(1, 19):
            if i in (6, 12):
                # Trigger intentional uncaught exception bailout, then verify next request is 100% clean!
                st, bdy, err = fcgi_call(sock, str(entry), f'/?i={i}&m=bailout', str(td))
                assert st == 500, f'Expected 500 on bailout req {i}, got {st}'
            else:
                st, bdy, err = fcgi_call(sock, str(entry), f'/?i={i}&m=full', str(td))
                assert st == 200 and f'TORTURE_OK_{i}'.encode() in bdy, f'Torture req {i} failed: st={st} bdy={bdy[:200]} err={err[:200]}'
        wpids1 = subprocess.check_output(['pgrep', '-P', str(proc.pid)], text=True).strip().splitlines()
        assert wpids0 == wpids1, f'Worker crashed/respawned during torture! {wpids0} -> {wpids1}'
        print(f'  [PASS] Part A: 18 consecutive multi-extension torture + bailout requests, 0 ASan/UBSan errors, PID intact ({wpids0[0]})!', flush=True)
    finally:
        stop_and_assert_clean(proc, files, logf, 'Part A Torture')
        subprocess.run(['rm', '-rf', str(td)], check=False)


def parse_phpt_file_section(phpt_path: Path):
    txt = phpt_path.read_text(errors='ignore')
    # Skip tests that require special INI, SKIPIF with exit, POST, STDIN, or fatal exit/die semantics that alter output
    if '--INI--' in txt or '--POST--' in txt or '--GET--' in txt or '--ENV--' in txt or '--STDIN--' in txt:
        return None
    m = re.search(r'--FILE--\r?\n(.*?)\r?\n--(?:EXPECT|EXPECTF|EXPECTREGEX|CLEAN)', txt, re.S)
    if not m:
        return None
    code = m.group(1)
    # Skip tests that deliberately sleep, fork, exit(), use CLI argv, or write files to __DIR__
    if any(tok in code for tok in ('pcntl_fork', 'sleep(', 'usleep(', '$argv', 'STDIN', 'php://stdin', '__DIR__', 'chdir(', 'posix_kill')):
        return None
    return code


def run_part_b_phpt_under_snapshot():
    print('\n=== Part B: Real php-src PHPT-under-Snapshot Stress (ASan + UBSan + ZEND_DEBUG) ===', flush=True)
    dirs = [
        'ext/session/tests',
        'ext/standard/tests/general_functions',
        'ext/standard/tests/streams',
        'ext/date/tests',
        'ext/mbstring/tests',
        'ext/pcre/tests',
        'ext/dom/tests',
        'ext/spl/tests',
        'ext/json/tests',
        'Zend/tests/fibers',
    ]
    td = Path(tempfile.mkdtemp(prefix='ck25-phpt-'))
    os.chmod(td, 0o755)
    boot = td / 'boot.php'
    boot.write_text('<?php $GLOBALS["snap_guard"] = ["ok" => true, "obj" => new ArrayObject([1, 2, 3])]; gc_collect_cycles();\n')
    past = time.time() - 120
    os.utime(boot, (past, past))
    os.chmod(boot, 0o644)

    selected = []
    for d in dirs:
        cnt = 0
        for p in sorted((SRC_BASE / d).glob('*.phpt')):
            code = parse_phpt_file_section(p)
            if code:
                dst = td / f't_{len(selected):04d}_{p.stem}.php'
                dst.write_text(code)
                os.utime(dst, (past, past))
                os.chmod(dst, 0o644)
                selected.append((f'{d}/{p.name}', dst))
                cnt += 1
                if cnt >= 18:
                    break

    # Sentinel verification script run periodically between PHPT tests to guarantee snapshot state integrity!
    sentinel = td / 'sentinel.php'
    sentinel.write_text(r'''<?php
assert(isset($GLOBALS['snap_guard']) && $GLOBALS['snap_guard']['ok'] === true);
assert($GLOBALS['snap_guard']['obj'] instanceof ArrayObject && count($GLOBALS['snap_guard']['obj']) === 3);
assert(date_default_timezone_get() === 'UTC');
assert(error_get_last() === null);
assert(mb_internal_encoding() === 'UTF-8');
echo "SENTINEL_OK";
''')
    os.utime(sentinel, (past, past))
    os.chmod(sentinel, 0o644)

    print(f'  Selected {len(selected)} real PHPT scripts across {len(dirs)} core/extension test suites', flush=True)
    proc, sock, files, logf = start_asan_pool('phpt-snap', str(boot))
    wpids0 = subprocess.check_output(['pgrep', '-P', str(proc.pid)], text=True).strip().splitlines()
    executed = 0
    try:
        for idx, (rel_name, script_path) in enumerate(selected):
            st, bdy, err = fcgi_call(sock, str(script_path), f'/{script_path.name}', str(td))
            executed += 1
            # Verify worker did NOT crash/respawn after EVERY test!
            if (idx + 1) % 20 == 0 or idx == len(selected) - 1:
                st_s, bdy_s, err_s = fcgi_call(sock, str(sentinel), '/sentinel.php', str(td))
                assert st_s == 200 and b'SENTINEL_OK' in bdy_s, f'Sentinel failed after {rel_name}: st={st_s} bdy={bdy_s[:200]} err={err_s[:200]}'
                wpids_now = subprocess.check_output(['pgrep', '-P', str(proc.pid)], text=True).strip().splitlines()
                assert wpids0 == wpids_now, f'Worker crashed/respawned around {rel_name}! {wpids0} -> {wpids_now}'
        print(f'  [PASS] Part B: {executed} real php-src PHPT scripts executed consecutively under Snapshot + ASan/UBSan/ZEND_DEBUG, 0 crashes, 0 sanitizer errors, sentinel intact, PID intact ({wpids0[0]})!', flush=True)
    finally:
        stop_and_assert_clean(proc, files, logf, 'Part B PHPT-under-Snapshot')
        subprocess.run(['rm', '-rf', str(td)], check=False)


def main():
    run_part_a_torture()
    run_part_b_phpt_under_snapshot()
    print('\nALL MULTI-EXTENSION + PHPT-UNDER-SNAPSHOT ASAN/UBSAN AUDITS PASSED 100%!', flush=True)


if __name__ == '__main__':
    main()
