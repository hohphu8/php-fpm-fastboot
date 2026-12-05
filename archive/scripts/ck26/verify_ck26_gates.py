#!/usr/bin/env python3
"""CK26 Comprehensive Correctness & Lifecycle Verification Suite (17 Gates).

Covers:
  - A02 (8 gates): env, superglobal, class static prop, func static var, helper fn,
                   dynamic call, runtime define()/defined(), chdir() cwd change
  - A03 (4 gates): dynamic 5-key mid-request mutation, 200-key mid mutation,
                   nested assoc value mutation, array containing IS_REFERENCE
  - A04 (1 gate):  autoloader mutating fallback search-path array on miss
  - POS (1 gate):  real Composer 2 ClassLoader MUST still achieve Auto-Bind hits > 0!
  - A05 (1 gate):  Snapshot declines capture when live resource exists in EG(regular_list)
  - A06 (2 gates): Snapshot object unset -> handle reused by __destruct() object & native C-backed object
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


def fcgi_call(sock_path: str, script_filename: str, uri: str, docroot: str, extra_params: dict | None = None):
    path, _, qs = uri.partition('?')
    params = {
        'SCRIPT_FILENAME': script_filename,
        'SCRIPT_NAME': path,
        'DOCUMENT_ROOT': docroot,
        'REQUEST_METHOD': 'GET',
        'REQUEST_URI': uri,
        'QUERY_STRING': qs,
        'SERVER_PROTOCOL': 'HTTP/1.1',
        'HTTP_HOST': 'ck26.test',
        'SERVER_NAME': 'ck26.test',
        'SERVER_PORT': '80',
        'REMOTE_ADDR': '127.0.0.1',
        'REMOTE_PORT': '55555',
        'CONTENT_LENGTH': '0',
    }
    if extra_params:
        params.update(extra_params)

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
        if len(body) < cl + pl:
            break
        payload = body[:cl]
        if rt == 6:
            stdout += payload
        elif rt == 7:
            stderr += payload
        elif rt == 3:
            got_end = True
            if len(payload) >= 5:
                app_st, proto_st = struct.unpack('!IB', payload[:5])
            break
    s.close()
    _, _, bdy = stdout.partition(b'\r\n\r\n')
    return {
        'ok': got_end and app_st == 0 and proto_st == 0,
        'body': bdy.decode('utf-8', 'replace').strip(),
        'stderr': stderr.decode('utf-8', 'replace').strip(),
    }


def start_fpm(fpm_bin: str, ini_path: Path, conf_path: Path, sock_path: Path, extra_env: dict | None = None):
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    proc = subprocess.Popen(
        [fpm_bin, '-n', '-c', str(ini_path), '-y', str(conf_path), '-F'],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    deadline = time.time() + 10.0
    while time.time() < deadline:
        if sock_path.exists():
            return proc
        if proc.poll() is not None:
            out, err = proc.communicate()
            raise RuntimeError(f'FPM died early: {err.decode("utf-8", "replace")}')
        time.sleep(0.05)
    proc.terminate()
    raise RuntimeError(f'FPM socket timeout: {sock_path}')


def stop_fpm(proc):
    proc.terminate()
    try:
        out, err = proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
    return err.decode('utf-8', 'replace')


def run_autobind_gates(stock_fpm: str, target_fpm: str, composer_classloader: str | None):
    td = Path(tempfile.mkdtemp(prefix='ck26_ab_'))
    os.chmod(td, 0o777)
    try:
        for d in ('v1', 'v2', 'psr4/Ck26Pure'):
            (td / d).mkdir(parents=True)
        (td / 'v1' / 'Target.php').write_text("<?php namespace Ck26; class Target { public const VER = 'V1'; }\n")
        (td / 'v2' / 'Target.php').write_text("<?php namespace Ck26; class Target { public const VER = 'V2'; }\n")
        (td / 'v1' / 'Dummy.php').write_text("<?php namespace Ck26; class Dummy { public const OK = 1; }\n")
        (td / 'v1' / 'Fallback.php').write_text("<?php namespace Ck26; class Fallback { public const VER = 'FB1'; }\n")
        (td / 'v2' / 'Fallback.php').write_text("<?php namespace Ck26; class Fallback { public const VER = 'FB2'; }\n")
        (td / 'psr4' / 'Ck26Pure' / 'Alpha.php').write_text("<?php namespace Ck26Pure; class Alpha { public const TAG = 'ALPHA'; }\n")
        (td / 'psr4' / 'Ck26Pure' / 'Beta.php').write_text("<?php namespace Ck26Pure; class Beta { public const TAG = 'BETA'; }\n")

        (td / 't_a02_env.php').write_text(f"""<?php
class EnvLoader {{
    public string $base = '{td}';
    public function load(string $c): void {{
        if ($c === 'Ck26\\\\Target') {{
            $v = getenv('CK26_VER') ?: 'v1';
            require $this->base . '/' . $v . '/Target.php';
        }}
    }}
}}
putenv('CK26_VER=' . ($_GET['v'] ?? 'v1'));
$l = new EnvLoader();
spl_autoload_register([$l, 'load']);
echo \\Ck26\\Target::VER;
""")

        (td / 't_a02_srv.php').write_text(f"""<?php
class SrvLoader {{
    public string $base = '{td}';
    public function load(string $c): void {{
        if ($c === 'Ck26\\\\Target') {{
            $v = $_SERVER['HTTP_X_VER'] ?? 'v1';
            require $this->base . '/' . $v . '/Target.php';
        }}
    }}
}}
$l = new SrvLoader();
spl_autoload_register([$l, 'load']);
echo \\Ck26\\Target::VER;
""")

        (td / 't_a02_static.php').write_text(f"""<?php
class StaticLoader {{
    public static string $ver = 'v1';
    public string $base = '{td}';
    public function load(string $c): void {{
        if ($c === 'Ck26\\\\Target') {{
            require $this->base . '/' . self::$ver . '/Target.php';
        }}
    }}
}}
StaticLoader::$ver = $_GET['v'] ?? 'v1';
$l = new StaticLoader();
spl_autoload_register([$l, 'load']);
echo \\Ck26\\Target::VER;
""")

        (td / 't_a02_fstatic.php').write_text(f"""<?php
class FuncStaticLoader {{
    public string $base = '{td}';
    public function load(string $c): void {{
        static $n = 0;
        $n++;
        if ($c === 'Ck26\\\\Target') {{
            $v = ($n % 2 === 1) ? 'v1' : 'v2';
            require $this->base . '/' . $v . '/Target.php';
        }}
    }}
}}
$l = new FuncStaticLoader();
spl_autoload_register([$l, 'load']);
if (($_GET['bump'] ?? '0') === '1') {{
    class_exists('Ck26\\\\NonExistent');
}}
echo \\Ck26\\Target::VER;
""")

        (td / 't_a02_helper.php').write_text(f"""<?php
function ck26_pick_dir(string $base): string {{
    return $base . '/' . ($_GET['v'] ?? 'v1');
}}
class HelperLoader {{
    public string $base = '{td}';
    public function load(string $c): void {{
        if ($c === 'Ck26\\\\Target') {{
            require ck26_pick_dir($this->base) . '/Target.php';
        }}
    }}
}}
$l = new HelperLoader();
spl_autoload_register([$l, 'load']);
echo \\Ck26\\Target::VER;
""")

        (td / 't_a02_dyncall.php').write_text(f"""<?php
class DynCallLoader {{
    public string $base = '{td}';
    public string $fn = 'getenv';
    public function load(string $c): void {{
        if ($c === 'Ck26\\\\Target') {{
            $f = $this->fn;
            $v = $f('CK26_VER') ?: 'v1';
            require $this->base . '/' . $v . '/Target.php';
        }}
    }}
}}
putenv('CK26_VER=' . ($_GET['v'] ?? 'v1'));
$l = new DynCallLoader();
spl_autoload_register([$l, 'load']);
echo \\Ck26\\Target::VER;
""")

        (td / 't_a02_const.php').write_text(f"""<?php
class ConstLoader {{
    public string $base = '{td}';
    public function load(string $c): void {{
        if ($c === 'Ck26\\\\Target') {{
            $v = defined('CK26_USE_V2') ? 'v2' : 'v1';
            require $this->base . '/' . $v . '/Target.php';
        }}
    }}
}}
if (($_GET['v'] ?? 'v1') === 'v2') {{
    define('CK26_USE_V2', 1);
}}
$l = new ConstLoader();
spl_autoload_register([$l, 'load']);
echo \\Ck26\\Target::VER;
""")

        (td / 't_a02_cwd.php').write_text(f"""<?php
class CwdLoader {{
    public string $rel = 'Target.php';
    public function load(string $c): void {{
        if ($c === 'Ck26\\\\Target') {{
            if (file_exists($this->rel)) {{
                require $this->rel;
            }}
        }}
    }}
}}
chdir('{td}/' . ($_GET['v'] ?? 'v1'));
$l = new CwdLoader();
spl_autoload_register([$l, 'load']);
echo \\Ck26\\Target::VER;
""")

        # A03-mid-inreq-dyn: dynamically constructed 5-key array (refcount=1), middle key mutated in-place mid-request!
        (td / 't_a03_mid_dyn.php').write_text(f"""<?php
class MidDynLoader {{
    public array $map = [];
    public function __construct(string $b) {{
        foreach (['A', 'B', 'C', 'D', 'E'] as $k) {{
            $this->map[$k] = $b . '/v1';
        }}
    }}
    public function load(string $c): void {{
        if ($c === 'Ck26\\\\Dummy') {{
            require $this->map['A'] . '/Dummy.php';
        }} elseif ($c === 'Ck26\\\\Target') {{
            require $this->map['C'] . '/Target.php';
        }}
    }}
}}
$l = new MidDynLoader('{td}');
spl_autoload_register([$l, 'load']);
$x = \\Ck26\\Dummy::OK;
if (($_GET['v'] ?? 'v1') === 'v2') {{
    $l->map['C'] = '{td}/v2';
}}
echo \\Ck26\\Target::VER;
""")

        (td / 't_a03_mid_large.php').write_text(f"""<?php
class MidLargeLoader {{
    public array $map = [];
    public function __construct() {{
        for ($i = 0; $i < 200; $i++) {{
            $this->map['K' . $i] = '{td}/v1';
        }}
    }}
    public function load(string $c): void {{
        if ($c === 'Ck26\\\\Target') {{
            require $this->map['K42'] . '/Target.php';
        }}
    }}
}}
$l = new MidLargeLoader();
if (($_GET['v'] ?? 'v1') === 'v2') {{
    $l->map['K42'] = '{td}/v2';
}}
spl_autoload_register([$l, 'load']);
echo \\Ck26\\Target::VER;
""")

        (td / 't_a03_nested.php').write_text(f"""<?php
class NestedAssocLoader {{
    public array $cfg = [];
    public function __construct(string $b) {{
        $this->cfg['ns'] = ['dir' => $b . '/v1', 'tag' => 'a'];
    }}
    public function load(string $c): void {{
        if ($c === 'Ck26\\\\Target') {{
            require $this->cfg['ns']['dir'] . '/Target.php';
        }}
    }}
}}
$l = new NestedAssocLoader('{td}');
if (($_GET['v'] ?? 'v1') === 'v2') {{
    $l->cfg['ns']['dir'] = '{td}/v2';
}}
spl_autoload_register([$l, 'load']);
echo \\Ck26\\Target::VER;
""")

        (td / 't_a03_ref.php').write_text(f"""<?php
class RefLoader {{
    public array $cfg = [];
    public function load(string $c): void {{
        if ($c === 'Ck26\\\\Dummy') {{
            require '{td}/v1/Dummy.php';
        }} elseif ($c === 'Ck26\\\\Target') {{
            require $this->cfg['dir'] . '/Target.php';
        }}
    }}
}}
$dir = '{td}/v1';
$l = new RefLoader();
$l->cfg['dir'] = &$dir;
spl_autoload_register([$l, 'load']);
$x = \\Ck26\\Dummy::OK;
if (($_GET['v'] ?? 'v1') === 'v2') {{
    $dir = '{td}/v2';
}}
echo \\Ck26\\Target::VER;
""")

        (td / 't_a04_miss.php').write_text(f"""<?php
class MissStateLoader {{
    public array $dirs = ['{td}/v1'];
    public function load(string $c): void {{
        if ($c === 'Ck26\\\\Missing') {{
            $this->dirs[] = '{td}/v2';
            return;
        }}
        if ($c === 'Ck26\\\\Fallback') {{
            $dir = end($this->dirs);
            require $dir . '/Fallback.php';
        }}
    }}
}}
$l = new MissStateLoader();
spl_autoload_register([$l, 'load']);
if (($_GET['trigger_miss'] ?? '0') === '1') {{
    class_exists('Ck26\\\\Missing');
}}
if (($_GET['v'] ?? 'v1') === 'v2') {{
    $l->dirs = ['{td}/v2'];
}}
echo \\Ck26\\Fallback::VER;
""")

        if composer_classloader and Path(composer_classloader).exists():
            (td / 't_pos_composer.php').write_text(f"""<?php
require_once '{composer_classloader}';
$loader = new \\Composer\\Autoload\\ClassLoader();
$loader->setPsr4('Ck26Pure\\\\', ['{td}/psr4/Ck26Pure']);
$loader->register(true);
echo \\Ck26Pure\\Alpha::TAG . ':' . \\Ck26Pure\\Beta::TAG;
""")

        old_ts = time.time() - 10
        for p in td.rglob('*.php'):
            os.utime(p, (old_ts, old_ts))

        stat_file = td / 'ab.stat'

        def make_cfg(prefix: str, is_target: bool):
            sock = td / f'{prefix}.sock'
            ini = td / f'{prefix}.ini'
            conf = td / f'{prefix}.conf'
            ini.write_text(
                'zend_extension=opcache.so\n'
                'opcache.enable=1\n'
                'opcache.memory_consumption=64\n'
                'opcache.validate_timestamps=1\n'
                'opcache.revalidate_freq=0\n'
                + ('opcache.autobind=1\n' if is_target else '')
            )
            conf.write_text(
                f'[global]\npid={td}/{prefix}.pid\nerror_log={td}/{prefix}.log\ndaemonize=no\n'
                f'[www]\n{pool_user_lines()}listen={sock}\npm=static\npm.max_children=1\nclear_env=no\n'
            )
            return sock, ini, conf

        s_sock, s_ini, s_conf = make_cfg('stock', False)
        t_sock, t_ini, t_conf = make_cfg('target', True)
        p_stock = start_fpm(stock_fpm, s_ini, s_conf, s_sock)
        p_target = start_fpm(target_fpm, t_ini, t_conf, t_sock, {'OPCACHE_AUTOBIND_STAT': str(stat_file)})

        cases = [
            ('A02-env', 't_a02_env.php', [('/t_a02_env.php?v=v1', {}), ('/t_a02_env.php?v=v1', {}), ('/t_a02_env.php?v=v2', {})]),
            ('A02-superglobal', 't_a02_srv.php', [('/t_a02_srv.php', {'HTTP_X_VER': 'v1'}), ('/t_a02_srv.php', {'HTTP_X_VER': 'v1'}), ('/t_a02_srv.php', {'HTTP_X_VER': 'v2'})]),
            ('A02-static-prop', 't_a02_static.php', [('/t_a02_static.php?v=v1', {}), ('/t_a02_static.php?v=v1', {}), ('/t_a02_static.php?v=v2', {})]),
            ('A02-func-static', 't_a02_fstatic.php', [('/t_a02_fstatic.php?bump=0', {}), ('/t_a02_fstatic.php?bump=0', {}), ('/t_a02_fstatic.php?bump=1', {})]),
            ('A02-helper-fn', 't_a02_helper.php', [('/t_a02_helper.php?v=v1', {}), ('/t_a02_helper.php?v=v1', {}), ('/t_a02_helper.php?v=v2', {})]),
            ('A02-dynamic-call', 't_a02_dyncall.php', [('/t_a02_dyncall.php?v=v1', {}), ('/t_a02_dyncall.php?v=v1', {}), ('/t_a02_dyncall.php?v=v2', {})]),
            ('A02-define-const', 't_a02_const.php', [('/t_a02_const.php?v=v1', {}), ('/t_a02_const.php?v=v1', {}), ('/t_a02_const.php?v=v2', {})]),
            ('A02-cwd', 't_a02_cwd.php', [('/t_a02_cwd.php?v=v1', {}), ('/t_a02_cwd.php?v=v1', {}), ('/t_a02_cwd.php?v=v2', {})]),
            ('A03-mid-inreq-dyn', 't_a03_mid_dyn.php', [('/t_a03_mid_dyn.php?v=v1', {}), ('/t_a03_mid_dyn.php?v=v1', {}), ('/t_a03_mid_dyn.php?v=v2', {})]),
            ('A03-mid-large', 't_a03_mid_large.php', [('/t_a03_mid_large.php?v=v1', {}), ('/t_a03_mid_large.php?v=v1', {}), ('/t_a03_mid_large.php?v=v2', {})]),
            ('A03-nested-assoc', 't_a03_nested.php', [('/t_a03_nested.php?v=v1', {}), ('/t_a03_nested.php?v=v1', {}), ('/t_a03_nested.php?v=v2', {})]),
            ('A03-ref-inside', 't_a03_ref.php', [('/t_a03_ref.php?v=v1', {}), ('/t_a03_ref.php?v=v1', {}), ('/t_a03_ref.php?v=v2', {})]),
            ('A04-miss-state', 't_a04_miss.php', [('/t_a04_miss.php?trigger_miss=1', {}), ('/t_a04_miss.php?v=v1', {}), ('/t_a04_miss.php?v=v2', {})]),
        ]

        print('=== Auto-Bind Differential Soundness Gates (Stock vs Target) ===')
        results = {}
        for name, fname, seq in cases:
            script = str(td / fname)
            mismatches = []
            for step_idx, (uri, ex) in enumerate(seq):
                rs = fcgi_call(str(s_sock), script, uri, str(td), ex)
                rt = fcgi_call(str(t_sock), script, uri, str(td), ex)
                if rs['body'] != rt['body'] or not rt['ok']:
                    mismatches.append((step_idx, uri, rs['body'], rt['body'], rt['stderr']))
            passed = (len(mismatches) == 0)
            results[name] = passed
            if passed:
                print(f'  [PASS] {name:18s} -> 100% matches Stock across {len(seq)} requests')
            else:
                st_i, u, sb, tb, te = mismatches[0]
                print(f'  [FAIL] {name:18s} -> step {st_i} ({u}): stock={sb!r} vs target={tb!r} err={te!r}')

        # Positive gate: real Composer 2 ClassLoader MUST get Auto-Bind hits!
        if composer_classloader and Path(composer_classloader).exists():
            # Reset stat by measuring delta before/after
            st_before = stat_file.read_text().strip() if stat_file.exists() else ''
            def parse_hits(s):
                for tok in s.split():
                    if tok.startswith('hits='):
                        return int(tok.split('=')[1])
                return 0
            h0 = parse_hits(st_before)
            for _ in range(5):
                rc = fcgi_call(str(t_sock), str(td / 't_pos_composer.php'), '/t_pos_composer.php', str(td))
                assert rc['ok'] and rc['body'] == 'ALPHA:BETA', f'Composer failed: {rc}'
            st_after = stat_file.read_text().strip() if stat_file.exists() else ''
            h1 = parse_hits(st_after)
            pos_ok = (h1 - h0) >= 6  # 2 classes x >=3 warm hits
            results['POS-composer-hits'] = pos_ok
            print(f"  [{'PASS' if pos_ok else 'FAIL'}] {'POS-composer-hits':18s} -> real Composer 2 ClassLoader delta_hits={h1 - h0} ({st_after})")

        stop_fpm(p_stock)
        stop_fpm(p_target)
        return results
    finally:
        shutil.rmtree(td, ignore_errors=True)


def run_snapshot_gates(target_fpm: str):
    td = Path(tempfile.mkdtemp(prefix='ck26_snap_'))
    os.chmod(td, 0o777)
    results = {}
    try:
        # A05: live resource rejected
        dummy_file = td / 'hello.txt'
        dummy_file.write_text('hello\n')
        boot_a05 = td / 'boot_a05.php'
        boot_a05.write_text(f"<?php\n$GLOBALS['leaked_fp'] = fopen('{dummy_file}', 'r');\n$GLOBALS['marker'] = 'A05_BOOTED';\n")
        idx_a05 = td / 'index_a05.php'
        idx_a05.write_text("<?php echo isset($GLOBALS['marker']) ? 'SNAP_ACCEPTED' : 'SNAP_DECLINED';\n")

        sock5 = td / 'snap5.sock'
        ini5 = td / 'snap5.ini'
        conf5 = td / 'snap5.conf'
        ini5.write_text(f'zend_extension=opcache.so\nopcache.enable=1\nopcache.memory_consumption=64\nopcache.snapshot_boot={boot_a05}\n')
        conf5.write_text(f'[global]\npid={td}/s5.pid\nerror_log={td}/s5.log\ndaemonize=no\n[www]\n{pool_user_lines()}listen={sock5}\npm=static\npm.max_children=1\nclear_env=no\n')
        p5 = start_fpm(target_fpm, ini5, conf5, sock5)
        r5_1 = fcgi_call(str(sock5), str(idx_a05), '/index_a05.php', str(td))
        r5_2 = fcgi_call(str(sock5), str(idx_a05), '/index_a05.php', str(td))
        stop_fpm(p5)
        a05_pass = (r5_1['body'] == 'SNAP_DECLINED' and r5_2['body'] == 'SNAP_DECLINED')
        results['A05-live-resource'] = a05_pass
        print('\n=== Snapshot Lifecycle Hardening Gates ===')
        print(f"  [{'PASS' if a05_pass else 'FAIL'}] {'A05-live-resource':18s} -> req1={r5_1['body']!r} req2={r5_2['body']!r} (expected 'SNAP_DECLINED')")

        # A06a: Object handle reuse -> __destruct() MUST fire even with circular ref + handle reuse!
        dtor_log = td / 'dtor.log'
        boot_a06 = td / 'boot_a06.php'
        boot_a06.write_text(f"""<?php
class VictimObj {{ public string $tag = 'victim'; }}
class PostTracker {{
    public int $id;
    public ?self $self = null;
    public function __construct(int $id) {{ $this->id = $id; }}
    public function __destruct() {{
        file_put_contents('{dtor_log}', "DTOR:" . $this->id . "\\n", FILE_APPEND);
    }}
}}
$GLOBALS['victim'] = new VictimObj();
$GLOBALS['victim_id'] = spl_object_id($GLOBALS['victim']);
""")
        idx_a06 = td / 'index_a06.php'
        idx_a06.write_text("""<?php
$vid = $GLOBALS['victim_id'];
unset($GLOBALS['victim']);
$GLOBALS['reuser'] = new PostTracker($vid);
$rid = spl_object_id($GLOBALS['reuser']);
$GLOBALS['reuser']->self = $GLOBALS['reuser'];
echo "vid=$vid rid=$rid reused=" . ($vid === $rid ? 'YES' : 'NO');
""")
        sock6 = td / 'snap6.sock'
        ini6 = td / 'snap6.ini'
        conf6 = td / 'snap6.conf'
        ini6.write_text(f'zend_extension=opcache.so\nopcache.enable=1\nopcache.memory_consumption=64\nopcache.snapshot_boot={boot_a06}\n')
        conf6.write_text(f'[global]\npid={td}/s6.pid\nerror_log={td}/s6.log\ndaemonize=no\n[www]\n{pool_user_lines()}listen={sock6}\npm=static\npm.max_children=1\nclear_env=no\n')
        p6 = start_fpm(target_fpm, ini6, conf6, sock6)
        r6_1 = fcgi_call(str(sock6), str(idx_a06), '/index_a06.php', str(td))
        r6_2 = fcgi_call(str(sock6), str(idx_a06), '/index_a06.php', str(td))
        r6_3 = fcgi_call(str(sock6), str(idx_a06), '/index_a06.php', str(td))
        stop_fpm(p6)
        dtor_lines = [l for l in (dtor_log.read_text().splitlines() if dtor_log.exists() else []) if l.startswith('DTOR:')]
        a06a_pass = ('reused=YES' in r6_1['body'] and 'reused=YES' in r6_3['body'] and len(dtor_lines) == 3)
        results['A06-handle-dtor'] = a06a_pass
        print(f"  [{'PASS' if a06a_pass else 'FAIL'}] {'A06-handle-dtor':18s} -> req1=({r6_1['body']}) dtor_calls={len(dtor_lines)}/3")

        # A06b: Object handle reuse by C-backed native object (DOMDocument / DateTime) + clone of snapshot object!
        boot_a06b = td / 'boot_a06b.php'
        boot_a06b.write_text(f"""<?php
class CloneVictim {{
    public string $tag = 'orig';
    public function __destruct() {{
        file_put_contents('{td}/clone_dtor.log', $this->tag . "\\n", FILE_APPEND);
    }}
}}
$GLOBALS['orig'] = new CloneVictim();
$GLOBALS['orig_id'] = spl_object_id($GLOBALS['orig']);
""")
        idx_a06b = td / 'index_a06b.php'
        idx_a06b.write_text("""<?php
$oid = $GLOBALS['orig_id'];
$c = clone $GLOBALS['orig'];
$c->tag = 'cloned';
$GLOBALS['cloned_hold'] = $c;
unset($GLOBALS['orig']);
$dom = new DOMDocument();
$dom->loadXML('<root><item>ok</item></root>');
$did = spl_object_id($dom);
$GLOBALS['dom_hold'] = $dom;
echo "oid=$oid did=$did reused=" . ($oid === $did ? 'YES' : 'NO') . ' xml=' . $dom->documentElement->firstChild->textContent;
""")
        sock6b = td / 'snap6b.sock'
        ini6b = td / 'snap6b.ini'
        conf6b = td / 'snap6b.conf'
        ini6b.write_text(f'zend_extension=opcache.so\nopcache.enable=1\nopcache.memory_consumption=64\nopcache.snapshot_boot={boot_a06b}\n')
        conf6b.write_text(f'[global]\npid={td}/s6b.pid\nerror_log={td}/s6b.log\ndaemonize=no\n[www]\n{pool_user_lines()}listen={sock6b}\npm=static\npm.max_children=1\nclear_env=no\n')
        stat6b = td / 'snap6b.stat'
        p6b = start_fpm(target_fpm, ini6b, conf6b, sock6b, {'PHP_SNAP_STAT': str(stat6b)})
        r6b_1 = fcgi_call(str(sock6b), str(idx_a06b), '/index_a06b.php', str(td))
        r6b_2 = fcgi_call(str(sock6b), str(idx_a06b), '/index_a06b.php', str(td))
        stop_fpm(p6b)
        cl_lines = [l for l in ((td / 'clone_dtor.log').read_text().splitlines() if (td / 'clone_dtor.log').exists() else [])]
        cloned_dtors = cl_lines.count('cloned')
        st6b_txt = stat6b.read_text().strip() if stat6b.exists() else ''
        a06b_pass = ('reused=YES' in r6b_1['body'] and 'xml=ok' in r6b_2['body'] and cloned_dtors == 2)
        results['A06-reuse-native'] = a06b_pass
        print(f"  [{'PASS' if a06b_pass else 'FAIL'}] {'A06-reuse-native':18s} -> req1=({r6b_1['body']}) cloned_dtors={cloned_dtors}/2 ({st6b_txt})")
    finally:
        shutil.rmtree(td, ignore_errors=True)
    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--stock-fpm', default='/opt/pab-lab/php84-stock/sbin/php-fpm')
    ap.add_argument('--target-fpm', default='/opt/pab-lab/php84-v5-snap/sbin/php-fpm')
    ap.add_argument('--composer-classloader', default='/opt/pab-lab/apps/laravel/vendor/composer/ClassLoader.php')
    ap.add_argument('--autobind-only', action='store_true')
    ap.add_argument('--expect-pass', action='store_true')
    args = ap.parse_args()

    res = run_autobind_gates(args.stock_fpm, args.target_fpm, args.composer_classloader)
    if not args.autobind_only:
        res.update(run_snapshot_gates(args.target_fpm))

    passed = sum(1 for v in res.values() if v)
    total = len(res)
    print(f'\nCK26 GATE SUMMARY: {passed}/{total} PASSED')
    if args.expect_pass and passed != total:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
