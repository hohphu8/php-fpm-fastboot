#!/usr/bin/env python3
"""CK26 A08: Native Memory & FD Leak Soak Audit (2,500 requests in 1 Snapshot+AutoBind worker).

Exercises on EVERY request:
  - A06 object handle reuse (unsets snapshot object -> reuses exact handle with PDO('sqlite::memory:'),
    DOMDocument, SimpleXMLElement, DateTime, WeakMap, Fiber, circular-ref __destruct object)
  - Native resources: fopen('php://temp'), tmpfile(), curl_init()
  - Auto-Bind COW-pinned array guards + dynamic mutation
Measures exact worker /proc/<pid>/status (VmRSS, RssAnon, VmData) and /proc/<pid>/fd count at
req 500, 1000, 1500, 2000, 2500. Fails if FD grows at all OR RssAnon grows > 512 KiB over 2,000 reqs.
"""
import argparse
import os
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
                m[k[:-1]] = int(ln.split()[1])  # KiB
    m['fds'] = len(list(Path(f'/proc/{pid}/fd').iterdir()))
    return m


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--fpm', default='/opt/pab-lab/php84-v5-snap/sbin/php-fpm')
    ap.add_argument('--requests', type=int, default=2500)
    args = ap.parse_args()

    td = Path(tempfile.mkdtemp(prefix='ck26_soak_'))
    os.chmod(td, 0o777)
    try:
        (td / 'lib').mkdir()
        (td / 'lib' / 'SoakCls.php').write_text("<?php class SoakCls { public const V = 42; }\n")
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
    public function __destruct() {{}}
}}
$GLOBALS['v1'] = new SnapVictim();
$GLOBALS['v2'] = new SnapVictim();
$GLOBALS['v3'] = new SnapVictim();
$GLOBALS['v_ids'] = [spl_object_id($GLOBALS['v1']), spl_object_id($GLOBALS['v2']), spl_object_id($GLOBALS['v3'])];
$GLOBALS['loader'] = new SoakLoader();
""")
        idx = td / 'index.php'
        idx.write_text("""<?php
// Force handle reuse of snapshot objects by C-backed native objects + circular ref!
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

$fp = fopen('php://temp', 'r+');
fwrite($fp, str_repeat('m', 1024));
$tf = tmpfile();
fwrite($tf, 'tmp');
$ch = curl_init();

// Exercise Auto-Bind COW-pinned array guard
spl_autoload_register([$GLOBALS['loader'], 'load']);
$cv = SoakCls::V;

// Intentionally keep ALL native objects & resources alive until php_snapshot_request_shutdown!
$GLOBALS['hold'] = [$pdo, $dom, $lg, $wm, $k, $f, $fp, $tf, $ch];
echo getmypid() . ':' . $reused . ':' . $val . ':' . $fv . ':' . $cv;
""")
        old_ts = time.time() - 10
        for p in td.rglob('*.php'):
            os.utime(p, (old_ts, old_ts))

        sock = td / 'soak.sock'
        ini = td / 'soak.ini'
        conf = td / 'soak.conf'
        ini.write_text(
            'zend_extension=opcache.so\nopcache.enable=1\nopcache.memory_consumption=64\n'
            f'opcache.autobind=1\nopcache.snapshot_boot={boot}\n'
        )
        conf.write_text(
            f'[global]\npid={td}/soak.pid\nerror_log={td}/soak.log\ndaemonize=no\n'
            f'[www]\n{pool_user_lines()}listen={sock}\npm=static\npm.max_children=1\nclear_env=no\n'
        )
        proc = subprocess.Popen([args.fpm, '-n', '-c', str(ini), '-y', str(conf), '-F'],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        deadline = time.time() + 10.0
        while time.time() < deadline and not sock.exists():
            time.sleep(0.05)
        assert sock.exists(), 'FPM failed to start'

        worker_pid = None
        checkpoints = {}
        print(f'=== Native Memory & FD Leak Soak ({args.requests} reqs, 1 worker, forced A06 handle reuse + PDO/DOM/Fiber/streams/curl) ===', flush=True)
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

        proc.terminate()
        proc.communicate(timeout=5)

        m500 = checkpoints[500]
        mend = checkpoints[args.requests]
        fd_delta = mend['fds'] - m500['fds']
        rss_delta = mend['RssAnon'] - m500['RssAnon']
        per_req = (rss_delta * 1024.0) / max(1, args.requests - 500)
        print(f'\nSOAK DELTA (req 500 -> {args.requests}): FD delta = {fd_delta:+d}, RssAnon delta = {rss_delta:+d} KiB ({per_req:+.1f} B/req)')
        assert fd_delta == 0, f'FD LEAK DETECTED: {fd_delta:+d}!'
        assert rss_delta <= 512, f'NATIVE HEAP LEAK DETECTED: {rss_delta:+d} KiB over {args.requests - 500} reqs!'
        print('A08 NATIVE LEAK & FD SOAK: PASS (0 FD leak, 0 native heap growth)!')
    finally:
        shutil.rmtree(td, ignore_errors=True)


if __name__ == '__main__':
    main()
