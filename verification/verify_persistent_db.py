#!/usr/bin/env python3
"""Comprehensive Safe Persistent MySQL/MariaDB Verification Suite (PDO + mysqli).

Tests real multi-request PHP-FPM worker reuse against MariaDB/MySQL for both:
  - pdo_mysql.persistent_reset = 1
  - mysqli.persistent_reset = 1

Verified invariants (12 gates total, 6 PDO + 6 mysqli):
  1. user_var:    @session_var written in req 1 is wiped (NULL) in req 2 on the SAME CONNECTION_ID()
  2. temp_table:  CREATE TEMPORARY TABLE in req 1 does not exist in req 2 on the SAME CONNECTION_ID()
  3. sql_mode:    SET SESSION sql_mode override in req 1 resets to default in req 2 on the SAME CONNECTION_ID()
  4. uncommitted: BEGIN + INSERT without COMMIT in req 1 is rolled back in req 2 on the SAME CONNECTION_ID()
  5. unread:      unbuffered query left partially read in req 1 does not trigger 'Commands out of sync' in req 2
  6. kill_reconn: server-side KILL <conn_id> between req 1 and req 2 triggers transparent reconnect (new CONNECTION_ID())

Configuration via environment variables (or CLI flags):
  FASTBOOT_DB_HOST (default 127.0.0.1)
  FASTBOOT_DB_PORT (default 3306)
  FASTBOOT_DB_USER (default root)
  FASTBOOT_DB_PASS (default root)
  FASTBOOT_DB_NAME (default fastboot_test)
"""
import argparse
import json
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
    path, _, qs = uri.partition('?')
    params = {
        'SCRIPT_FILENAME': script_filename,
        'SCRIPT_NAME': path,
        'DOCUMENT_ROOT': docroot,
        'REQUEST_METHOD': 'GET',
        'REQUEST_URI': uri,
        'QUERY_STRING': qs,
        'SERVER_PROTOCOL': 'HTTP/1.1',
        'GATEWAY_INTERFACE': 'CGI/1.1',
        'HTTP_HOST': 'persist-db.test',
        'SERVER_NAME': 'persist-db.test',
        'SERVER_PORT': '80',
        'REMOTE_ADDR': '127.0.0.1',
        'REMOTE_PORT': '55555',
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
        'body': bdy.decode('utf-8', 'replace').strip(),
        'stderr': stderr.decode('utf-8', 'replace').strip(),
    }


def start_fpm(fpm_bin: str, ini: Path, conf: Path, sock: Path, extra_env: dict):
    env = os.environ.copy()
    env.update(extra_env)
    p = subprocess.Popen([fpm_bin, '-n', '-c', str(ini), '-y', str(conf), '-F'],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    deadline = time.time() + 12.0
    while time.time() < deadline:
        if sock.exists():
            return p
        if p.poll() is not None:
            _, e = p.communicate()
            raise RuntimeError(f'FPM died early: {e.decode("utf-8", "replace")}')
        time.sleep(0.05)
    p.terminate()
    raise RuntimeError('FPM timeout')


def stop_and_audit_fpm(proc, errlog: Path):
    proc.terminate()
    try:
        _, err = proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        _, err = proc.communicate()
    combined = err.decode('utf-8', 'replace') + '\n' + (errlog.read_text(errors='replace') if errlog.exists() else '')
    for marker in ('AddressSanitizer', 'UndefinedBehaviorSanitizer', 'runtime error:', 'LeakSanitizer', 'Fatal: snapshot'):
        assert marker not in combined, f'Sanitizer/fatal error ({marker}):\n{combined[-1500:]}'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--fpm', default='/opt/pab-lab/php84-v5-snap/sbin/php-fpm')
    ap.add_argument('--asan', action='store_true')
    ap.add_argument('--snapshot', action='store_true', help='Also enable opcache.snapshot_boot during persistent DB tests')
    ap.add_argument('--db-host', default=os.environ.get('FASTBOOT_DB_HOST', '127.0.0.1'))
    ap.add_argument('--db-port', type=int, default=int(os.environ.get('FASTBOOT_DB_PORT', '3306')))
    ap.add_argument('--db-user', default=os.environ.get('FASTBOOT_DB_USER', 'root'))
    ap.add_argument('--db-pass', default=os.environ.get('FASTBOOT_DB_PASS', 'root'))
    ap.add_argument('--db-name', default=os.environ.get('FASTBOOT_DB_NAME', 'fastboot_test'))
    ap.add_argument('--json-out', default='')
    args = ap.parse_args()

    td = Path(tempfile.mkdtemp(prefix='fb_pdb_'))
    os.chmod(td, 0o777)
    try:
        # Helper PHP script for PDO tests
        pdo_script = td / 'test_pdo.php'
        pdo_script.write_text("""<?php
$host = getenv('FASTBOOT_DB_HOST');
$port = (int)getenv('FASTBOOT_DB_PORT');
$user = getenv('FASTBOOT_DB_USER');
$pass = getenv('FASTBOOT_DB_PASS');
$db   = getenv('FASTBOOT_DB_NAME');
$act  = $_GET['act'] ?? 'ping';

function open_pdo($host, $port, $user, $pass, $db, $unbuf = false): PDO {
    $opts = [
        PDO::ATTR_PERSISTENT => true,
        PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
    ];
    if ($unbuf) {
        $opts[PDO::MYSQL_ATTR_USE_BUFFERED_QUERY] = false;
    }
    return new PDO("mysql:host=$host;port=$port;dbname=$db;charset=utf8mb4", $user, $pass, $opts);
}

if ($act === 'setup') {
    $p = open_pdo($host, $port, $user, $pass, $db);
    $p->exec('CREATE TABLE IF NOT EXISTS fb_pdb_tx (id INT PRIMARY KEY, val VARCHAR(64)) ENGINE=InnoDB');
    $p->exec('DELETE FROM fb_pdb_tx');
    echo 'SETUP_OK:' . $p->query('SELECT CONNECTION_ID()')->fetchColumn();
} elseif ($act === 'kill') {
    $cid = (int)($_GET['cid'] ?? 0);
    // Non-persistent admin connection kills the persistent worker connection
    $adm = new PDO("mysql:host=$host;port=$port;dbname=$db", $user, $pass, [PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION]);
    try { $adm->exec("KILL $cid"); } catch (Throwable $e) {}
    echo 'KILLED:' . $cid;
} elseif ($act === 'set_var') {
    $p = open_pdo($host, $port, $user, $pass, $db);
    $cid = $p->query('SELECT CONNECTION_ID()')->fetchColumn();
    $p->exec("SET @fb_secret = 'LEAKED_PDO'");
    echo "SET:$cid:" . $p->query('SELECT @fb_secret')->fetchColumn();
} elseif ($act === 'get_var') {
    $p = open_pdo($host, $port, $user, $pass, $db);
    $cid = $p->query('SELECT CONNECTION_ID()')->fetchColumn();
    $v = $p->query('SELECT @fb_secret')->fetchColumn();
    echo "GET:$cid:" . ($v === null || $v === false ? 'NULL' : $v);
} elseif ($act === 'create_tmp') {
    $p = open_pdo($host, $port, $user, $pass, $db);
    $cid = $p->query('SELECT CONNECTION_ID()')->fetchColumn();
    $p->exec('CREATE TEMPORARY TABLE fb_tmp_pdo (x INT)');
    $p->exec('INSERT INTO fb_tmp_pdo VALUES (77)');
    echo "TMP:$cid:" . $p->query('SELECT x FROM fb_tmp_pdo')->fetchColumn();
} elseif ($act === 'check_tmp') {
    $p = open_pdo($host, $port, $user, $pass, $db);
    $cid = $p->query('SELECT CONNECTION_ID()')->fetchColumn();
    try {
        $p->query('SELECT x FROM fb_tmp_pdo');
        echo "TMP_LEAKED:$cid";
    } catch (PDOException $e) {
        echo "TMP_GONE:$cid";
    }
} elseif ($act === 'set_mode') {
    $p = open_pdo($host, $port, $user, $pass, $db);
    $cid = $p->query('SELECT CONNECTION_ID()')->fetchColumn();
    $def = $p->query('SELECT @@SESSION.sql_mode')->fetchColumn();
    $p->exec("SET SESSION sql_mode = 'ANSI_QUOTES'");
    echo "MODE_SET:$cid:$def";
} elseif ($act === 'get_mode') {
    $p = open_pdo($host, $port, $user, $pass, $db);
    $cid = $p->query('SELECT CONNECTION_ID()')->fetchColumn();
    $cur = $p->query('SELECT @@SESSION.sql_mode')->fetchColumn();
    echo "MODE_GET:$cid:$cur";
} elseif ($act === 'dirty_tx') {
    $p = open_pdo($host, $port, $user, $pass, $db);
    $cid = $p->query('SELECT CONNECTION_ID()')->fetchColumn();
    $p->beginTransaction();
    $p->exec("INSERT INTO fb_pdb_tx VALUES (1, 'uncommitted_pdo')");
    // Intentionally leave transaction open at request end!
    echo "TX_OPEN:$cid";
} elseif ($act === 'check_tx') {
    $p = open_pdo($host, $port, $user, $pass, $db);
    $cid = $p->query('SELECT CONNECTION_ID()')->fetchColumn();
    $cnt = $p->query('SELECT COUNT(*) FROM fb_pdb_tx')->fetchColumn();
    $in_tx = $p->inTransaction() ? '1' : '0';
    echo "TX_CHK:$cid:cnt=$cnt:intx=$in_tx";
} elseif ($act === 'dirty_unread') {
    $p = open_pdo($host, $port, $user, $pass, $db, true);
    $cid = $p->query('SELECT CONNECTION_ID()')->fetchColumn();
    $stmt = $p->query('SELECT 1 UNION SELECT 2 UNION SELECT 3');
    $first = $stmt->fetchColumn();
    // Leave remaining rows unread at request shutdown!
    $GLOBALS['__keep_stmt'] = $stmt;
    echo "UNREAD:$cid:$first";
} elseif ($act === 'ping') {
    $p = open_pdo($host, $port, $user, $pass, $db);
    $cid = $p->query('SELECT CONNECTION_ID()')->fetchColumn();
    $v = $p->query('SELECT 42')->fetchColumn();
    echo "PING:$cid:$v";
} elseif ($act === 'cleanup') {
    $p = open_pdo($host, $port, $user, $pass, $db);
    $p->exec('DROP TABLE IF EXISTS fb_pdb_tx');
    echo 'CLEANUP_OK';
}
""")

        # Helper PHP script for mysqli tests
        m_script = td / 'test_mysqli.php'
        m_script.write_text("""<?php
mysqli_report(MYSQLI_REPORT_ERROR | MYSQLI_REPORT_STRICT);
$host = getenv('FASTBOOT_DB_HOST');
$port = (int)getenv('FASTBOOT_DB_PORT');
$user = getenv('FASTBOOT_DB_USER');
$pass = getenv('FASTBOOT_DB_PASS');
$db   = getenv('FASTBOOT_DB_NAME');
$act  = $_GET['act'] ?? 'ping';

function open_m($host, $port, $user, $pass, $db): mysqli {
    $m = mysqli_init();
    $m->real_connect('p:' . $host, $user, $pass, $db, $port);
    return $m;
}

if ($act === 'setup') {
    $m = open_m($host, $port, $user, $pass, $db);
    $m->query('CREATE TABLE IF NOT EXISTS fb_mdb_tx (id INT PRIMARY KEY, val VARCHAR(64)) ENGINE=InnoDB');
    $m->query('DELETE FROM fb_mdb_tx');
    echo 'SETUP_OK:' . $m->thread_id;
} elseif ($act === 'kill') {
    $cid = (int)($_GET['cid'] ?? 0);
    $adm = new mysqli($host, $user, $pass, $db, $port);
    try { $adm->query("KILL $cid"); } catch (Throwable $e) {}
    $adm->close();
    echo 'KILLED:' . $cid;
} elseif ($act === 'set_var') {
    $m = open_m($host, $port, $user, $pass, $db);
    $cid = $m->thread_id;
    $m->query("SET @fb_m_secret = 'LEAKED_MYSQLI'");
    $v = $m->query('SELECT @fb_m_secret')->fetch_row()[0];
    echo "SET:$cid:$v";
} elseif ($act === 'get_var') {
    $m = open_m($host, $port, $user, $pass, $db);
    $cid = $m->thread_id;
    $v = $m->query('SELECT @fb_m_secret')->fetch_row()[0];
    echo "GET:$cid:" . ($v === null ? 'NULL' : $v);
} elseif ($act === 'create_tmp') {
    $m = open_m($host, $port, $user, $pass, $db);
    $cid = $m->thread_id;
    $m->query('CREATE TEMPORARY TABLE fb_tmp_m (x INT)');
    $m->query('INSERT INTO fb_tmp_m VALUES (88)');
    echo "TMP:$cid:" . $m->query('SELECT x FROM fb_tmp_m')->fetch_row()[0];
} elseif ($act === 'check_tmp') {
    $m = open_m($host, $port, $user, $pass, $db);
    $cid = $m->thread_id;
    try {
        $m->query('SELECT x FROM fb_tmp_m');
        echo "TMP_LEAKED:$cid";
    } catch (mysqli_sql_exception $e) {
        echo "TMP_GONE:$cid";
    }
} elseif ($act === 'set_mode') {
    $m = open_m($host, $port, $user, $pass, $db);
    $cid = $m->thread_id;
    $def = $m->query('SELECT @@SESSION.sql_mode')->fetch_row()[0];
    $m->query("SET SESSION sql_mode = 'ANSI_QUOTES'");
    echo "MODE_SET:$cid:$def";
} elseif ($act === 'get_mode') {
    $m = open_m($host, $port, $user, $pass, $db);
    $cid = $m->thread_id;
    $cur = $m->query('SELECT @@SESSION.sql_mode')->fetch_row()[0];
    echo "MODE_GET:$cid:$cur";
} elseif ($act === 'dirty_tx') {
    $m = open_m($host, $port, $user, $pass, $db);
    $cid = $m->thread_id;
    $m->begin_transaction();
    $m->query("INSERT INTO fb_mdb_tx VALUES (1, 'uncommitted_mysqli')");
    echo "TX_OPEN:$cid";
} elseif ($act === 'check_tx') {
    $m = open_m($host, $port, $user, $pass, $db);
    $cid = $m->thread_id;
    $cnt = $m->query('SELECT COUNT(*) FROM fb_mdb_tx')->fetch_row()[0];
    echo "TX_CHK:$cid:cnt=$cnt";
} elseif ($act === 'dirty_unread') {
    $m = open_m($host, $port, $user, $pass, $db);
    $cid = $m->thread_id;
    $res = $m->query('SELECT 1 UNION SELECT 2 UNION SELECT 3', MYSQLI_USE_RESULT);
    $row = $res->fetch_row();
    // Intentionally leave unbuffered result unread at request shutdown!
    $GLOBALS['__keep_res'] = $res;
    echo "UNREAD:$cid:" . $row[0];
} elseif ($act === 'ping') {
    $m = open_m($host, $port, $user, $pass, $db);
    $cid = $m->thread_id;
    $v = $m->query('SELECT 99')->fetch_row()[0];
    echo "PING:$cid:$v";
} elseif ($act === 'cleanup') {
    $m = open_m($host, $port, $user, $pass, $db);
    $m->query('DROP TABLE IF EXISTS fb_mdb_tx');
    echo 'CLEANUP_OK';
}
""")

        boot = td / 'boot.php'
        boot.write_text("<?php $GLOBALS['__pdb_snap_ok'] = 1;\n")

        sock = td / 'pdb.sock'
        ini = td / 'pdb.ini'
        conf = td / 'pdb.conf'
        errlog = td / 'pdb.log'
        ini_txt = (
            'zend_extension=opcache.so\nopcache.enable=1\nopcache.memory_consumption=64\n'
            'opcache.autobind=1\npdo_mysql.persistent_reset=1\nmysqli.persistent_reset=1\n'
            'display_errors=1\nerror_reporting=E_ALL\n'
        )
        if args.snapshot:
            ini_txt += f'opcache.snapshot_boot={boot}\n'
        ini.write_text(ini_txt)
        conf.write_text(
            f'[global]\npid={td}/pdb.pid\nerror_log={errlog}\ndaemonize=no\n'
            f'[www]\n{pool_user_lines()}listen={sock}\npm=static\npm.max_children=1\n'
            f'clear_env=no\ncatch_workers_output=yes\ndecorate_workers_output=no\n'
        )
        env = {
            'FASTBOOT_DB_HOST': args.db_host,
            'FASTBOOT_DB_PORT': str(args.db_port),
            'FASTBOOT_DB_USER': args.db_user,
            'FASTBOOT_DB_PASS': args.db_pass,
            'FASTBOOT_DB_NAME': args.db_name,
        }
        if args.asan:
            env.update({
                'USE_ZEND_ALLOC': '1',
                'ASAN_OPTIONS': 'detect_leaks=0:halt_on_error=1:abort_on_error=1',
                'UBSAN_OPTIONS': 'print_stacktrace=1:halt_on_error=1',
            })

        proc = start_fpm(args.fpm, ini, conf, sock, env)
        results = {}

        def call(script: Path, act: str, extra: str = ''):
            uri = f'/{script.name}?act={act}{extra}'
            r = fcgi_call(str(sock), str(script), uri, str(td))
            assert r['ok'] and r['status'] == 200, f'Failed {script.name}?act={act}: {r}'
            return r['body']

        print(f'=== Persistent DB Reset Verification Suite (asan={args.asan}, snapshot={args.snapshot}) ===')
        for label, sc in [('pdo', pdo_script), ('mysqli', m_script)]:
            call(sc, 'setup')

            # 1. @user_var isolation on SAME CONNECTION_ID()
            r1 = call(sc, 'set_var')
            r2 = call(sc, 'get_var')
            cid1, cid2 = r1.split(':')[1], r2.split(':')[1]
            ok = (cid1 == cid2 and r2.endswith(':NULL'))
            results[f'{label}_user_var'] = ok
            print(f"  [{'PASS' if ok else 'FAIL'}] {label + '_user_var':22s} -> cid={cid1}->{cid2} r2={r2!r}")

            # 2. Temporary table isolation on SAME CONNECTION_ID()
            r1 = call(sc, 'create_tmp')
            r2 = call(sc, 'check_tmp')
            cid1, cid2 = r1.split(':')[1], r2.split(':')[1]
            ok = (cid1 == cid2 and r2.startswith('TMP_GONE:'))
            results[f'{label}_temp_table'] = ok
            print(f"  [{'PASS' if ok else 'FAIL'}] {label + '_temp_table':22s} -> cid={cid1}->{cid2} r2={r2!r}")

            # 3. sql_mode reset on SAME CONNECTION_ID()
            r1 = call(sc, 'set_mode')
            r2 = call(sc, 'get_mode')
            p1, p2 = r1.split(':', 2), r2.split(':', 2)
            ok = (p1[1] == p2[1] and p2[2] == p1[2] and p2[2] != 'ANSI_QUOTES')
            results[f'{label}_sql_mode'] = ok
            print(f"  [{'PASS' if ok else 'FAIL'}] {label + '_sql_mode':22s} -> cid={p1[1]}->{p2[1]} restored_default={p2[2] == p1[2]}")

            # 4. Uncommitted transaction rollback on SAME CONNECTION_ID()
            r1 = call(sc, 'dirty_tx')
            r2 = call(sc, 'check_tx')
            cid1, cid2 = r1.split(':')[1], r2.split(':')[1]
            ok = (cid1 == cid2 and 'cnt=0' in r2)
            results[f'{label}_uncommitted_tx'] = ok
            print(f"  [{'PASS' if ok else 'FAIL'}] {label + '_uncommitted_tx':22s} -> cid={cid1}->{cid2} r2={r2!r}")

            # 5. Dirty unbuffered unread result set discarded cleanly
            r1 = call(sc, 'dirty_unread')
            r2 = call(sc, 'ping')
            cid1, cid2 = r1.split(':')[1], r2.split(':')[1]
            ok = (r1.endswith(':1') and r2.startswith('PING:') and (r2.endswith(':42') or r2.endswith(':99')))
            results[f'{label}_unread_discard'] = ok
            print(f"  [{'PASS' if ok else 'FAIL'}] {label + '_unread_discard':22s} -> cid={cid1}->{cid2} r2={r2!r}")

            # 6. Server-side KILL -> transparent poll(fd, 0) reconnect with new CONNECTION_ID()
            r1 = call(sc, 'ping')
            cid1 = r1.split(':')[1]
            call(sc, 'kill', f'&cid={cid1}')
            time.sleep(0.1)
            r2 = call(sc, 'ping')
            cid2 = r2.split(':')[1]
            ok = (cid1 != cid2 and (r2.endswith(':42') or r2.endswith(':99')))
            results[f'{label}_kill_reconnect'] = ok
            print(f"  [{'PASS' if ok else 'FAIL'}] {label + '_kill_reconnect':22s} -> killed={cid1} reconnected={cid2} r2={r2!r}")

            call(sc, 'cleanup')

        stop_and_audit_fpm(proc, errlog)
        passed = sum(1 for v in results.values() if v)
        total = len(results)
        print(f'\nPERSISTENT DB GATE SUMMARY: {passed}/{total} PASSED (0 sanitizer/fatal errors)')
        if args.json_out:
            Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.json_out).write_text(json.dumps({
                'asan': args.asan,
                'snapshot': args.snapshot,
                'passed': passed,
                'total': total,
                'gates': results,
            }, indent=2))
        if passed != total:
            raise SystemExit(1)
    finally:
        shutil.rmtree(td, ignore_errors=True)


if __name__ == '__main__':
    main()
