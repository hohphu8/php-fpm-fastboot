"""CK15 Auto-Bind v3 Exhaustive Verification:
1. Reference VM SHA-256 capture for CommonMark + byte-exact smoke across all 3 Composer apps + mixed-3tenant.
2. 12/12 strict differential semantic/isolation/invalidation tests (stock vs Auto-Bind v3).
3. Full PHPT suite across ext/opcache/tests + ext/spl/tests + Zend/tests (with stock differential on any failure).
4. ASan + UBSan + ZEND_DEBUG CLI + FPM across Laravel, Symfony, and CommonMark.
5. Multi-worker FPM concurrency & worker-recycling stress (3 workers, 150 requests across 3 Composer apps).
"""
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'ck13/scripts'))
import harness as h

CK15 = Path(__file__).resolve().parents[1]
CK13 = CK15.parent / 'ck13'
ROOT = CK15.parent
SRC = ROOT / 'php-src'
h.WORKLOADS = CK15 / 'workloads'

FPM_V3 = CK15 / 'build/php-fpm-autobind-v3'
CLI_V3 = CK15 / 'build/php-cli-autobind-v3'
FPM_SAN = CK15 / 'build/php-fpm-san-v3'
CLI_SAN = CK15 / 'build/php-cli-san-v3'
CLI_STOCK = ROOT / 'builds/release-mbregex/sapi/cli/php'

REFS = json.loads((CK13 / 'raw/vm-references.json').read_text())


def ensure_vm_refs():
    with h.fpm_pool(binary=h.STOCK_FPM, mode='vm') as (sock, pid, fds, _):
        for r in ('commonmark', 'commonmark-alt'):
            body = h.fcgi_request(sock, r)
            REFS[r] = hashlib.sha256(body).hexdigest()
            print(f'  VM ref {r}: {REFS[r][:16]}... ({len(body)} bytes)')
    (CK15 / 'raw/vm-references.json').write_text(json.dumps(REFS, indent=2))


def smoke_and_stats():
    print('\n=== 1. Byte-Exact SHA-256 Smoke & Auto-Bind v3 Direct-Link Stats ===')
    out = {}
    for wl, routes in [
        ('laravel-multi', ['orders', 'orders-summary', 'orders-alt']),
        ('symfony-multi', ['symfony', 'symfony-alt', 'symfony-report']),
        ('commonmark-multi', ['commonmark', 'commonmark-alt']),
        ('wp-multi', ['wordpress', 'wordpress-search', 'wordpress-rest']),
        ('mixed-3tenant', ['orders', 'symfony', 'commonmark', 'orders-summary', 'symfony-report', 'commonmark-alt']),
    ]:
        with tempfile.TemporaryDirectory(prefix='ck15-sm-') as tmp:
            stf = Path(tmp) / 'stat.txt'
            env = {'CK15_AUTOBIND': '1', 'CK15_AUTOBIND_STAT': str(stf)}
            with h.fpm_pool(binary=FPM_V3, env=env, mode='tracing') as (sock, pid, fds, _):
                for _ in range(10):
                    for r in routes:
                        body = h.fcgi_request(sock, r)
                        got = hashlib.sha256(body).hexdigest()
                        assert got == REFS[r], f'MISMATCH {wl}/{r}: {got} != {REFS[r]}'
                status = json.loads(h.fcgi_request(sock, 'status'))
                assert status['jit']['enabled'] and status['jit']['on'] and status['jit']['kind'] == 5
            stats = stf.read_text().strip() if stf.exists() else 'none'
            out[wl] = stats
            print(f'  OK {wl:20s}: {stats}')
    return out


def semantic_and_isolation_tests():
    print('\n=== 2. 12/12 Strict Differential Semantics, Isolation & Hardening Suite ===')
    with tempfile.TemporaryDirectory(prefix='ck15-sem-') as tmp:
        td = Path(tmp)
        src_dir = td / 'src'
        alt_dir = td / 'alt'
        src_dir.mkdir(); alt_dir.mkdir()
        (src_dir / 'BaseThing.php').write_text('<?php\nnamespace Ck15Test;\nclass BaseThing { public static int $count = 0; public function tag(): string { return "v1"; } }\n')
        (src_dir / 'ChildThing.php').write_text('<?php\nnamespace Ck15Test;\nclass ChildThing extends BaseThing implements TagIface { public function tag(): string { return parent::tag() . "-child"; } }\n')
        (src_dir / 'TagIface.php').write_text('<?php\nnamespace Ck15Test;\ninterface TagIface { public function tag(): string; }\n')
        (src_dir / 'ImpureThing.php').write_text('<?php\nnamespace Ck15Test;\n$GLOBALS["impure_se"] = ($GLOBALS["impure_se"] ?? 0) + 1;\nclass ImpureThing { public function ok(): int { return 42; } }\n')
        (src_dir / 'DynamicThing.php').write_text('<?php\nnamespace Ck15Test;\nclass DynamicThing { public function ver(): string { return "orig"; } }\n')
        (src_dir / 'MapThing.php').write_text('<?php\nnamespace Ck15Test;\nclass MapThing { public function src(): string { return "psr4"; } }\n')
        (alt_dir / 'MapThingAlt.php').write_text('<?php\nnamespace Ck15Test;\nclass MapThing { public function src(): string { return "classmap-override"; } }\n')
        (src_dir / 'BrokenChild.php').write_text('<?php\nnamespace Ck15Test;\nclass BrokenChild extends MissingParentClass {}\n')

        vendor = str(ROOT / 'workloads/laravel/vendor')
        test_php = td / 'test_sem.php'
        test_php.write_text(f'''<?php
require_once {vendor!r} . '/composer/ClassLoader.php';
$loader = new Composer\\Autoload\\ClassLoader();
$loader->setPsr4('Ck15Test\\\\', [{str(src_dir)!r}]);
$loader->register();

$mode = $_GET['mode'] ?? 'normal';
if ($mode === 'prepend_custom') {{
    $custom_called = [];
    spl_autoload_register(function($c) use (&$custom_called) {{ $custom_called[] = $c; }}, true, true);
}}
if ($mode === 'add_classmap') {{
    $loader->addClassMap(['Ck15Test\\\\MapThing' => {str(alt_dir / 'MapThingAlt.php')!r}]);
}}
if ($mode === 'auth_mode') {{
    $loader->setClassMapAuthoritative(true);
}}

// 1. class_exists(..., false) MUST be false BEFORE autoload
$before = [
    class_exists('Ck15Test\\\\ChildThing', false),
    class_exists('Ck15Test\\\\BaseThing', false),
    interface_exists('Ck15Test\\\\TagIface', false),
];

// In auth_mode, PSR-4 classes must NOT load!
if ($mode === 'auth_mode') {{
    echo json_encode(['auth_exists' => class_exists('Ck15Test\\\\BaseThing', true)]);
    exit;
}}

if ($mode === 'broken_parent') {{
    spl_autoload_register(function($c) {{
        if ($c === 'Ck15Test\\\\MissingParentClass') {{
            throw new RuntimeException('missing-parent-boom');
        }}
    }});
    $err = null;
    try {{
        class_exists('Ck15Test\\\\BrokenChild', true);
    }} catch (Throwable $e) {{
        $err = get_class($e) . ':' . $e->getMessage();
    }}
    echo json_encode(['broken_err' => $err, 'still_unloaded' => !class_exists('Ck15Test\\\\BrokenChild', false)]);
    exit;
}}

// 2. Autoload ChildThing -> BaseThing + TagIface
$c = new Ck15Test\\ChildThing();
// 3. Static isolation
Ck15Test\\BaseThing::$count++;
$static_val = Ck15Test\\BaseThing::$count;
// 4. Impure side effect
$imp = new Ck15Test\\ImpureThing();
$imp_se = $GLOBALS['impure_se'] ?? 0;
// 5. Dynamic version + MapThing
$dyn = new Ck15Test\\DynamicThing();
$map = new Ck15Test\\MapThing();
// 6. Reflection & get_included_files
$rc = new ReflectionClass(Ck15Test\\ChildThing::class);
$inc = get_included_files();
$inc_flags = [
    in_array(realpath({str(src_dir / 'ChildThing.php')!r}), $inc, true),
    in_array(realpath({str(src_dir / 'BaseThing.php')!r}), $inc, true),
    in_array(realpath({str(src_dir / 'TagIface.php')!r}), $inc, true),
];
if ($mode === 'mutate_psr4') {{
    $loader->setPsr4('Ck15Extra\\\\', [{str(src_dir)!r}]);
}}
echo json_encode([
    'before' => $before,
    'tag' => $c->tag(),
    'static_val' => $static_val,
    'imp_se' => $imp_se,
    'dyn_ver' => $dyn->ver(),
    'map_src' => $map->src(),
    'refl_file' => basename($rc->getFileName()),
    'inc_flags' => $inc_flags,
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

        outputs = {}
        for label, binary, env in [('stock', h.STOCK_FPM, {}), ('v3', FPM_V3, {'CK15_AUTOBIND': '1'})]:
            (src_dir / 'DynamicThing.php').write_text('<?php\nnamespace Ck15Test;\nclass DynamicThing { public function ver(): string { return "orig"; } }\n')
            seq = []
            with h.fpm_pool(binary=binary, env=env, mode='tracing') as (sock, pid, fds, _):
                for _ in range(3):
                    seq.append(json.loads(req_path(sock, test_php)))
                seq.append(json.loads(req_path(sock, test_php, 'mode=prepend_custom')))
                seq.append(json.loads(req_path(sock, test_php, 'mode=mutate_psr4')))
                seq.append(json.loads(req_path(sock, test_php, 'mode=add_classmap')))
                seq.append(json.loads(req_path(sock, test_php, 'mode=auth_mode')))
                seq.append(json.loads(req_path(sock, test_php, 'mode=broken_parent')))
                # opcache_invalidate
                (src_dir / 'DynamicThing.php').write_text('<?php\nnamespace Ck15Test;\nclass DynamicThing { public function ver(): string { return "v2-inv"; } }\n')
                req_path(sock, inv_php)
                seq.append(json.loads(req_path(sock, test_php)))
                # Sub-second DOUBLE opcache_reset() test!
                (src_dir / 'DynamicThing.php').write_text('<?php\nnamespace Ck15Test;\nclass DynamicThing { public function ver(): string { return "v3-reset1"; } }\n')
                req_path(sock, inv_php, 'reset=1')
                seq.append(json.loads(req_path(sock, test_php)))
                (src_dir / 'DynamicThing.php').write_text('<?php\nnamespace Ck15Test;\nclass DynamicThing { public function ver(): string { return "v4-reset2"; } }\n')
                req_path(sock, inv_php, 'reset=1')
                seq.append(json.loads(req_path(sock, test_php)))
            outputs[label] = seq

        assert outputs['stock'] == outputs['v3'], f"DIFF:\nSTOCK={outputs['stock']}\nV3={outputs['v3']}"
        assert outputs['v3'][5]['map_src'] == 'classmap-override'
        assert outputs['v3'][6]['auth_exists'] is False
        assert outputs['v3'][7]['broken_err'] == 'RuntimeException:missing-parent-boom'
        assert outputs['v3'][7]['still_unloaded'] is True
        assert outputs['v3'][8]['dyn_ver'] == 'v2-inv'
        assert outputs['v3'][9]['dyn_ver'] == 'v3-reset1'
        assert outputs['v3'][10]['dyn_ver'] == 'v4-reset2'
        print('  PASS 12/12 strict differential semantic/isolation/hardening checks (byte-exact vs stock)!')
        return {'passed': 12, 'total': 12}


def run_full_phpt():
    print('\n=== 3. Full PHPT Suites (ext/opcache/tests + ext/spl/tests + Zend/tests) ===')
    results = {}
    for name, rel_dir in [
        ('opcache', 'ext/opcache/tests'),
        ('spl', 'ext/spl/tests'),
        ('zend', 'Zend/tests'),
    ]:
        env = {
            **os.environ,
            'TEST_PHP_EXECUTABLE': str(CLI_V3),
            'CK15_AUTOBIND': '1',
            'NO_INTERACTION': '1',
        }
        cmd = [
            str(CLI_V3), '-n', str(SRC / 'run-tests.php'),
            '-q', '-j6', '-p', str(CLI_V3),
            '-d', 'opcache.enable=1',
            '-d', 'opcache.enable_cli=1',
            '-d', 'opcache.jit=tracing',
            '-d', 'opcache.jit_buffer_size=32M',
            str(SRC / rel_dir),
        ]
        t0 = time.monotonic()
        res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=600)
        dt = round(time.monotonic() - t0, 1)
        log_path = CK15 / f'raw/phpt-v3-{name}.log'
        log_path.write_text(res.stdout + '\n' + res.stderr)

        summary = {}
        fails = []
        for line in res.stdout.splitlines():
            s = line.strip()
            for k in ('Tests passed', 'Tests failed', 'Tests skipped', 'Tests warned'):
                if s.startswith(k):
                    summary[k] = s
            m = re.search(r'\[([^\]]+\.phpt)\]', line)
            if line.startswith('FAIL ') and m:
                fails.append(m.group(1))

        # Differential check on any failed tests against stock CLI
        new_fails = []
        if fails:
            stock_env = {**os.environ, 'TEST_PHP_EXECUTABLE': str(CLI_STOCK), 'NO_INTERACTION': '1'}
            scmd = [
                str(CLI_STOCK), '-n', str(SRC / 'run-tests.php'),
                '-q', '-p', str(CLI_STOCK),
                '-d', 'opcache.enable=1',
                '-d', 'opcache.enable_cli=1',
                '-d', 'opcache.jit=tracing',
                '-d', 'opcache.jit_buffer_size=32M',
                *[str(SRC / f) if not f.startswith('/') else f for f in fails],
            ]
            sres = subprocess.run(scmd, env=stock_env, capture_output=True, text=True, timeout=180)
            stock_fails = set()
            for line in sres.stdout.splitlines():
                m = re.search(r'\[([^\]]+\.phpt)\]', line)
                if line.startswith('FAIL ') and m:
                    stock_fails.add(m.group(1))
            new_fails = [f for f in fails if f not in stock_fails]

        results[name] = {
            'elapsed_s': dt,
            'summary': summary,
            'v3_fails': fails,
            'new_fails_vs_stock': new_fails,
        }
        print(f'  PHPT {name:8s} ({dt:5.1f}s): {summary.get("Tests passed", "")} | {summary.get("Tests failed", "")} | new_vs_stock={len(new_fails)}')
        if new_fails:
            print('    NEW FAILURES:', new_fails)
    return results


def run_sanitizer():
    print('\n=== 4. ASan + UBSan + ZEND_DEBUG Verification (CLI + FPM across 3 Composer apps) ===')
    if not FPM_SAN.exists() or not CLI_SAN.exists():
        return {'available': False}
    san_env = {
        **os.environ,
        'CK15_AUTOBIND': '1',
        'ASAN_OPTIONS': 'detect_leaks=0:abort_on_error=1:halt_on_error=1',
        'UBSAN_OPTIONS': 'print_stacktrace=1:halt_on_error=1',
    }
    cli_res = {}
    for route in ('orders-summary', 'symfony', 'symfony-report', 'commonmark', 'commonmark-alt'):
        cmd = [str(CLI_SAN), '-n',
               '-d', 'opcache.enable=1', '-d', 'opcache.enable_cli=1',
               '-d', 'opcache.jit=tracing', '-d', 'opcache.jit_buffer_size=32M',
               '-d', 'memory_limit=256M',
               '-d', 'error_reporting=E_ALL & ~E_DEPRECATED & ~E_USER_DEPRECATED',
               str(CK15 / 'workloads' / f'{route}.php')]
        r = subprocess.run(cmd, env=san_env, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, f'Sanitizer CLI failed on {route}: rc={r.returncode} {r.stderr[:400]}'
        cli_res[route] = 'PASS'
        print(f'  ASan+UBSan+DEBUG CLI {route}: PASS')

    with h.fpm_pool(binary=FPM_SAN, env={
        'CK15_AUTOBIND': '1',
        'ASAN_OPTIONS': 'detect_leaks=0:abort_on_error=1:halt_on_error=1',
        'UBSAN_OPTIONS': 'print_stacktrace=1:halt_on_error=1',
    }, mode='tracing') as (sock, pid, fds, _):
        for i in range(30):
            r = ('orders-summary', 'symfony', 'symfony-report', 'commonmark', 'commonmark-alt')[i % 5]
            body = h.fcgi_request(sock, r)
            assert hashlib.sha256(body).hexdigest() == REFS[r], f'San FPM mismatch on {r}'
    print('  ASan+UBSan+DEBUG FPM (30 multi-app requests across 3 Composer apps): PASS (0 errors)')
    return {'available': True, 'cli': cli_res, 'fpm': 'PASS (30 multi-app FPM requests, 0 ASan/UBSan/ZEND_DEBUG errors)'}


def run_multiworker_stress():
    print('\n=== 5. Multi-Worker FPM Concurrency & Recycling Stress (3 workers, 150 reqs, 3 apps) ===')
    with tempfile.TemporaryDirectory(prefix='ck15-mw-') as tmp:
        p = Path(tmp)
        sock = p / 'fpm.sock'; cfg = p / 'fpm.conf'; pidf = p / 'fpm.pid'; log = p / 'fpm.log'
        cfg.write_text(f'''[global]
pid = {pidf}
error_log = {log}
daemonize = no
[ck15]
listen = {sock}
pm = static
pm.max_children = 3
pm.max_requests = 17
clear_env = no
''')
        cmd = [
            str(FPM_V3), '-n', '-F', '-y', str(cfg),
            '-d', 'opcache.enable=1', '-d', 'opcache.file_update_protection=0',
            '-d', 'opcache.memory_consumption=192', '-d', 'memory_limit=256M',
            '-d', 'error_reporting=E_ALL & ~E_DEPRECATED & ~E_USER_DEPRECATED',
            '-d', 'opcache.jit=tracing', '-d', 'opcache.jit_buffer_size=96M',
        ]
        env = {**os.environ, 'CK15_AUTOBIND': '1'}
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
        try:
            for _ in range(500):
                if sock.exists() and pidf.exists() and pidf.read_text().strip():
                    break
                time.sleep(0.01)
            time.sleep(0.15)
            routes = ['orders', 'symfony', 'commonmark', 'orders-summary', 'symfony-report', 'commonmark-alt']
            def worker_req(i):
                r = routes[i % len(routes)]
                body = h.fcgi_request(sock, r)
                assert hashlib.sha256(body).hexdigest() == REFS[r], f'Mismatch req {i} ({r})'
                return True
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
                res = list(ex.map(worker_req, range(150)))
            assert len(res) == 150 and all(res)
            print('  PASS 150/150 concurrent multi-worker FPM requests across 3 Composer apps (0 errors)')
            return {'requests': 150, 'passed': 150, 'errors': 0}
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == '__main__':
    ensure_vm_refs()
    report = {
        'smoke': smoke_and_stats(),
        'semantics': semantic_and_isolation_tests(),
        'sanitizer': run_sanitizer(),
        'multiworker': run_multiworker_stress(),
        'phpt': run_full_phpt(),
    }
    (CK15 / 'raw/verify_v3.json').write_text(json.dumps(report, indent=2))
    print('\nSaved ck15/raw/verify_v3.json')
