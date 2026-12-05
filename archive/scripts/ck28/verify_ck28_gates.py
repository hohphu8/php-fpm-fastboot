#!/usr/bin/env python3
"""CK27 Comprehensive Soundness & Lifecycle Verification Suite (28 Gates) with JSON Artifact Export.

Includes all 17 CK26 gates (upgraded to compare status + body + stderr strictly against Stock) plus
11 new CK27 gates:
  - C27-inherit-override: inherited load() with impure overridden helper method (purity cache key ce+opcodes)
  - C27-lsb-static:       BaseLoader reading static::$ver overridden by ChildLoader (self:: vs static::)
  - C27-prop-hook:        PHP 8.4 property hook executing getenv() on ZEND_FETCH_OBJ_R
  - C27-lazy-obj:         PHP 8.4 lazy ghost autoloader object
  - C27-fs-edit-reset:    in-place file edit with validate_timestamps=1 + shadowing file after opcache_reset()
  - C27-snap-reflfiber:   Snapshot rejects ReflectionFiber (no longer accepted by Reflection* prefix match)
  - C27-snap-lazyobj:     Snapshot rejects uninitialized PHP 8.4 lazy ghost object
  - C27-dtor-spawns-obj:  __destruct() spawns a new post-snapshot object whose __destruct() must also run
  - C27-dtor-throws:      throwing __destruct() must NOT abort remaining objects' __destruct()
  - C27-dtor-opens-res:   __destruct() opening a file resource must still be closed before restore (0 FD leak)
  - C27-fatal-recovery:   uncaught Error / fatal bailout leaves worker intact (same PID, intact snapshot)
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
        'HTTP_HOST': 'ck27.test',
        'SERVER_NAME': 'ck27.test',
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
            _, err = proc.communicate()
            raise RuntimeError(f'FPM died early: {err.decode("utf-8", "replace")}')
        time.sleep(0.05)
    proc.terminate()
    raise RuntimeError(f'FPM socket timeout: {sock_path}')


def assert_no_sanitizer_errors(stderr_txt: str, log_path: Path | None = None, allow_fatal_snap: bool = False):
    combined = stderr_txt
    if log_path and log_path.exists():
        combined += '\n' + log_path.read_text(errors='replace')
    for marker in ('AddressSanitizer', 'UndefinedBehaviorSanitizer', 'runtime error:', 'LeakSanitizer'):
        assert marker not in combined, f'Sanitizer failure detected ({marker}):\n{combined[-1500:]}'
    if not allow_fatal_snap:
        assert 'Fatal: snapshot' not in combined, f'Unexpected fatal snapshot error:\n{combined[-1500:]}'


def stop_fpm(proc, log_path: Path | None = None, allow_fatal_snap: bool = False):
    proc.terminate()
    try:
        _, err = proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        _, err = proc.communicate()
    err_txt = err.decode('utf-8', 'replace')
    assert_no_sanitizer_errors(err_txt, log_path=log_path, allow_fatal_snap=allow_fatal_snap)
    return err_txt


def run_autobind_gates(stock_fpm: str, target_fpm: str, composer_classloader: str | None):
    td = Path(tempfile.mkdtemp(prefix='ck27_ab_'))
    os.chmod(td, 0o777)
    results = {}
    meta = {}
    try:
        for d in ('v1', 'v2', 'psr4/Ck27Pure', 'psr4/Ck28Link', 'fsA', 'fsB'):
            (td / d).mkdir(parents=True)
        (td / 'v1' / 'Target.php').write_text("<?php namespace Ck27; class Target { public const VER = 'V1'; }\n")
        (td / 'v2' / 'Target.php').write_text("<?php namespace Ck27; class Target { public const VER = 'V2'; }\n")
        (td / 'v1' / 'Dummy.php').write_text("<?php namespace Ck27; class Dummy { public const OK = 1; }\n")
        (td / 'v1' / 'Fallback.php').write_text("<?php namespace Ck27; class Fallback { public const VER = 'FB1'; }\n")
        (td / 'v2' / 'Fallback.php').write_text("<?php namespace Ck27; class Fallback { public const VER = 'FB2'; }\n")
        (td / 'psr4' / 'Ck27Pure' / 'Alpha.php').write_text("<?php namespace Ck27Pure; class Alpha { public const TAG = 'ALPHA'; }\n")
        (td / 'psr4' / 'Ck27Pure' / 'Beta.php').write_text("<?php namespace Ck27Pure; class Beta { public const TAG = 'BETA'; }\n")
        # CK28-5: Non-trivial runtime-linked class hierarchy (interface + trait + parent -> forces direct_link path!)
        (td / 'psr4' / 'Ck28Link' / 'LinkIface.php').write_text("<?php namespace Ck28Link; interface LinkIface { public function tag(): string; }\n")
        (td / 'psr4' / 'Ck28Link' / 'LinkTrait.php').write_text("<?php namespace Ck28Link; trait LinkTrait { public function traitTag(): string { return 'T'; } }\n")
        (td / 'psr4' / 'Ck28Link' / 'LinkBase.php').write_text("<?php namespace Ck28Link; abstract class LinkBase implements LinkIface { use LinkTrait; public function baseTag(): string { return 'B'; } }\n")
        (td / 'psr4' / 'Ck28Link' / 'LinkChild.php').write_text("<?php namespace Ck28Link; class LinkChild extends LinkBase { public function tag(): string { return $this->baseTag() . ':' . $this->traitTag() . ':C'; } }\n")
        (td / 't_c28_direct_link.php').write_text(f"""<?php
class DirectLinkPsr4Loader {{
    public string $dir = '{td}/psr4/';
    public function load(string $c): void {{
        $f = $this->dir . str_replace('\\\\', '/', $c) . '.php';
        if (is_file($f)) {{ require $f; }}
    }}
}}
spl_autoload_register([new DirectLinkPsr4Loader(), 'load']);
$obj = new \\Ck28Link\\LinkChild();
echo ($obj instanceof \\Ck28Link\\LinkIface ? 'IF:' : 'NO:') . $obj->tag();
""")
        (td / 'fsB' / 'FsTarget.php').write_text("<?php namespace Ck27Fs; class FsTarget { public const SRC = 'B1'; }\n")

        # --- Original CK26 A02/A03/A04 gates ---
        (td / 't_a02_env.php').write_text(f"""<?php
class EnvLoader {{
    public string $base = '{td}';
    public function load(string $c): void {{
        if ($c === 'Ck27\\\\Target') {{
            $v = getenv('CK27_VER') ?: 'v1';
            require $this->base . '/' . $v . '/Target.php';
        }}
    }}
}}
putenv('CK27_VER=' . ($_GET['v'] ?? 'v1'));
spl_autoload_register([new EnvLoader(), 'load']);
echo \\Ck27\\Target::VER;
""")
        (td / 't_a02_srv.php').write_text(f"""<?php
class SrvLoader {{
    public string $base = '{td}';
    public function load(string $c): void {{
        if ($c === 'Ck27\\\\Target') {{
            $v = $_SERVER['HTTP_X_VER'] ?? 'v1';
            require $this->base . '/' . $v . '/Target.php';
        }}
    }}
}}
spl_autoload_register([new SrvLoader(), 'load']);
echo \\Ck27\\Target::VER;
""")
        (td / 't_a02_static.php').write_text(f"""<?php
class StaticLoader {{
    public static string $ver = 'v1';
    public string $base = '{td}';
    public function load(string $c): void {{
        if ($c === 'Ck27\\\\Target') {{
            require $this->base . '/' . self::$ver . '/Target.php';
        }}
    }}
}}
StaticLoader::$ver = $_GET['v'] ?? 'v1';
spl_autoload_register([new StaticLoader(), 'load']);
echo \\Ck27\\Target::VER;
""")
        (td / 't_a02_fstatic.php').write_text(f"""<?php
class FuncStaticLoader {{
    public string $base = '{td}';
    public function load(string $c): void {{
        static $n = 0; $n++;
        if ($c === 'Ck27\\\\Target') {{
            require $this->base . '/' . (($n % 2 === 1) ? 'v1' : 'v2') . '/Target.php';
        }}
    }}
}}
spl_autoload_register([new FuncStaticLoader(), 'load']);
if (($_GET['bump'] ?? '0') === '1') {{ class_exists('Ck27\\\\Missing'); }}
echo \\Ck27\\Target::VER;
""")
        (td / 't_a02_helper.php').write_text(f"""<?php
function ck27_pick(string $b): string {{ return $b . '/' . ($_GET['v'] ?? 'v1'); }}
class HelperLoader {{
    public string $base = '{td}';
    public function load(string $c): void {{
        if ($c === 'Ck27\\\\Target') {{ require ck27_pick($this->base) . '/Target.php'; }}
    }}
}}
spl_autoload_register([new HelperLoader(), 'load']);
echo \\Ck27\\Target::VER;
""")
        (td / 't_a02_dyncall.php').write_text(f"""<?php
class DynCallLoader {{
    public string $base = '{td}';
    public string $fn = 'getenv';
    public function load(string $c): void {{
        if ($c === 'Ck27\\\\Target') {{
            $f = $this->fn; $v = $f('CK27_VER') ?: 'v1';
            require $this->base . '/' . $v . '/Target.php';
        }}
    }}
}}
putenv('CK27_VER=' . ($_GET['v'] ?? 'v1'));
spl_autoload_register([new DynCallLoader(), 'load']);
echo \\Ck27\\Target::VER;
""")
        (td / 't_a02_const.php').write_text(f"""<?php
class ConstLoader {{
    public string $base = '{td}';
    public function load(string $c): void {{
        if ($c === 'Ck27\\\\Target') {{
            require $this->base . '/' . (defined('CK27_USE_V2') ? 'v2' : 'v1') . '/Target.php';
        }}
    }}
}}
if (($_GET['v'] ?? 'v1') === 'v2') {{ define('CK27_USE_V2', 1); }}
spl_autoload_register([new ConstLoader(), 'load']);
echo \\Ck27\\Target::VER;
""")
        (td / 't_a02_cwd.php').write_text(f"""<?php
class CwdLoader {{
    public string $rel = 'Target.php';
    public function load(string $c): void {{
        if ($c === 'Ck27\\\\Target' && file_exists($this->rel)) {{ require $this->rel; }}
    }}
}}
chdir('{td}/' . ($_GET['v'] ?? 'v1'));
spl_autoload_register([new CwdLoader(), 'load']);
echo \\Ck27\\Target::VER;
""")
        (td / 't_a03_mid_dyn.php').write_text(f"""<?php
class MidDynLoader {{
    public array $map = [];
    public function __construct(string $b) {{
        foreach (['A', 'B', 'C', 'D', 'E'] as $k) {{ $this->map[$k] = $b . '/v1'; }}
    }}
    public function load(string $c): void {{
        if ($c === 'Ck27\\\\Dummy') {{ require $this->map['A'] . '/Dummy.php'; }}
        elseif ($c === 'Ck27\\\\Target') {{ require $this->map['C'] . '/Target.php'; }}
    }}
}}
$l = new MidDynLoader('{td}');
spl_autoload_register([$l, 'load']);
$x = \\Ck27\\Dummy::OK;
if (($_GET['v'] ?? 'v1') === 'v2') {{ $l->map['C'] = '{td}/v2'; }}
echo \\Ck27\\Target::VER;
""")
        (td / 't_a03_mid_large.php').write_text(f"""<?php
class MidLargeLoader {{
    public array $map = [];
    public function __construct() {{ for ($i = 0; $i < 200; $i++) {{ $this->map['K'.$i] = '{td}/v1'; }} }}
    public function load(string $c): void {{ if ($c === 'Ck27\\\\Target') {{ require $this->map['K42'] . '/Target.php'; }} }}
}}
$l = new MidLargeLoader();
if (($_GET['v'] ?? 'v1') === 'v2') {{ $l->map['K42'] = '{td}/v2'; }}
spl_autoload_register([$l, 'load']);
echo \\Ck27\\Target::VER;
""")
        (td / 't_a03_nested.php').write_text(f"""<?php
class NestedAssocLoader {{
    public array $cfg = [];
    public function __construct(string $b) {{ $this->cfg['ns'] = ['dir' => $b . '/v1', 'tag' => 'a']; }}
    public function load(string $c): void {{ if ($c === 'Ck27\\\\Target') {{ require $this->cfg['ns']['dir'] . '/Target.php'; }} }}
}}
$l = new NestedAssocLoader('{td}');
if (($_GET['v'] ?? 'v1') === 'v2') {{ $l->cfg['ns']['dir'] = '{td}/v2'; }}
spl_autoload_register([$l, 'load']);
echo \\Ck27\\Target::VER;
""")
        (td / 't_a03_ref.php').write_text(f"""<?php
class RefLoader {{
    public array $cfg = [];
    public function load(string $c): void {{
        if ($c === 'Ck27\\\\Dummy') {{ require '{td}/v1/Dummy.php'; }}
        elseif ($c === 'Ck27\\\\Target') {{ require $this->cfg['dir'] . '/Target.php'; }}
    }}
}}
$dir = '{td}/v1';
$l = new RefLoader();
$l->cfg['dir'] = &$dir;
spl_autoload_register([$l, 'load']);
$x = \\Ck27\\Dummy::OK;
if (($_GET['v'] ?? 'v1') === 'v2') {{ $dir = '{td}/v2'; }}
echo \\Ck27\\Target::VER;
""")
        (td / 't_a04_miss.php').write_text(f"""<?php
class MissStateLoader {{
    public array $dirs = ['{td}/v1'];
    public function load(string $c): void {{
        if ($c === 'Ck27\\\\Missing') {{ $this->dirs[] = '{td}/v2'; return; }}
        if ($c === 'Ck27\\\\Fallback') {{ require end($this->dirs) . '/Fallback.php'; }}
    }}
}}
$l = new MissStateLoader();
spl_autoload_register([$l, 'load']);
if (($_GET['trigger_miss'] ?? '0') === '1') {{ class_exists('Ck27\\\\Missing'); }}
if (($_GET['v'] ?? 'v1') === 'v2') {{ $l->dirs = ['{td}/v2']; }}
echo \\Ck27\\Fallback::VER;
""")

        # --- NEW CK27-3 gates: inheritance/override, LSB static::, property hooks, lazy objects ---
        (td / 't_c27_inherit.php').write_text(f"""<?php
class BaseInhLoader {{
    public string $base = '{td}';
    public function load(string $c): void {{
        if ($c === 'Ck27\\\\Target') {{
            require $this->resolve() . '/Target.php';
        }}
    }}
    protected function resolve(): string {{
        return $this->base . '/v1';
    }}
}}
class PureChildLoader extends BaseInhLoader {{}}
class ImpureChildLoader extends BaseInhLoader {{
    protected function resolve(): string {{
        return $this->base . '/' . (getenv('CK27_INH') ?: 'v1');
    }}
}}
putenv('CK27_INH=' . ($_GET['v'] ?? 'v1'));
$cls = ($_GET['child'] ?? 'pure') === 'pure' ? PureChildLoader::class : ImpureChildLoader::class;
spl_autoload_register([new $cls(), 'load']);
echo \\Ck27\\Target::VER;
""")

        (td / 't_c27_lsb.php').write_text(f"""<?php
class BaseLsbLoader {{
    public static string $ver = 'v1';
    public string $base = '{td}';
    public function load(string $c): void {{
        if ($c === 'Ck27\\\\Target') {{
            require $this->base . '/' . static::$ver . '/Target.php';
        }}
    }}
}}
class ChildLsbLoader extends BaseLsbLoader {{
    public static string $ver = 'v1';
}}
ChildLsbLoader::$ver = $_GET['v'] ?? 'v1';
spl_autoload_register([new ChildLsbLoader(), 'load']);
echo \\Ck27\\Target::VER;
""")

        (td / 't_c27_prophook.php').write_text(f"""<?php
class HookLoader {{
    public string $base = '{td}';
    public string $dir {{
        get => $this->base . '/' . (getenv('CK27_HOOK') ?: 'v1');
    }}
    public function load(string $c): void {{
        if ($c === 'Ck27\\\\Target') {{
            require $this->dir . '/Target.php';
        }}
    }}
}}
putenv('CK27_HOOK=' . ($_GET['v'] ?? 'v1'));
spl_autoload_register([new HookLoader(), 'load']);
echo \\Ck27\\Target::VER;
""")

        (td / 't_c27_lazyobj.php').write_text(f"""<?php
class LazyLoader {{
    public string $dir = '{td}/v1';
    public function load(string $c): void {{
        if ($c === 'Ck27\\\\Target') {{
            require $this->dir . '/Target.php';
        }}
    }}
}}
$rc = new ReflectionClass(LazyLoader::class);
$v = $_GET['v'] ?? 'v1';
$l = $rc->newLazyGhost(function (LazyLoader $obj) use ($v) {{
    $obj->dir = '{td}/' . $v;
}});
spl_autoload_register([$l, 'load']);
echo \\Ck27\\Target::VER;
""")

        # --- NEW CK27-2 filesystem edit + shadowing-after-opcache_reset test ---
        (td / 't_c27_fs.php').write_text(f"""<?php
class MultiDirLoader {{
    public array $dirs = ['{td}/fsA', '{td}/fsB'];
    public function load(string $c): void {{
        if ($c === 'Ck27Fs\\\\FsTarget') {{
            foreach ($this->dirs as $d) {{
                $f = $d . '/FsTarget.php';
                if (file_exists($f)) {{ require $f; return; }}
            }}
        }}
    }}
}}
if (($_GET['reset'] ?? '0') === '1' && function_exists('opcache_reset')) {{
    opcache_reset();
}}
spl_autoload_register([new MultiDirLoader(), 'load']);
echo \\Ck27Fs\\FsTarget::SRC;
""")

        if composer_classloader and Path(composer_classloader).exists():
            (td / 't_pos_composer.php').write_text(f"""<?php
require_once '{composer_classloader}';
$loader = new \\Composer\\Autoload\\ClassLoader();
$loader->setPsr4('Ck27Pure\\\\', ['{td}/psr4/Ck27Pure']);
$loader->register(true);
echo \\Ck27Pure\\Alpha::TAG . ':' . \\Ck27Pure\\Beta::TAG;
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
                'zend_extension=opcache.so\nopcache.enable=1\nopcache.memory_consumption=64\n'
                'opcache.validate_timestamps=1\nopcache.revalidate_freq=0\n'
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
            # CK27-3: run pure child TWICE (populate SHM + purity cache), then impure child with v1, v1, v2!
            ('C27-inherit-override', 't_c27_inherit.php', [
                ('/t_c27_inherit.php?child=pure&v=v1', {}),
                ('/t_c27_inherit.php?child=pure&v=v1', {}),
                ('/t_c27_inherit.php?child=impure&v=v1', {}),
                ('/t_c27_inherit.php?child=impure&v=v1', {}),
                ('/t_c27_inherit.php?child=impure&v=v2', {}),
            ]),
            ('C27-lsb-static', 't_c27_lsb.php', [('/t_c27_lsb.php?v=v1', {}), ('/t_c27_lsb.php?v=v1', {}), ('/t_c27_lsb.php?v=v2', {})]),
            ('C27-prop-hook', 't_c27_prophook.php', [('/t_c27_prophook.php?v=v1', {}), ('/t_c27_prophook.php?v=v1', {}), ('/t_c27_prophook.php?v=v2', {})]),
            ('C27-lazy-obj', 't_c27_lazyobj.php', [('/t_c27_lazyobj.php?v=v1', {}), ('/t_c27_lazyobj.php?v=v1', {}), ('/t_c27_lazyobj.php?v=v2', {})]),
        ]

        print('=== Auto-Bind Differential Soundness Gates (Stock vs Target: status + body + stderr) ===')
        for name, fname, seq in cases:
            script = str(td / fname)
            mismatches = []
            for step_idx, (uri, ex) in enumerate(seq):
                rs = fcgi_call(str(s_sock), script, uri, str(td), ex)
                rt = fcgi_call(str(t_sock), script, uri, str(td), ex)
                if not rt['ok'] or rs['status'] != rt['status'] or rs['body'] != rt['body'] or rs['stderr'] != rt['stderr']:
                    mismatches.append((step_idx, uri, rs, rt))
            passed = (len(mismatches) == 0)
            results[name] = passed
            if passed:
                print(f'  [PASS] {name:20s} -> exact status+body+stderr match across {len(seq)} reqs')
            else:
                st_i, u, rs, rt = mismatches[0]
                print(f"  [FAIL] {name:20s} -> step {st_i} ({u}): stock=({rs['status']},{rs['body']!r},{rs['stderr']!r}) vs target=({rt['status']},{rt['body']!r},{rt['stderr']!r})")

        # CK27-2: Filesystem in-place edit (ts=1) + shadowing file after opcache_reset()
        fs_script = str(td / 't_c27_fs.php')
        r_fs1 = fcgi_call(str(t_sock), fs_script, '/t_c27_fs.php', str(td))
        r_fs2 = fcgi_call(str(t_sock), fs_script, '/t_c27_fs.php', str(td))
        # In-place edit of resolved fsB/FsTarget.php with newer mtime
        (td / 'fsB' / 'FsTarget.php').write_text("<?php namespace Ck27Fs; class FsTarget { public const SRC = 'B2'; }\n")
        os.utime(td / 'fsB' / 'FsTarget.php', (time.time() - 5, time.time() - 5))
        r_fs3 = fcgi_call(str(t_sock), fs_script, '/t_c27_fs.php', str(td))
        # Add shadowing file in higher-priority fsA/ + opcache_reset() (documented contract)
        (td / 'fsA' / 'FsTarget.php').write_text("<?php namespace Ck27Fs; class FsTarget { public const SRC = 'A1'; }\n")
        os.utime(td / 'fsA' / 'FsTarget.php', (time.time() - 4, time.time() - 4))
        r_fs4 = fcgi_call(str(t_sock), fs_script, '/t_c27_fs.php?reset=1', str(td))
        r_fs5 = fcgi_call(str(t_sock), fs_script, '/t_c27_fs.php', str(td))
        fs_ok = (r_fs1['body'] == 'B1' and r_fs2['body'] == 'B1' and r_fs3['body'] == 'B2' and r_fs4['body'] == 'A1' and r_fs5['body'] == 'A1')
        results['C27-fs-edit-reset'] = fs_ok
        print(f"  [{'PASS' if fs_ok else 'FAIL'}] {'C27-fs-edit-reset':20s} -> seq={[r_fs1['body'], r_fs2['body'], r_fs3['body'], r_fs4['body'], r_fs5['body']]} (expected ['B1','B1','B2','A1','A1'])")

        # CK28-5: Direct-link positive gate (non-trivial inheritance/interface/trait MUST exercise direct_link > 0)
        def parse_stat_val(s: str, key: str) -> int:
            for tok in s.split():
                if tok.startswith(key + '='):
                    return int(tok.split('=')[1])
            return 0

        dl_script = str(td / 't_c28_direct_link.php')
        dl_before = parse_stat_val(stat_file.read_text().strip(), 'direct_link') if stat_file.exists() else 0
        dl_mismatches = 0
        for _ in range(5):
            rs_dl = fcgi_call(str(s_sock), dl_script, '/t_c28_direct_link.php', str(td))
            rt_dl = fcgi_call(str(t_sock), dl_script, '/t_c28_direct_link.php', str(td))
            if not rt_dl['ok'] or rs_dl['status'] != rt_dl['status'] or rs_dl['body'] != rt_dl['body'] or rs_dl['stderr'] != rt_dl['stderr'] or rt_dl['body'] != 'IF:B:T:C':
                dl_mismatches += 1
        dl_stat = stat_file.read_text().strip() if stat_file.exists() else ''
        dl_after = parse_stat_val(dl_stat, 'direct_link')
        dl_delta = dl_after - dl_before
        dl_ok = (dl_mismatches == 0 and dl_delta >= 3)
        results['C28-direct-link'] = dl_ok
        meta['direct_link_delta'] = dl_delta
        print(f"  [{'PASS' if dl_ok else 'FAIL'}] {'C28-direct-link':20s} -> delta_direct_link={dl_delta} mismatches={dl_mismatches} ({dl_stat})")

        # Positive Composer 2 ClassLoader gate
        if composer_classloader and Path(composer_classloader).exists():
            h0 = parse_stat_val(stat_file.read_text().strip(), 'hits') if stat_file.exists() else 0
            for _ in range(5):
                rc = fcgi_call(str(t_sock), str(td / 't_pos_composer.php'), '/t_pos_composer.php', str(td))
                assert rc['ok'] and rc['body'] == 'ALPHA:BETA', f'Composer failed: {rc}'
            st_after = stat_file.read_text().strip() if stat_file.exists() else ''
            h1 = parse_stat_val(st_after, 'hits')
            pos_ok = (h1 - h0) >= 6
            results['POS-composer-hits'] = pos_ok
            meta['autobind_stat'] = st_after
            meta['composer_delta_hits'] = h1 - h0
            print(f"  [{'PASS' if pos_ok else 'FAIL'}] {'POS-composer-hits':20s} -> real Composer 2 ClassLoader delta_hits={h1 - h0} ({st_after})")

        stop_fpm(p_stock, log_path=td / 'stock.log')
        stop_fpm(p_target, log_path=td / 'target.log')
        return results, meta
    finally:
        shutil.rmtree(td, ignore_errors=True)


def run_snapshot_gates(target_fpm: str):
    td = Path(tempfile.mkdtemp(prefix='ck27_snap_'))
    os.chmod(td, 0o777)
    results = {}
    try:
        print('\n=== Snapshot Lifecycle Hardening & Edge-Case Gates ===')

        def run_case(key: str, boot_php: str, idx_php: str, reqs: int = 2, check_fn=None):
            b = td / f'boot_{key}.php'
            x = td / f'idx_{key}.php'
            b.write_text(boot_php)
            x.write_text(idx_php)
            sock = td / f'{key}.sock'
            ini = td / f'{key}.ini'
            conf = td / f'{key}.conf'
            statf = td / f'{key}.stat'
            ini.write_text(f'zend_extension=opcache.so\nopcache.enable=1\nopcache.memory_consumption=64\nopcache.snapshot_boot={b}\n')
            conf.write_text(f'[global]\npid={td}/{key}.pid\nerror_log={td}/{key}.log\ndaemonize=no\n[www]\n{pool_user_lines()}listen={sock}\npm=static\npm.max_children=1\nclear_env=no\ncatch_workers_output=yes\ndecorate_workers_output=no\n')
            p = start_fpm(target_fpm, ini, conf, sock, {'PAB_SNAPSHOT_STAT': str(statf)})
            resps = [fcgi_call(str(sock), str(x), f'/idx_{key}.php', str(td)) for _ in range(reqs)]
            err_out = stop_fpm(p, log_path=td / f'{key}.log')
            st_txt = statf.read_text().strip() if statf.exists() else ''
            ok, msg = check_fn(resps, st_txt, err_out)
            results[key] = ok
            print(f"  [{'PASS' if ok else 'FAIL'}] {key:20s} -> {msg}")

        # A05: live resource rejected
        dummy = td / 'dummy.txt'
        dummy.write_text('hi\n')
        run_case(
            'A05-live-resource',
            f"<?php $GLOBALS['fp'] = fopen('{dummy}', 'r'); $GLOBALS['m'] = 1;",
            "<?php echo isset($GLOBALS['m']) ? 'SNAP_ACCEPTED' : 'SNAP_DECLINED';",
            2,
            lambda rs, st, er: (rs[0]['body'] == 'SNAP_DECLINED' and rs[1]['body'] == 'SNAP_DECLINED', f"bodies={[r['body'] for r in rs]}"),
        )

        # C27-snap-reflfiber: ReflectionFiber MUST be declined (not accepted by Reflection* prefix!)
        run_case(
            'C27-snap-reflfiber',
            "<?php $f = new Fiber(fn() => Fiber::suspend(1)); $f->start(); $GLOBALS['rf'] = new ReflectionFiber($f); $GLOBALS['m'] = 1;",
            "<?php echo isset($GLOBALS['m']) ? 'SNAP_ACCEPTED' : 'SNAP_DECLINED';",
            2,
            lambda rs, st, er: (rs[0]['body'] == 'SNAP_DECLINED' and rs[1]['body'] == 'SNAP_DECLINED', f"bodies={[r['body'] for r in rs]}"),
        )

        # C27-snap-lazyobj: PHP 8.4 userland lazy ghost & lazy proxy MUST survive capture,
        # initialize cleanly per request, run post-snapshot destructors, and reset back to uninitialized!
        lzlog = td / 'lazy_dtor.log'
        run_case(
            'C27-snap-lazyobj',
            f"""<?php
class LazyDtorChild {{
    public string $tag;
    public function __construct(string $t) {{ $this->tag = $t; }}
    public function __destruct() {{ file_put_contents('{lzlog}', $this->tag . "\\n", FILE_APPEND); }}
}}
class LazySnap {{
    public int $x = 1;
    public ?LazyDtorChild $child = null;
}}
$rc = new ReflectionClass(LazySnap::class);
$GLOBALS['lzg'] = $rc->newLazyGhost(function(LazySnap $o) {{ $o->x = 42; $o->child = new LazyDtorChild('GHOST'); }});
$GLOBALS['lzp'] = $rc->newLazyProxy(function(LazySnap $o) {{ $r = new LazySnap(); $r->x = 99; $r->child = new LazyDtorChild('PROXY'); return $r; }});
$GLOBALS['rc'] = $rc;
""",
            """<?php
$rc = $GLOBALS['rc'];
$u1 = $rc->isUninitializedLazyObject($GLOBALS['lzg']) ? 'U' : 'I';
$u2 = $rc->isUninitializedLazyObject($GLOBALS['lzp']) ? 'U' : 'I';
$gx = $GLOBALS['lzg']->x;
$px = $GLOBALS['lzp']->x;
$u3 = $rc->isUninitializedLazyObject($GLOBALS['lzg']) ? 'U' : 'I';
$u4 = $rc->isUninitializedLazyObject($GLOBALS['lzp']) ? 'U' : 'I';
echo "$u1$u2:$gx:$px:$u3$u4";
""",
            2,
            lambda rs, st, er: (
                all(r['body'] == 'UU:42:99:II' for r in rs)
                and lzlog.exists()
                and lzlog.read_text().splitlines().count('GHOST') == 2
                and lzlog.read_text().splitlines().count('PROXY') == 2,
                f"bodies={[r['body'] for r in rs]} dtors={lzlog.read_text().splitlines() if lzlog.exists() else []}",
            ),
        )

        # A06: Handle reuse with circular ref __destruct()
        dlog6 = td / 'd6.log'
        run_case(
            'A06-handle-dtor',
            f"""<?php
class Vic6 {{ public int $a = 1; }}
class Trk6 {{ public ?self $s = null; public function __destruct() {{ file_put_contents('{dlog6}', "D\\n", FILE_APPEND); }} }}
$GLOBALS['v'] = new Vic6(); $GLOBALS['vid'] = spl_object_id($GLOBALS['v']);
""",
            """<?php
$vid = $GLOBALS['vid']; unset($GLOBALS['v']);
$t = new Trk6(); $t->s = $t; $GLOBALS['h'] = $t;
echo 'reused=' . ($vid === spl_object_id($t) ? 'YES' : 'NO');
""",
            3,
            lambda rs, st, er: (
                all(r['body'] == 'reused=YES' for r in rs) and dlog6.exists() and len(dlog6.read_text().splitlines()) == 3,
                f"bodies={[r['body'] for r in rs]} dtors={len(dlog6.read_text().splitlines()) if dlog6.exists() else 0}/3",
            ),
        )

        # A06b: Handle reuse by native DOMDocument + cloned snapshot object
        clog6 = td / 'c6.log'
        run_case(
            'A06-reuse-native',
            f"""<?php
class CV6 {{ public string $tag = 'orig'; public function __destruct() {{ file_put_contents('{clog6}', $this->tag."\\n", FILE_APPEND); }} }}
$GLOBALS['o'] = new CV6(); $GLOBALS['oid'] = spl_object_id($GLOBALS['o']);
""",
            """<?php
$oid = $GLOBALS['oid']; $c = clone $GLOBALS['o']; $c->tag = 'cloned'; $GLOBALS['ch'] = $c;
unset($GLOBALS['o']); $dom = new DOMDocument(); $dom->loadXML('<r>ok</r>'); $GLOBALS['dh'] = $dom;
echo ($oid === spl_object_id($dom) ? 'YES' : 'NO') . ':' . $dom->documentElement->textContent;
""",
            2,
            lambda rs, st, er: (
                all(r['body'] == 'YES:ok' for r in rs) and clog6.exists() and clog6.read_text().splitlines().count('cloned') == 2,
                f"bodies={[r['body'] for r in rs]} cloned_dtors={clog6.read_text().splitlines().count('cloned') if clog6.exists() else 0}/2",
            ),
        )

        # C27-dtor-spawns-obj: __destruct() spawns a new post-snapshot object whose __destruct() MUST also fire!
        slog = td / 'spawn.log'
        run_case(
            'C27-dtor-spawns-obj',
            f"""<?php
class SecondObj {{ public ?self $s = null; public function __destruct() {{ file_put_contents('{slog}', "SECOND\\n", FILE_APPEND); }} }}
class FirstObj {{
    public ?self $s = null;
    public function __destruct() {{
        file_put_contents('{slog}', "FIRST\\n", FILE_APPEND);
        $b = new SecondObj(); $b->s = $b; $GLOBALS['spawned'] = $b;
    }}
}}
$GLOBALS['ok'] = 1;
""",
            """<?php
$a = new FirstObj(); $a->s = $a; $GLOBALS['first'] = $a;
echo 'OK:' . $GLOBALS['ok'];
""",
            2,
            lambda rs, st, er: (
                all(r['body'] == 'OK:1' for r in rs)
                and slog.exists()
                and slog.read_text().splitlines().count('FIRST') == 2
                and slog.read_text().splitlines().count('SECOND') == 2,
                f"log={slog.read_text().splitlines() if slog.exists() else []} (expected 2x FIRST + 2x SECOND)",
            ),
        )

        # C27-dtor-throws: throwing __destruct() MUST NOT skip remaining objects' __destruct()!
        tlog = td / 'throw.log'
        run_case(
            'C27-dtor-throws',
            f"""<?php
class SurvivorObj {{ public ?self $s = null; public function __destruct() {{ file_put_contents('{tlog}', "SURVIVOR\\n", FILE_APPEND); }} }}
class ThrowerObj {{ public ?self $s = null; public function __destruct() {{ file_put_contents('{tlog}', "THROWER\\n", FILE_APPEND); throw new RuntimeException('boom'); }} }}
$GLOBALS['ok'] = 1;
""",
            """<?php
$s = new SurvivorObj(); $s->s = $s; $GLOBALS['s'] = $s;
$t = new ThrowerObj(); $t->s = $t; $GLOBALS['t'] = $t;
echo 'PID=' . getmypid() . ':OK=' . $GLOBALS['ok'];
""",
            2,
            lambda rs, st, er: (
                len(rs) == 2 and rs[0]['body'].startswith('PID=') and rs[0]['body'] == rs[1]['body']
                and tlog.exists()
                and tlog.read_text().splitlines().count('THROWER') == 2
                and tlog.read_text().splitlines().count('SURVIVOR') == 2,
                f"bodies={[r['body'] for r in rs]} log={tlog.read_text().splitlines() if tlog.exists() else []}",
            ),
        )

        # C27-dtor-opens-res: __destruct() opens file resource -> MUST be closed (0 FD growth across 30 reqs!)
        rlog = td / 'dres.log'
        run_case(
            'C27-dtor-opens-res',
            f"""<?php
class ResOpener {{
    public ?self $s = null;
    public function __destruct() {{
        $GLOBALS['dangling_fp'] = fopen('{dummy}', 'r');
        file_put_contents('{rlog}', "OPENED\\n", FILE_APPEND);
    }}
}}
$GLOBALS['ok'] = 1;
""",
            """<?php
$o = new ResOpener(); $o->s = $o; $GLOBALS['o'] = $o;
$pid = getmypid();
$fds = count(scandir("/proc/$pid/fd")) - 2;
echo "$pid:$fds:" . $GLOBALS['ok'];
""",
            20,
            lambda rs, st, er: (
                len(set(r['body'].split(':')[0] for r in rs)) == 1
                and int(rs[-1]['body'].split(':')[1]) == int(rs[3]['body'].split(':')[1])
                and rlog.exists() and len(rlog.read_text().splitlines()) == 20,
                f"pid_set={len(set(r['body'].split(':')[0] for r in rs))} fds(req4->req20)={rs[3]['body'].split(':')[1]}->{rs[-1]['body'].split(':')[1]} opened={len(rlog.read_text().splitlines()) if rlog.exists() else 0}/20",
            ),
        )

        # C27-fatal-recovery: uncaught Error bailout -> worker keeps same PID and intact snapshot on next request!
        b_f = td / 'boot_f.php'; x_f = td / 'idx_f.php'
        b_f.write_text("<?php $GLOBALS['sentinel'] = 'INTACT_27';\n")
        x_f.write_text("<?php if (($_GET['boom'] ?? '0') === '1') { no_such_fn_ck27(); } echo getmypid() . ':' . ($GLOBALS['sentinel'] ?? 'MISSING');\n")
        sock_f = td / 'fat.sock'; ini_f = td / 'fat.ini'; conf_f = td / 'fat.conf'
        ini_f.write_text(f'zend_extension=opcache.so\nopcache.enable=1\nopcache.memory_consumption=64\ndisplay_errors=0\nopcache.snapshot_boot={b_f}\n')
        conf_f.write_text(f'[global]\npid={td}/fat.pid\nerror_log={td}/fat.log\ndaemonize=no\n[www]\n{pool_user_lines()}listen={sock_f}\npm=static\npm.max_children=1\nclear_env=no\n')
        pf = start_fpm(target_fpm, ini_f, conf_f, sock_f)
        rf1 = fcgi_call(str(sock_f), str(x_f), '/idx_f.php', str(td))
        rf2 = fcgi_call(str(sock_f), str(x_f), '/idx_f.php?boom=1', str(td))
        rf3 = fcgi_call(str(sock_f), str(x_f), '/idx_f.php', str(td))
        stop_fpm(pf, log_path=td / 'fat.log')
        fat_ok = (rf1['body'].endswith(':INTACT_27') and rf2['status'] == 500 and rf3['body'] == rf1['body'])
        results['C27-fatal-recovery'] = fat_ok
        print(f"  [{'PASS' if fat_ok else 'FAIL'}] {'C27-fatal-recovery':20s} -> r1={rf1['body']!r} r2_status={rf2['status']} r3={rf3['body']!r}")

        # CK28-6: Non-converging destructor chain (>16 passes) MUST fail-closed recycle worker after flushing response!
        b_nc = td / 'boot_nc.php'; x_nc = td / 'idx_nc.php'
        b_nc.write_text("""<?php
class ChainDtor {
    public int $rem;
    public ?self $cycle = null;
    public function __construct(int $r) { $this->rem = $r; }
    public function __destruct() {
        if ($this->rem > 0) {
            $n = new self($this->rem - 1);
            $n->cycle = $n;
            $GLOBALS['__chain_hold_' . $this->rem] = $n;
        }
    }
}
$GLOBALS['nc_sentinel'] = 'INTACT_28';
""")
        x_nc.write_text("""<?php
if (($_GET['chain'] ?? '0') === '1') {
    $c = new ChainDtor(18);
    $c->cycle = $c;
    $GLOBALS['__chain_root'] = $c;
}
echo getmypid() . ':' . ($GLOBALS['nc_sentinel'] ?? 'MISSING');
""")
        sock_nc = td / 'nc.sock'; ini_nc = td / 'nc.ini'; conf_nc = td / 'nc.conf'; log_nc = td / 'nc.log'
        ini_nc.write_text(f'zend_extension=opcache.so\nopcache.enable=1\nopcache.memory_consumption=64\nopcache.snapshot_boot={b_nc}\n')
        conf_nc.write_text(f'[global]\npid={td}/nc.pid\nerror_log={log_nc}\ndaemonize=no\n[www]\n{pool_user_lines()}listen={sock_nc}\npm=static\npm.max_children=1\nclear_env=no\ncatch_workers_output=yes\ndecorate_workers_output=no\n')
        pnc = start_fpm(target_fpm, ini_nc, conf_nc, sock_nc)
        rnc1 = fcgi_call(str(sock_nc), str(x_nc), '/idx_nc.php?chain=1', str(td))
        time.sleep(0.25)  # allow FPM master to respawn recycled worker
        rnc2 = fcgi_call(str(sock_nc), str(x_nc), '/idx_nc.php', str(td))
        stop_fpm(pnc, log_path=log_nc, allow_fatal_snap=True)
        nc_log = log_nc.read_text(errors='replace') if log_nc.exists() else ''
        pid1 = rnc1['body'].split(':')[0] if ':' in rnc1['body'] else ''
        pid2 = rnc2['body'].split(':')[0] if ':' in rnc2['body'] else ''
        nc_ok = (
            rnc1['ok'] and rnc1['body'].endswith(':INTACT_28')
            and rnc2['ok'] and rnc2['body'].endswith(':INTACT_28')
            and pid1 != '' and pid2 != '' and pid1 != pid2
            and 'did not converge after 16 passes; recycling worker' in nc_log
        )
        results['C28-dtor-nonconverge'] = nc_ok
        print(f"  [{'PASS' if nc_ok else 'FAIL'}] {'C28-dtor-nonconverge':20s} -> pid1={pid1} -> recycled pid2={pid2} logged={'did not converge after 16 passes' in nc_log}")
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
    ap.add_argument('--json-out', default='')
    args = ap.parse_args()

    ab_res, ab_meta = run_autobind_gates(args.stock_fpm, args.target_fpm, args.composer_classloader)
    res = dict(ab_res)
    if not args.autobind_only:
        res.update(run_snapshot_gates(args.target_fpm))

    passed = sum(1 for v in res.values() if v)
    total = len(res)
    print(f'\nCK28 GATE SUMMARY: {passed}/{total} PASSED (universal sanitizer + FPM error-log audit active)')
    if args.json_out:
        Path(args.json_out).write_text(json.dumps({
            'passed': passed,
            'total': total,
            'gates': res,
            'meta': ab_meta,
        }, indent=2))
    if args.expect_pass and passed != total:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
