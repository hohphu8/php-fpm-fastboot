#!/usr/bin/env python3
"""CK27 Native Memory & FD Leak Soak Audit (2,500 requests in 1 Snapshot+AutoBind worker).

Exercises on EVERY request:
  - A06 object handle reuse (unsets snapshot object -> reuses exact handle with PDO('sqlite::memory:'),
    DOMDocument, WeakMap, Fiber, circular-ref __destruct object)
  - Native resources: fopen(real file) + fopen('php://temp') + tmpfile() + curl_init() + fopen() inside __destruct()
  - Auto-Bind COW-pinned array guards
Measures exact worker /proc/<pid>/status (VmRSS, RssAnon, VmData) and /proc/<pid>/fd count at
req 500, 1000, 1500, 2000, 2500 and writes JSON telemetry. Fails if FD grows > 0 OR RssAnon grows > budget.
"""
import argparse
import json
import os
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
        'HTTP_HOST': 'soak.test',
        'SERVER_NAME': 'soak.test',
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
    _, _, bdy = stdout.partition(b'\r\n\r\n')
    return got_end and app_st == 0 and proto_st == 0 and stderr.strip() == b'', bdy.decode('utf-8', 'replace').strip(), stderr.decode('utf-8', 'replace').strip()


def read_proc_metrics(pid: int) -> dict:
    st = Path(f'/proc/{pid}/status').read_text()
    m = {}
    for ln in st.splitlines():
        for k in ('VmRSS:', 'RssAnon:', 'VmData:'):
            if ln.startswith(k):
                m[k[:-1]] = int(ln.split()[1])
    m['fds'] = len(list(Path(f'/proc/{pid}/fd').iterdir()))
    return m


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--fpm', default='/opt/pab-lab/php84-v5-snap/sbin/php-fpm')
    ap.add_argument('--requests', type=int, default=2500)
    ap.add_argument('--rss-budget-kib', type=int, default=512)
    ap.add_argument('--json-out', default='')
    args = ap.parse_args()

    td = Path(tempfile.mkdtemp(prefix='ck27_soak_'))
    os.chmod(td, 0o777)
    try:
        (td / 'lib').mkdir()
        (td / 'lib' / 'SoakCls.php').write_text("<?php class SoakCls { public const V = 42; }\n")
        sample = td / 'sample.txt'
        sample.write_text('soak payload\n')

        boot = td / 'boot.php'
        boot.write_text(f"""<?php
class SnapVictim {{ public string $name = 'v'; }}
class SoakLoader {{
    public string $dir = '{td}/lib';
    public array $map = ['SoakCls' => '{td}/lib/SoakCls.php'];
    public function load(string $c): void {{
        if (isset($this->map[$c])) {{ require $this->map[$c]; }}
    }}
}}
class LeakGuard {{
    public ?self $cycle = null;
    public function __destruct() {{
        $GLOBALS['dtor_fd'] = fopen('{sample}', 'r');
    }}
}}
$GLOBALS['v1'] = new SnapVictim();
$GLOBALS['v2'] = new SnapVictim();
$GLOBALS['v3'] = new SnapVictim();
$GLOBALS['v_ids'] = [spl_object_id($GLOBALS['v1']), spl_object_id($GLOBALS['v2']), spl_object_id($GLOBALS['v3'])];
$GLOBALS['loader'] = new SoakLoader();
""")
        idx = td / 'index.php'
        idx.write_text(f"""<?php
$v_ids = $GLOBALS['v_ids'];
unset($GLOBALS['v1'], $GLOBALS['v2'], $GLOBALS['v3']);

$pdo = new PDO('sqlite::memory:');
$pdo->exec('CREATE TABLE t (x TEXT); INSERT INTO t VALUES ("hello");');
$val = $pdo->query('SELECT x FROM t')->fetchColumn();
$reused = in_array(spl_object_id($pdo), $v_ids, true) ? 'Y' : 'N';

$dom = new DOMDocument();
$dom->loadXML('<a b="1"><c>' . str_repeat('x', 512) . '</c></a>');

$lg = new LeakGuard();
$lg->cycle = $lg;

$wm = new WeakMap();
$k = new stdClass();
$wm[$k] = str_repeat('z', 256);

$f = new Fiber(fn() => Fiber::suspend('ok'));
$fv = $f->start();

$fp1 = fopen('{sample}', 'r');
$fp2 = fopen('php://temp', 'r+');
fwrite($fp2, str_repeat('m', 1024));
$tf = tmpfile();
fwrite($tf, 'tmp');
$ch = curl_init();

spl_autoload_register([$GLOBALS['loader'], 'load']);
$cv = SoakCls::V;

$GLOBALS['hold'] = [$pdo, $dom, $lg, $wm, $k, $f, $fp1, $fp2, $tf, $ch];
echo getmypid() . ':' . $reused . ':' . $val . ':' . $fv . ':' . $cv;
""")
        old_ts = time.time() - 10
        for p in td.rglob('*.php'):
            os.utime(p, (old_ts, old_ts))

        sock = td / 'soak.sock'
        ini = td / 'soak.ini'
        conf = td / 'soak.conf'
        snap_stat = td / 'soak.snap.stat'
        ab_stat = td / 'soak.ab.stat'
        ini.write_text(
            'zend_extension=opcache.so\nopcache.enable=1\nopcache.memory_consumption=64\n'
            f'opcache.autobind=1\nopcache.snapshot_boot={boot}\n'
        )
        conf.write_text(
            f'[global]\npid={td}/soak.pid\nerror_log={td}/soak.log\ndaemonize=no\n'
            f'[www]\n{pool_user_lines()}listen={sock}\npm=static\npm.max_children=1\nclear_env=no\n'
        )
        env = os.environ.copy()
        env['PAB_SNAPSHOT_STAT'] = str(snap_stat)
        env['OPCACHE_AUTOBIND_STAT'] = str(ab_stat)
        proc = subprocess.Popen([args.fpm, '-n', '-c', str(ini), '-y', str(conf), '-F'],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        deadline = time.time() + 10.0
        while time.time() < deadline and not sock.exists():
            time.sleep(0.05)
        assert sock.exists(), 'FPM failed to start'

        worker_pid = None
        checkpoints = {}
        print(f'=== CK27 Native Memory & FD Leak Soak ({args.requests} reqs, 1 worker, A06 handle reuse + dtor fopen + PDO/DOM/Fiber/streams/curl) ===', flush=True)
        for i in range(1, args.requests + 1):
            ok, body, err = fcgi_call(str(sock), str(idx), '/index.php', str(td))
            assert ok, f'Req {i} failed: body={body!r} err={err!r}'
            parts = body.split(':')
            assert len(parts) == 5 and parts[1] == 'Y' and parts[2] == 'hello' and parts[3] == 'ok' and parts[4] == '42', f'Unexpected body req {i}: {body!r}'
            pid = int(parts[0])
            if worker_pid is None:
                worker_pid = pid
            else:
                assert pid == worker_pid, f'Worker respawned! {worker_pid} -> {pid}'
            if i in (500, 1000, 1500, 2000, args.requests):
                m = read_proc_metrics(worker_pid)
                checkpoints[i] = m
                print(f"  req {i:4d}: VmRSS={m['VmRSS']:6d} KiB | RssAnon={m['RssAnon']:6d} KiB | VmData={m['VmData']:6d} KiB | FDs={m['fds']}", flush=True)

        proc.send_signal(signal.SIGQUIT)
        time.sleep(0.05)
        try:
            ws = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            ws.settimeout(1.0)
            ws.connect(str(sock))
            ws.close()
        except Exception:
            pass
        _, proc_err = proc.communicate(timeout=10)
        err_combined = proc_err.decode('utf-8', 'replace')
        soak_log = td / 'soak.log'
        if soak_log.exists():
            err_combined += '\n' + soak_log.read_text(errors='replace')
        for marker in ('AddressSanitizer', 'UndefinedBehaviorSanitizer', 'runtime error:', 'Fatal: snapshot'):
            assert marker not in err_combined, f'Soak sanitizer/fatal error ({marker}):\n{err_combined[-1500:]}'

        m500 = checkpoints[500]
        mend = checkpoints[args.requests]
        fd_delta = mend['fds'] - m500['fds']
        rss_delta = mend['RssAnon'] - m500['RssAnon']
        per_req = (rss_delta * 1024.0) / max(1, args.requests - 500)
        snap_txt = snap_stat.read_text().strip() if snap_stat.exists() else ''
        ab_txt = ab_stat.read_text().strip() if ab_stat.exists() else ''
        print(f'\nSOAK DELTA (req 500 -> {args.requests}): FD delta = {fd_delta:+d}, RssAnon delta = {rss_delta:+d} KiB ({per_req:+.1f} B/req; budget <= {args.rss_budget_kib} KiB)')
        print(f'  telemetry: snap=({snap_txt}) | autobind=({ab_txt})')

        if args.json_out:
            Path(args.json_out).write_text(json.dumps({
                'requests': args.requests,
                'worker_pid': worker_pid,
                'checkpoints': checkpoints,
                'fd_delta': fd_delta,
                'rss_anon_delta_kib': rss_delta,
                'rss_budget_kib': args.rss_budget_kib,
                'bytes_per_req': round(per_req, 2),
                'snap_stat': snap_txt,
                'autobind_stat': ab_txt,
            }, indent=2))

        assert fd_delta == 0, f'FD LEAK DETECTED: {fd_delta:+d}!'
        assert rss_delta <= args.rss_budget_kib, f'NATIVE HEAP LEAK DETECTED: {rss_delta:+d} KiB > {args.rss_budget_kib} KiB!'
        print(f'CK27 NATIVE LEAK & FD SOAK: PASS (FD delta={fd_delta:+d}, RssAnon delta={rss_delta:+d} KiB <= {args.rss_budget_kib} KiB budget)!')
    finally:
        shutil.rmtree(td, ignore_errors=True)


if __name__ == '__main__':
    main()
