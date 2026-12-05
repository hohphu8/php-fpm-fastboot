#!/usr/bin/env python3
"""CK26 A01: Differential Stock-vs-Snapshot PHPT Harness with Real --SKIPIF-- / --EXPECT-- / --EXPECTF-- / --EXPECTREGEX-- / --CLEAN--.

Unlike stress-only execution, every PHPT test must pass ALL 3 checks:
  1. Snapshot output matches Stock FPM output (status, stdout, stderr)
  2. Snapshot output satisfies the PHPT file's own --EXPECT-- / --EXPECTF-- / --EXPECTREGEX--
  3. Pre-booted Snapshot sentinel remains intact with zero cross-request leakage
"""
import argparse
import os
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import time
from pathlib import Path


def pool_user_lines() -> str:
    if os.geteuid() == 0:
        return 'user = www\ngroup = www\nlisten.owner = www\nlisten.group = www\nlisten.mode = 0666\n'
    return ''


def fcgi_call(sock_path: str, script_filename: str, uri: str, docroot: str):
    params = {
        'SCRIPT_FILENAME': script_filename,
        'SCRIPT_NAME': uri,
        'DOCUMENT_ROOT': docroot,
        'REQUEST_METHOD': 'GET',
        'REQUEST_URI': uri,
        'QUERY_STRING': '',
        'SERVER_PROTOCOL': 'HTTP/1.1',
        'HTTP_HOST': 'phpt.test',
        'SERVER_NAME': 'phpt.test',
        'SERVER_PORT': '80',
        'REMOTE_ADDR': '127.0.0.1',
        'REMOTE_PORT': '54321',
        'CONTENT_LENGTH': '0',
    }
    def rec(t, c):
        pad = (-len(c)) & 7
        return struct.pack('!BBHHBx', 1, t, 1, len(c), pad) + c + b'\x00' * pad
    def enc(k, v):
        kb, vb = k.encode(), v.encode()
        el = lambda n: bytes([n]) if n < 128 else struct.pack('!I', n | 0x80000000)
        return el(len(kb)) + el(len(vb)) + kb + vb
    pb = b''.join(enc(k, v) for k, v in params.items())
    req = rec(1, struct.pack('!HB5x', 1, 0)) + rec(4, pb) + rec(4, b'') + rec(5, b'')
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(15.0)
    s.connect(sock_path)
    s.sendall(req)
    stdout, stderr = b'', b''
    got_end, app_st, proto_st = False, -1, -1
    while True:
        hdr = b''
        while len(hdr) < 8:
            ch = s.recv(8 - len(hdr))
            if not ch: break
            hdr += ch
        if len(hdr) < 8: break
        _, rt, _, cl, pl = struct.unpack('!BBHHBx', hdr)
        body = b''
        while len(body) < cl + pl:
            ch = s.recv(cl + pl - len(body))
            if not ch: break
            body += ch
        if len(body) < cl + pl: break
        payload = body[:cl]
        if rt == 6: stdout += payload
        elif rt == 7: stderr += payload
        elif rt == 3:
            got_end = True
            if len(payload) >= 5:
                app_st, proto_st = struct.unpack('!IB', payload[:5])
            break
    s.close()
    head_raw, _, bdy = stdout.partition(b'\r\n\r\n')
    status = 200
    for ln in head_raw.decode('utf-8', 'replace').splitlines():
        if ln.lower().startswith('status:'):
            status = int(ln.split(':', 1)[1].strip().split()[0])
    return {
        'ok': got_end and app_st == 0 and proto_st == 0,
        'status': status,
        'body': bdy.decode('utf-8', 'replace').replace('\r\n', '\n'),
        'stderr': stderr.decode('utf-8', 'replace').strip(),
    }


def parse_phpt(path: Path) -> dict | None:
    try:
        raw = path.read_text(encoding='utf-8', errors='strict')
    except Exception:
        return None
    sections = {}
    cur = None
    buf = []
    for ln in raw.splitlines(keepends=True):
        m = re.match(r'^--([A-Z0-9_]+)--\s*$', ln)
        if m:
            if cur is not None:
                sections[cur] = ''.join(buf)
            cur = m.group(1)
            buf = []
        else:
            if cur is not None:
                buf.append(ln)
    if cur is not None:
        sections[cur] = ''.join(buf)
    if 'FILE' not in sections:
        return None
    # Skip tests requiring CLI-only sections or custom INI/HTTP/STDIN/ARGS/ENV/EXTENSIONS
    disallowed = {
        'INI', 'ARGS', 'POST', 'POST_RAW', 'PUT', 'GET', 'COOKIE', 'STDIN', 'ENV',
        'EXTENSIONS', 'PHPDBG', 'CONFLICTS', 'CGI', 'EXPECTHEADERS', 'FILEEOF', 'FILE_EXTERNAL',
        'REDIRECTTEST', 'CAPTURE_STDIO', 'XFAIL', 'XLEAK',
    }
    if any(k in sections for k in disallowed):
        return None
    if not any(k in sections for k in ('EXPECT', 'EXPECTF', 'EXPECTREGEX')):
        return None
    body = sections['FILE']
    # Skip tests that inspect CLI argv/STDIN/STDOUT/sapi or use exit/die with non-zero or sleep/proc_open
    for bad in ('STDIN', 'STDOUT', 'STDERR', '$argv', '$argc', 'php_sapi_name', 'PHP_SAPI',
                'proc_open', 'shell_exec', 'exec(', 'system(', 'passthru', 'pcntl_', 'sleep(',
                'usleep(', 'header(', 'setcookie', 'http_response_code', '__FILE__', '__DIR__'):
        if bad in body:
            return None
    return sections


def expectf_to_regex(pattern: str) -> str:
    # Standard run-tests.php %... placeholders
    tokens = [
        ('%e', re.escape(os.sep)),
        ('%s', r'[^\r\n]+'),
        ('%S', r'[^\r\n]*'),
        ('%a', r'.+'),
        ('%A', r'.*'),
        ('%w', r'\s*'),
        ('%i', r'[+-]?\d+'),
        ('%d', r'\d+'),
        ('%x', r'[0-9a-fA-F]+'),
        ('%f', r'[+-]?\.?\d+\.?\d*(?:[Ee][+-]?\d+)?'),
        ('%c', r'.'),
        ('%%', r'%'),
    ]
    out = []
    i = 0
    n = len(pattern)
    while i < n:
        if pattern[i] == '%' and i + 1 < n:
            tok = pattern[i:i+2]
            matched = False
            for k, rep in tokens:
                if tok == k:
                    out.append(rep)
                    i += 2
                    matched = True
                    break
            if matched:
                continue
        out.append(re.escape(pattern[i]))
        i += 1
    return '^' + ''.join(out) + '$'


def matches_expect(sections: dict, actual: str) -> bool:
    act = actual.strip()
    if 'EXPECT' in sections:
        return act == sections['EXPECT'].replace('\r\n', '\n').strip()
    if 'EXPECTF' in sections:
        exp = sections['EXPECTF'].replace('\r\n', '\n').strip()
        rx = expectf_to_regex(exp)
        return re.match(rx, act, re.S) is not None
    if 'EXPECTREGEX' in sections:
        exp = sections['EXPECTREGEX'].replace('\r\n', '\n').strip()
        return re.match('^' + exp + '$', act, re.S) is not None
    return False


def start_fpm(fpm_bin: str, ini: Path, conf: Path, sock: Path, extra_env: dict | None = None):
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    proc = subprocess.Popen([fpm_bin, '-n', '-c', str(ini), '-y', str(conf), '-F'],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    deadline = time.time() + 12.0
    while time.time() < deadline:
        if sock.exists():
            return proc
        if proc.poll() is not None:
            _, err = proc.communicate()
            raise RuntimeError(f'FPM died: {err.decode("utf-8", "replace")}')
        time.sleep(0.05)
    proc.terminate()
    raise RuntimeError(f'FPM timeout: {sock}')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--php-src', default='/opt/pab-lab/src/php-8.4-base')
    ap.add_argument('--stock-fpm', default='/opt/pab-lab/php84-stock/sbin/php-fpm')
    ap.add_argument('--snap-fpm', default='/opt/pab-lab/php84-v5-snap/sbin/php-fpm')
    ap.add_argument('--asan', action='store_true')
    ap.add_argument('--per-suite', type=int, default=20)
    args = ap.parse_args()

    suites = [
        'tests/lang',
        'tests/classes',
        'tests/basic',
        'ext/json/tests',
        'ext/date/tests',
        'ext/pcre/tests',
        'ext/spl/tests',
        'ext/standard/tests/array',
        'ext/standard/tests/strings',
        'ext/dom/tests',
    ]

    td = Path(tempfile.mkdtemp(prefix='ck26_diff_phpt_'))
    os.chmod(td, 0o777)
    try:
        boot = td / 'boot.php'
        boot.write_text("""<?php
function ck26_snap_sentinel_fn(): string { return 'CK26_SENTINEL_INTACT'; }
$GLOBALS['__ck26_arr'] = ['a' => 1, 'b' => [2, 3]];
""")
        sentinel = td / 'sentinel.php'
        sentinel.write_text("<?php echo (function_exists('ck26_snap_sentinel_fn') ? ck26_snap_sentinel_fn() : 'MISSING') . ':' . ($GLOBALS['__ck26_arr']['b'][1] ?? 0);\n")

        s_sock, n_sock = td / 'stock.sock', td / 'snap.sock'
        s_ini, n_ini = td / 'stock.ini', td / 'snap.ini'
        s_conf, n_conf = td / 'stock.conf', td / 'snap.conf'

        common_ini = (
            'zend_extension=opcache.so\nopcache.enable=1\nopcache.memory_consumption=128\n'
            'display_errors=1\nerror_reporting=E_ALL\nhtml_errors=0\nlog_errors=0\n'
            'date.timezone=UTC\n'
        )
        s_ini.write_text(common_ini)
        n_ini.write_text(common_ini + f'opcache.autobind=1\nopcache.snapshot_boot={boot}\n')
        s_conf.write_text(f'[global]\npid={td}/s.pid\nerror_log={td}/s.log\ndaemonize=no\n[www]\n{pool_user_lines()}listen={s_sock}\npm=static\npm.max_children=1\nclear_env=no\n')
        n_conf.write_text(f'[global]\npid={td}/n.pid\nerror_log={td}/n.log\ndaemonize=no\n[www]\n{pool_user_lines()}listen={n_sock}\npm=static\npm.max_children=1\nclear_env=no\n')

        extra_env = None
        if args.asan:
            extra_env = {
                'USE_ZEND_ALLOC': '1',
                'ASAN_OPTIONS': 'detect_leaks=0:halt_on_error=1:abort_on_error=1',
                'UBSAN_OPTIONS': 'print_stacktrace=1:halt_on_error=1',
            }

        p_stock = start_fpm(args.stock_fpm, s_ini, s_conf, s_sock)
        p_snap = start_fpm(args.snap_fpm, n_ini, n_conf, n_sock, extra_env)

        # Verify snapshot captured cleanly first!
        r0 = fcgi_call(str(n_sock), str(sentinel), '/sentinel.php', str(td))
        assert r0['ok'] and r0['body'].strip() == 'CK26_SENTINEL_INTACT:3', f'Snapshot boot failed: {r0}'

        src = Path(args.php_src)
        total_pass = 0
        total_skip = 0
        failures = []

        for suite in suites:
            sdir = src / suite
            if not sdir.exists():
                continue
            suite_pass = 0
            for phpt in sorted(sdir.glob('*.phpt')):
                if suite_pass >= args.per_suite:
                    break
                sec = parse_phpt(phpt)
                if not sec:
                    continue

                # Evaluate --SKIPIF-- via Stock FPM if present
                if 'SKIPIF' in sec:
                    sk = td / 'skipif.php'
                    sk.write_text(sec['SKIPIF'])
                    rsk = fcgi_call(str(s_sock), str(sk), '/skipif.php', str(td))
                    if rsk['body'].lstrip().lower().startswith('skip'):
                        total_skip += 1
                        continue

                # Write test script with unique filename so OPcache doesn't alias across tests
                fname = f't_{total_pass}_{phpt.stem}.php'
                tfile = td / fname
                tfile.write_text(sec['FILE'])

                rs = fcgi_call(str(s_sock), str(tfile), f'/{fname}', str(td))
                if 'CLEAN' in sec:
                    cl = td / 'clean.php'
                    cl.write_text(sec['CLEAN'])
                    fcgi_call(str(s_sock), str(cl), '/clean.php', str(td))
                # Only include tests that actually pass --EXPECT-- on Stock FPM itself
                if not rs['ok'] or not matches_expect(sec, rs['body']):
                    total_skip += 1
                    continue

                rn = fcgi_call(str(n_sock), str(tfile), f'/{fname}', str(td))

                # Run --CLEAN-- again after Snapshot run
                if 'CLEAN' in sec:
                    cl = td / 'clean.php'
                    cl.write_text(sec['CLEAN'])
                    fcgi_call(str(s_sock), str(cl), '/clean.php', str(td))

                ok_expect = matches_expect(sec, rn['body'])
                is_rng = any(k in sec['FILE'] for k in ('shuffle(', 'rand(', 'mt_rand(', 'random_int(', 'array_rand('))
                ok_diff = (rn['ok'] and rn['status'] == rs['status'] and rn['stderr'] == rs['stderr']
                           and (is_rng or rn['body'] == rs['body']))
                if not ok_expect or not ok_diff:
                    failures.append((str(phpt.relative_to(src)), rs['body'][:120], rn['body'][:120], rn['stderr'][:120]))
                    print(f'  [FAIL] {phpt.relative_to(src)}: stock={rs["body"][:80]!r} snap={rn["body"][:80]!r}', flush=True)
                else:
                    suite_pass += 1
                    total_pass += 1

                if total_pass % 25 == 0:
                    rsen = fcgi_call(str(n_sock), str(sentinel), '/sentinel.php', str(td))
                    assert rsen['ok'] and rsen['body'].strip() == 'CK26_SENTINEL_INTACT:3', f'Sentinel corrupted after {total_pass}: {rsen}'

            print(f'  [{suite:28s}] {suite_pass:2d}/{args.per_suite} STRICT DIFF+EXPECT PASS', flush=True)

        # Final sentinel verification
        rsen = fcgi_call(str(n_sock), str(sentinel), '/sentinel.php', str(td))
        assert rsen['ok'] and rsen['body'].strip() == 'CK26_SENTINEL_INTACT:3', f'Final sentinel corrupted: {rsen}'

        p_stock.terminate(); p_stock.communicate(timeout=5)
        p_snap.terminate(); _, snap_err = p_snap.communicate(timeout=5)
        san_err = snap_err.decode('utf-8', 'replace')
        assert 'AddressSanitizer' not in san_err and 'UndefinedBehaviorSanitizer' not in san_err, f'Sanitizer error:\n{san_err}'

        print(f'\nDIFFERENTIAL PHPT RESULT: {total_pass} STRICT PASS (Stock==Snapshot AND --EXPECT*-- matched), {total_skip} skipped, {len(failures)} failures!')
        if failures:
            raise SystemExit(1)
    finally:
        shutil.rmtree(td, ignore_errors=True)


if __name__ == '__main__':
    main()
