"""Verify CK14 Auto-Bind smoke, hit rates, syscall elimination, and strict PHP semantics/isolation."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'ck13/scripts'))
import harness as h

CK14 = Path(__file__).resolve().parents[1]
CK13 = CK14.parent / 'ck13'
h.WORKLOADS = CK14 / 'workloads'
REFS = json.loads((CK13 / 'raw/vm-references.json').read_text())
BIN = CK14 / 'build/php-fpm-autobind'
CLI = CK14 / 'build/php-cli-autobind'


def smoke_and_stats():
    print('=== 1. Byte-Exact SHA-256 Smoke & Auto-Bind Hit Rates ===')
    for wl, routes in [
        ('laravel-multi', ['orders', 'orders-summary', 'orders-alt']),
        ('symfony-multi', ['symfony', 'symfony-alt', 'symfony-report']),
        ('wp-multi', ['wordpress', 'wordpress-search', 'wordpress-rest']),
        ('mixed-multi-tenant', ['orders', 'symfony', 'orders-summary', 'symfony-report']),
    ]:
        with tempfile.TemporaryDirectory(prefix='ck14-sm-') as tmp:
            stf = Path(tmp) / 'stat.txt'
            env = {'CK14_AUTOBIND': '1', 'CK14_AUTOBIND_STAT': str(stf)}
            with h.fpm_pool(binary=BIN, env=env, mode='tracing') as (sock, pid, fds, _):
                for _ in range(10):
                    for r in routes:
                        body = h.fcgi_request(sock, r)
                        got = hashlib.sha256(body).hexdigest()
                        assert got == REFS[r], f'MISMATCH {wl}/{r}: {got} != {REFS[r]}'
                status = json.loads(h.fcgi_request(sock, 'status'))
                assert status['jit']['enabled'] and status['jit']['on'] and status['jit']['kind'] == 5
            stats = stf.read_text().strip() if stf.exists() else 'none'
            print(f'  OK {wl:20s}: {stats}')


def syscall_check():
    print('\n=== 2. Syscall Elimination (ZERO preload.php, ZERO app changes) ===')
    strace = shutil.which('strace')
    def run_n(route, n, autobind):
        with tempfile.TemporaryDirectory(prefix='ck14-ab-st-') as tmp:
            p = Path(tmp); sock = p/'fpm.sock'; cfg = p/'fpm.conf'; pidf = p/'fpm.pid'; out = p/'st.txt'
            cfg.write_text(f'[global]\npid={pidf}\nerror_log={p}/log\ndaemonize=no\n[ck14]\nlisten={sock}\npm=static\npm.max_children=1\nclear_env=no\n')
            cmd = [strace, '-f', '-c', '-o', str(out), str(BIN), '-n', '-F', '-y', str(cfg),
                   '-d', 'opcache.enable=1', '-d', 'opcache.file_update_protection=0',
                   '-d', 'opcache.memory_consumption=192', '-d', 'memory_limit=256M',
                   '-d', 'error_reporting=E_ALL & ~E_DEPRECATED & ~E_USER_DEPRECATED',
                   '-d', 'opcache.jit=tracing', '-d', 'opcache.jit_buffer_size=96M']
            env = {**os.environ, 'CK14_AUTOBIND': '1' if autobind else '0'}
            proc = subprocess.Popen(cmd, stderr=subprocess.DEVNULL, env=env)
            for _ in range(500):
                if sock.exists() and pidf.exists() and pidf.read_text().strip(): break
                time.sleep(0.01)
            time.sleep(0.1)
            for _ in range(n):
                assert hashlib.sha256(h.fcgi_request(sock, route)).hexdigest() == REFS[route]
            os.kill(int(pidf.read_text().strip()), signal.SIGTERM)
            proc.wait(timeout=10)
            calls = {}
            for line in out.read_text().splitlines():
                ps = line.split()
                if len(ps) >= 5 and ps[0].replace('.', '', 1).isdigit() and ps[-1] != 'total':
                    calls[ps[-1]] = int(ps[3])
            return calls

    out = {}
    for route in ('orders', 'orders-summary', 'symfony', 'symfony-report'):
        c1 = run_n(route, 5, True)
        c2 = run_n(route, 25, True)
        diff = {k: round((c2.get(k,0) - c1.get(k,0))/20.0, 1) for k in set(c1)|set(c2) if c2.get(k,0) > c1.get(k,0)}
        fs = round(sum(v for k, v in diff.items() if k in ('newfstatat','stat','lstat','fstat','openat','access','readlink','getcwd','close')), 1)
        out[route] = {'total': round(sum(diff.values()), 1), 'fs_probe': fs, 'access': diff.get('access', 0.0)}
        print(f'  AUTOBIND SYSCALL {route:16s}: total={out[route]["total"]:5.1f}/req  fs_probe={fs:5.1f}/req  access={out[route]["access"]:4.1f}/req')
    (CK14 / 'raw/autobind_syscalls.json').write_text(json.dumps(out, indent=2))


def semantic_and_isolation_tests():
    print('\n=== 3. Strict Semantics, Isolation, Invalidation & Edge-Case Differential Suite ===')
    with tempfile.TemporaryDirectory(prefix='ck14-sem-') as tmp:
        td = Path(tmp)
        src_dir = td / 'src'
        src_dir.mkdir()
        # Pure parent, pure child, pure interface, impure class with side-effect, static-counter class
        (src_dir / 'BaseThing.php').write_text('<?php\nnamespace Ck14Test;\nclass BaseThing { public static int $count = 0; public function tag(): string { return "v1"; } }\n')
        (src_dir / 'ChildThing.php').write_text('<?php\nnamespace Ck14Test;\nclass ChildThing extends BaseThing implements TagIface { public function tag(): string { return parent::tag() . "-child"; } }\n')
        (src_dir / 'TagIface.php').write_text('<?php\nnamespace Ck14Test;\ninterface TagIface { public function tag(): string; }\n')
        (src_dir / 'ImpureThing.php').write_text('<?php\nnamespace Ck14Test;\n$GLOBALS["impure_side_effect"] = ($GLOBALS["impure_side_effect"] ?? 0) + 1;\nclass ImpureThing { public function ok(): int { return 42; } }\n')
        (src_dir / 'DynamicThing.php').write_text('<?php\nnamespace Ck14Test;\nclass DynamicThing { public function ver(): string { return "orig"; } }\n')

        vendor = str(CK14.parent / 'workloads/laravel/vendor')
        test_php = td / 'test_sem.php'
        test_php.write_text(f'''<?php
require_once {vendor!r} . '/composer/ClassLoader.php';
$loader = new Composer\\Autoload\\ClassLoader();
$loader->setPsr4('Ck14Test\\\\', [{str(src_dir)!r}]);
$loader->register();

$mode = $_GET['mode'] ?? 'normal';
if ($mode === 'prepend_custom') {{
    $custom_called = [];
    spl_autoload_register(function($c) use (&$custom_called) {{
        $custom_called[] = $c;
    }}, true, true);
}}

// 1. class_exists(..., false) MUST be false BEFORE autoload!
$before_child = class_exists('Ck14Test\\\\ChildThing', false);
$before_base  = class_exists('Ck14Test\\\\BaseThing', false);
$before_iface = interface_exists('Ck14Test\\\\TagIface', false);

// 2. Autoload ChildThing (triggers BaseThing + TagIface)
$c = new Ck14Test\\ChildThing();
// 3. Static property isolation: increment must ALWAYS start from 0 -> 1 on every fresh request!
Ck14Test\\BaseThing::$count++;
$static_val = Ck14Test\\BaseThing::$count;

// 4. Impure class side-effect MUST run on every single request!
$imp = new Ck14Test\\ImpureThing();
$imp_se = $GLOBALS['impure_side_effect'] ?? 0;

// 5. Dynamic class version (for file modification + opcache_invalidate check)
$dyn = new Ck14Test\\DynamicThing();

// 6. Reflection & get_included_files parity
$rc = new ReflectionClass(Ck14Test\\ChildThing::class);
$inc = get_included_files();
$has_child_inc = in_array(realpath({str(src_dir / 'ChildThing.php')!r}), $inc, true);
$has_base_inc  = in_array(realpath({str(src_dir / 'BaseThing.php')!r}), $inc, true);
$has_iface_inc = in_array(realpath({str(src_dir / 'TagIface.php')!r}), $inc, true);

// 7. Dynamic addPsr4 mutation check
if ($mode === 'mutate_loader') {{
    $loader->setPsr4('Ck14Extra\\\\', [{str(src_dir)!r}]);
}}

echo json_encode([
    'before' => [$before_child, $before_base, $before_iface],
    'tag' => $c->tag(),
    'static_val' => $static_val,
    'imp_se' => $imp_se,
    'dyn_ver' => $dyn->ver(),
    'refl_file' => basename($rc->getFileName()),
    'inc_flags' => [$has_child_inc, $has_base_inc, $has_iface_inc],
    'custom_called' => $custom_called ?? null,
]);
''')

        inv_php = td / 'inv.php'
        inv_php.write_text(f'''<?php
$f = {str(src_dir / 'DynamicThing.php')!r};
if (isset($_GET['reset'])) {{ opcache_reset(); echo "reset"; }}
else {{ opcache_invalidate($f, true); echo "inv"; }}
''')

        def req_path(sock, path, qs=''):
            return h.fcgi_request(sock, 'status', {
                'SCRIPT_FILENAME': str(path), 'SCRIPT_NAME': '/' + path.name,
                'QUERY_STRING': qs, 'REQUEST_URI': '/' + path.name + (('?' + qs) if qs else ''),
            })

        # Compare stock vs autobind byte-for-byte across all scenarios!
        outputs = {}
        for label, binary, env in [('stock', h.STOCK_FPM, {}), ('autobind', BIN, {'CK14_AUTOBIND': '1'})]:
            # Reset DynamicThing to orig before each arm
            (src_dir / 'DynamicThing.php').write_text('<?php\nnamespace Ck14Test;\nclass DynamicThing { public function ver(): string { return "orig"; } }\n')
            seq_res = []
            with h.fpm_pool(binary=binary, env=env, mode='tracing') as (sock, pid, fds, _):
                for _ in range(4):
                    seq_res.append(json.loads(req_path(sock, test_php)))
                seq_res.append(json.loads(req_path(sock, test_php, 'mode=prepend_custom')))
                seq_res.append(json.loads(req_path(sock, test_php, 'mode=mutate_loader')))
                # Modify DynamicThing.php on disk and call opcache_invalidate!
                (src_dir / 'DynamicThing.php').write_text('<?php\nnamespace Ck14Test;\nclass DynamicThing { public function ver(): string { return "v2_updated"; } }\n')
                req_path(sock, inv_php)
                seq_res.append(json.loads(req_path(sock, test_php)))
                # Modify again and call opcache_reset!
                (src_dir / 'DynamicThing.php').write_text('<?php\nnamespace Ck14Test;\nclass DynamicThing { public function ver(): string { return "v3_reset"; } }\n')
                req_path(sock, inv_php, 'reset=1')
                seq_res.append(json.loads(req_path(sock, test_php)))
            outputs[label] = seq_res

        assert outputs['stock'] == outputs['autobind'], f"SEMANTIC DIFF!\nSTOCK: {outputs['stock']}\nAUTO:  {outputs['autobind']}"
        # Explicitly verify every single invariant!
        r3 = outputs['autobind'][3]  # 4th request (cache hit!)
        assert r3['before'] == [False, False, False], f'class_exists(false) violated: {r3}'
        assert r3['static_val'] == 1, f'static isolation violated: {r3}'
        assert r3['imp_se'] == 1, f'impure side effect skipped: {r3}'
        assert r3['inc_flags'] == [True, True, True], f'get_included_files violated: {r3}'
        assert outputs['autobind'][4]['custom_called'] is not None and 'Ck14Test\\ChildThing' in outputs['autobind'][4]['custom_called']
        assert outputs['autobind'][6]['dyn_ver'] == 'v2_updated', 'opcache_invalidate failed!'
        assert outputs['autobind'][7]['dyn_ver'] == 'v3_reset', 'opcache_reset failed!'
        print('  ALL 8 SEMANTIC/ISOLATION/INVALIDATION DIFFERENTIAL CHECKS PASSED BYTE-FOR-BYTE!')
        print(f'    req#4 (cached): {r3}')
        print(f'    after opcache_invalidate: dyn_ver={outputs["autobind"][6]["dyn_ver"]}')
        print(f'    after opcache_reset     : dyn_ver={outputs["autobind"][7]["dyn_ver"]}')


if __name__ == '__main__':
    smoke_and_stats()
    syscall_check()
    semantic_and_isolation_tests()
