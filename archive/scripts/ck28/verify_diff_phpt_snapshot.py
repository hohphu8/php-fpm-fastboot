#!/usr/bin/env python3
"""CK27 Differential Stock-vs-Snapshot PHPT Harness (with isolated fixture dirs, CLEAN on matching SAPI,
CLEAN verification, constant worker PID verification, restore telemetry, and JSON artifact export).
"""
import argparse
import json
import os
import re
import shutil
import signal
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
    # Exclude CLI-only and non-deterministic RNG tests explicitly at selection time (never exempt after running!)
    for bad in ('STDIN', 'STDOUT', 'STDERR', '$argv', '$argc', 'php_sapi_name', 'PHP_SAPI',
                'proc_open', 'shell_exec', 'exec(', 'system(', 'passthru', 'pcntl_', 'sleep(',
                'usleep(', 'header(', 'setcookie', 'http_response_code', '__FILE__', '__DIR__',
                'shuffle(', 'rand(', 'mt_rand(', 'random_int(', 'array_rand(', 'getInode(', 'fileinode('):
        if bad in body:
            return None
    return sections


def expectf_to_regex(pattern: str) -> str:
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
        return re.match(expectf_to_regex(exp), act, re.S) is not None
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
    ap.add_argument('--per-suite', type=int, default=25)
    ap.add_argument('--json-out', default='')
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

    td = Path(tempfile.mkdtemp(prefix='ck27_diff_phpt_'))
    os.chmod(td, 0o777)
    # Completely separate fixture directories for Stock and Snapshot so files never interfere!
    td_stock = td / 'stock_dir'
    td_snap = td / 'snap_dir'
    td_stock.mkdir(); os.chmod(td_stock, 0o777)
    td_snap.mkdir(); os.chmod(td_snap, 0o777)
    try:
        boot = td / 'boot.php'
        boot.write_text("""<?php
function ck27_snap_sentinel_fn(): string { return 'CK27_SENTINEL_INTACT'; }
$GLOBALS['__ck27_arr'] = ['a' => 1, 'b' => [2, 3]];
""")
        sentinel = td_snap / 'sentinel.php'
        sentinel.write_text("<?php echo getmypid() . ':' . (function_exists('ck27_snap_sentinel_fn') ? ck27_snap_sentinel_fn() : 'MISSING') . ':' . ($GLOBALS['__ck27_arr']['b'][1] ?? 0);\n")

        s_sock, n_sock = td / 'stock.sock', td / 'snap.sock'
        s_ini, n_ini = td / 'stock.ini', td / 'snap.ini'
        s_conf, n_conf = td / 'stock.conf', td / 'snap.conf'
        snap_stat = td / 'snap.stat'

        common_ini = (
            'zend_extension=opcache.so\nopcache.enable=1\nopcache.memory_consumption=128\n'
            'display_errors=1\nerror_reporting=E_ALL\nhtml_errors=0\nlog_errors=0\n'
            'date.timezone=UTC\n'
        )
        s_ini.write_text(common_ini)
        n_ini.write_text(common_ini + f'opcache.autobind=1\nopcache.snapshot_boot={boot}\n')
        s_conf.write_text(f'[global]\npid={td}/s.pid\nerror_log={td}/s.log\ndaemonize=no\n[www]\n{pool_user_lines()}listen={s_sock}\npm=static\npm.max_children=1\nclear_env=no\n')
        n_conf.write_text(f'[global]\npid={td}/n.pid\nerror_log={td}/n.log\ndaemonize=no\n[www]\n{pool_user_lines()}listen={n_sock}\npm=static\npm.max_children=1\nclear_env=no\n')

        extra_env = {'PAB_SNAPSHOT_STAT': str(snap_stat)}
        if args.asan:
            extra_env.update({
                'USE_ZEND_ALLOC': '1',
                'ASAN_OPTIONS': 'detect_leaks=0:halt_on_error=1:abort_on_error=1',
                'UBSAN_OPTIONS': 'print_stacktrace=1:halt_on_error=1',
            })

        p_stock = start_fpm(args.stock_fpm, s_ini, s_conf, s_sock)
        p_snap = start_fpm(args.snap_fpm, n_ini, n_conf, n_sock, extra_env)

        r0 = fcgi_call(str(n_sock), str(sentinel), '/sentinel.php', str(td_snap))
        assert r0['ok'] and ':CK27_SENTINEL_INTACT:3' in r0['body'], f'Snapshot boot failed: {r0}'
        worker_pid = int(r0['body'].strip().split(':')[0])

        src = Path(args.php_src)
        total_pass = 0
        skipif_skipped = 0
        stock_incompat_skipped = 0
        clean_runs = 0
        failures = []
        suite_counts = {}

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

                if 'SKIPIF' in sec:
                    sk = td_stock / 'skipif.php'
                    sk.write_text(sec['SKIPIF'])
                    rsk = fcgi_call(str(s_sock), str(sk), '/skipif.php', str(td_stock))
                    if rsk['body'].lstrip().lower().startswith('skip'):
                        skipif_skipped += 1
                        continue

                fname = f't_{total_pass}_{phpt.stem}.php'
                t_stock = td_stock / fname
                t_snap = td_snap / fname
                t_stock.write_text(sec['FILE'])
                t_snap.write_text(sec['FILE'])

                # Run on Stock FPM in its own directory, then CLEAN on Stock FPM and verify CLEAN ok!
                rs = fcgi_call(str(s_sock), str(t_stock), f'/{fname}', str(td_stock))
                if 'CLEAN' in sec:
                    cl_s = td_stock / 'clean.php'
                    cl_s.write_text(sec['CLEAN'])
                    rcs = fcgi_call(str(s_sock), str(cl_s), '/clean.php', str(td_stock))
                    assert rcs['ok'] and rcs['stderr'] == '', f'Stock CLEAN failed on {phpt.name}: {rcs}'

                if not rs['ok'] or not matches_expect(sec, rs['body']):
                    stock_incompat_skipped += 1
                    continue

                # Run on Snapshot FPM in its own directory, then CLEAN on SNAPSHOT FPM (n_sock!) and verify CLEAN ok!
                rn = fcgi_call(str(n_sock), str(t_snap), f'/{fname}', str(td_snap))
                if 'CLEAN' in sec:
                    cl_n = td_snap / 'clean.php'
                    cl_n.write_text(sec['CLEAN'])
                    rcn = fcgi_call(str(n_sock), str(cl_n), '/clean.php', str(td_snap))
                    assert rcn['ok'] and rcn['stderr'] == '', f'Snapshot CLEAN failed on {phpt.name}: {rcn}'
                    clean_runs += 1

                # Normalize isolated fixture dir path in error messages before strict byte-for-byte comparison
                s_norm = rs['body'].replace(str(td_stock), '<DIR>')
                n_norm = rn['body'].replace(str(td_snap), '<DIR>')
                ok_expect = matches_expect(sec, rn['body'])
                ok_diff = (rn['ok'] and rn['status'] == rs['status'] and n_norm == s_norm and rn['stderr'] == rs['stderr'])
                if not ok_expect or not ok_diff:
                    failures.append({'test': str(phpt.relative_to(src)), 'stock': s_norm[:160], 'snap': n_norm[:160], 'stderr': rn['stderr'][:160]})
                    print(f'  [FAIL] {phpt.relative_to(src)}: stock={s_norm[:80]!r} snap={n_norm[:80]!r}', flush=True)
                else:
                    suite_pass += 1
                    total_pass += 1

                if total_pass % 25 == 0:
                    rsen = fcgi_call(str(n_sock), str(sentinel), '/sentinel.php', str(td_snap))
                    assert rsen['ok'] and rsen['body'].strip() == f'{worker_pid}:CK27_SENTINEL_INTACT:3', f'Sentinel/PID drifted after {total_pass}: {rsen}'

            suite_counts[suite] = suite_pass
            print(f'  [{suite:28s}] {suite_pass:2d}/{args.per_suite} STRICT DIFF+EXPECT PASS', flush=True)

        # Dedicated CK28 --CLEAN-- differential PHPT fixtures (exercise Stock & Snapshot CLEAN on matching sockets!)
        clean_fixtures = [
            ('ck28_clean_file_unlink', {
                'FILE': "<?php file_put_contents('ck28_tmp_clean_1.txt', 'hello_clean'); echo file_get_contents('ck28_tmp_clean_1.txt');\n",
                'EXPECT': 'hello_clean',
                'CLEAN': "<?php if (is_file('ck28_tmp_clean_1.txt')) { unlink('ck28_tmp_clean_1.txt'); }\n",
                'ARTIFACT': 'ck28_tmp_clean_1.txt',
            }),
            ('ck28_clean_dir_cleanup', {
                'FILE': "<?php mkdir('ck28_tmp_dir_2'); file_put_contents('ck28_tmp_dir_2/a.dat', '42'); echo trim(file_get_contents('ck28_tmp_dir_2/a.dat'));\n",
                'EXPECT': '42',
                'CLEAN': "<?php @unlink('ck28_tmp_dir_2/a.dat'); @rmdir('ck28_tmp_dir_2');\n",
                'ARTIFACT': 'ck28_tmp_dir_2',
            }),
        ]
        clean_suite_pass = 0
        for cname, csec in clean_fixtures:
            cfname = f'{cname}.php'
            tf_s, tf_n = td_stock / cfname, td_snap / cfname
            tf_s.write_text(csec['FILE'])
            tf_n.write_text(csec['FILE'])
            rs = fcgi_call(str(s_sock), str(tf_s), f'/{cfname}', str(td_stock))
            cl_s = td_stock / 'clean.php'
            cl_s.write_text(csec['CLEAN'])
            rcs = fcgi_call(str(s_sock), str(cl_s), '/clean.php', str(td_stock))
            assert rcs['ok'] and rcs['stderr'] == '' and not (td_stock / csec['ARTIFACT']).exists(), f'Stock CLEAN failed on {cname}: {rcs}'

            rn = fcgi_call(str(n_sock), str(tf_n), f'/{cfname}', str(td_snap))
            cl_n = td_snap / 'clean.php'
            cl_n.write_text(csec['CLEAN'])
            rcn = fcgi_call(str(n_sock), str(cl_n), '/clean.php', str(td_snap))
            assert rcn['ok'] and rcn['stderr'] == '' and not (td_snap / csec['ARTIFACT']).exists(), f'Snapshot CLEAN failed on {cname}: {rcn}'
            clean_runs += 1

            ok_expect = matches_expect(csec, rn['body'])
            ok_diff = (rn['ok'] and rn['status'] == rs['status'] and rn['body'] == rs['body'] and rn['stderr'] == rs['stderr'])
            if not ok_expect or not ok_diff:
                failures.append({'test': cname, 'stock': rs['body'][:160], 'snap': rn['body'][:160], 'stderr': rn['stderr'][:160]})
            else:
                clean_suite_pass += 1
                total_pass += 1
        suite_counts['ck28/clean_fixtures'] = clean_suite_pass
        print(f'  [{"ck28/clean_fixtures":28s}] {clean_suite_pass:2d}/{len(clean_fixtures)} STRICT DIFF+EXPECT+CLEAN PASS', flush=True)
        assert clean_runs >= len(clean_fixtures), f'Expected clean_runs >= {len(clean_fixtures)}, got {clean_runs}'

        # Final sentinel + PID verification
        rsen = fcgi_call(str(n_sock), str(sentinel), '/sentinel.php', str(td_snap))
        assert rsen['ok'] and rsen['body'].strip() == f'{worker_pid}:CK27_SENTINEL_INTACT:3', f'Final sentinel/PID failed: {rsen}'

        p_stock.terminate(); p_stock.communicate(timeout=5)
        p_snap.terminate(); _, snap_err = p_snap.communicate(timeout=5)
        san_err = snap_err.decode('utf-8', 'replace')
        nlog = td / 'n.log'
        if nlog.exists():
            san_err += '\n' + nlog.read_text(errors='replace')
        for marker in ('AddressSanitizer', 'UndefinedBehaviorSanitizer', 'runtime error:', 'LeakSanitizer'):
            assert marker not in san_err, f'Sanitizer error ({marker}):\n{san_err[-1500:]}'

        snap_stat_txt = snap_stat.read_text().strip() if snap_stat.exists() else ''
        restores = 0
        for tok in snap_stat_txt.split():
            if tok.startswith('restores='):
                restores = int(tok.split('=')[1])
        # PAB_SNAPSHOT_STAT flushes every 64 restores (plus final sentinel above verified snapshot active on same worker_pid)
        min_flushed = (total_pass // 64) * 64
        assert restores >= min_flushed and 'active=1' in snap_stat_txt, f'Expected active=1 and restores >= {min_flushed}, got {restores} ({snap_stat_txt})!'

        print(f'\nDIFFERENTIAL PHPT RESULT: {total_pass} STRICT PASS (Stock==Snapshot AND --EXPECT*-- matched, 0 RNG exemptions), '
              f'skipif={skipif_skipped}, stock_incompat={stock_incompat_skipped}, clean_verified={clean_runs}, '
              f'failures={len(failures)}, worker_pid={worker_pid} (intact), snapshot_restores={restores}!')

        if args.json_out:
            Path(args.json_out).write_text(json.dumps({
                'asan': args.asan,
                'strict_pass': total_pass,
                'skipif_skipped': skipif_skipped,
                'stock_incompat_skipped': stock_incompat_skipped,
                'clean_verified_on_snapshot': clean_runs,
                'failures': failures,
                'worker_pid': worker_pid,
                'snapshot_restores': restores,
                'snapshot_stat': snap_stat_txt,
                'suites': suite_counts,
            }, indent=2))
        if failures:
            raise SystemExit(1)
    finally:
        shutil.rmtree(td, ignore_errors=True)


if __name__ == '__main__':
    main()
