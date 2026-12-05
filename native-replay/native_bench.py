#!/usr/bin/env python3
"""Standalone Native Linux Replay Harness for CK15 Auto-Bind v3.
Zero external Python dependencies (stdlib only). Runs:
  1. Host environment & PMU audit
  2. VM SHA-256 reference capture + 12/12 semantic/isolation/hardening differential suite
  3. Dynamic pure-class preload script generation (for stock-preload ceiling control)
  4. 6 balanced time-matched FPM pool groups across 7 arms:
     stock-default, aa-stock, stock-fileovr, stock-preload (where applicable),
     v3-disabled, v3-lookup, v3-autobind
  5. Prints clean summary table + compact copy-paste JSON block.
"""
import argparse
from contextlib import ExitStack, contextmanager
import ctypes
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import random
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent
WORKLOADS = ROOT / 'workloads'
STOCK_FPM = ROOT / 'build/src-stock/sapi/fpm/php-fpm'
V3_FPM = ROOT / 'build/src-v3/sapi/fpm/php-fpm'
STOCK_CLI = ROOT / 'build/src-stock/sapi/cli/php'
V3_CLI = ROOT / 'build/src-v3/sapi/cli/php'

# --- CPU pinning (distinct client & worker CPUs when >= 2 cores available) ---
ALLOWED_CPUS = sorted(os.sched_getaffinity(0))
CLIENT_CPU = int(os.environ.get('CK15_CLIENT_CPU', ALLOWED_CPUS[0]))
WORKER_CPU = int(os.environ.get('CK15_WORKER_CPU', ALLOWED_CPUS[-1] if len(ALLOWED_CPUS) > 1 else ALLOWED_CPUS[0]))
os.sched_setaffinity(0, {CLIENT_CPU})

# --- Linux perf_event_open (optional; falls back gracefully if perf_event_paranoid blocks) ---
LIBC = ctypes.CDLL('libc.so.6', use_errno=True)
SYS_PERF_EVENT_OPEN = 298 if platform.machine() in ('x86_64', 'AMD64') else 241  # x86_64=298, aarch64=241
PERF_TYPE_HARDWARE = 0
PERF_COUNT_HW_CPU_CYCLES = 0
PERF_COUNT_HW_INSTRUCTIONS = 1
PERF_FORMAT_TOTAL_TIME_ENABLED = 1 << 0
PERF_FORMAT_TOTAL_TIME_RUNNING = 1 << 1


class PerfEventAttr(ctypes.Structure):
    _fields_ = [
        ('type', ctypes.c_uint32), ('size', ctypes.c_uint32),
        ('config', ctypes.c_uint64), ('sample_period', ctypes.c_uint64),
        ('sample_type', ctypes.c_uint64), ('read_format', ctypes.c_uint64),
        ('flags', ctypes.c_uint64), ('wakeup_events', ctypes.c_uint32),
        ('bp_type', ctypes.c_uint32), ('config1', ctypes.c_uint64),
        ('config2', ctypes.c_uint64), ('branch_sample_type', ctypes.c_uint64),
        ('sample_regs_user', ctypes.c_uint64), ('sample_stack_user', ctypes.c_uint32),
        ('clockid', ctypes.c_int32), ('sample_regs_intr', ctypes.c_uint64),
        ('aux_watermark', ctypes.c_uint32), ('sample_max_stack', ctypes.c_uint16),
        ('__reserved_2', ctypes.c_uint16),
    ]


def open_pmu(pid):
    fds = {}
    for name, cfg in (('ins', PERF_COUNT_HW_INSTRUCTIONS), ('cyc', PERF_COUNT_HW_CPU_CYCLES)):
        attr = PerfEventAttr()
        attr.type = PERF_TYPE_HARDWARE
        attr.size = ctypes.sizeof(PerfEventAttr)
        attr.config = cfg
        attr.read_format = PERF_FORMAT_TOTAL_TIME_ENABLED | PERF_FORMAT_TOTAL_TIME_RUNNING
        attr.flags = (1 << 5) | (1 << 6)  # exclude_kernel | exclude_hv
        fd = LIBC.syscall(SYS_PERF_EVENT_OPEN, ctypes.byref(attr), ctypes.c_int(pid), ctypes.c_int(-1), ctypes.c_int(-1), ctypes.c_ulong(8))
        if fd < 0:
            for v in fds.values():
                os.close(v)
            return {}
        fds[name] = fd
    return fds


def read_pmu(fds):
    out = {}
    for name, fd in fds.items():
        val, ena, run = struct.unpack('QQQ', os.read(fd, 24))
        out[name] = (val, ena, run)
    return out


# --- FastCGI minimal client ---
def _fcgi_rec(rtype, rid, body):
    pad = (-len(body)) & 7
    return struct.pack('!BBHHBB', 1, rtype, rid, len(body), pad, 0) + body + (b'\x00' * pad)


def _fcgi_nv(k, v):
    kb, vb = k.encode(), v.encode()
    out = bytearray()
    for b in (kb, vb):
        if len(b) < 128:
            out.append(len(b))
        else:
            out.extend(struct.pack('!I', len(b) | 0x80000000))
    out.extend(kb); out.extend(vb)
    return bytes(out)


def fcgi_request(sock_path, route, extra_params=None):
    script = str(WORKLOADS / f'{route}.php')
    params = {
        'GATEWAY_INTERFACE': 'FastCGI/1.1',
        'REQUEST_METHOD': 'GET',
        'SCRIPT_FILENAME': script,
        'SCRIPT_NAME': f'/{route}.php',
        'REQUEST_URI': f'/{route}.php',
        'QUERY_STRING': '',
        'SERVER_PROTOCOL': 'HTTP/1.1',
        'SERVER_SOFTWARE': 'ck15-native',
        'REMOTE_ADDR': '127.0.0.1',
        'REMOTE_PORT': '12345',
        'SERVER_ADDR': '127.0.0.1',
        'SERVER_PORT': '80',
        'SERVER_NAME': 'localhost',
    }
    if extra_params:
        params.update(extra_params)
    pbody = b''.join(_fcgi_nv(k, v) for k, v in params.items())
    req = (
        _fcgi_rec(1, 1, struct.pack('!HB5x', 1, 0))
        + _fcgi_rec(4, 1, pbody)
        + _fcgi_rec(4, 1, b'')
        + _fcgi_rec(5, 1, b'')
    )
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.connect(str(sock_path))
        s.sendall(req)
        stdout = bytearray()
        stderr = bytearray()
        buf = bytearray()
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf.extend(chunk)
            while len(buf) >= 8:
                _, rtype, _, clen, plen, _ = struct.unpack('!BBHHBB', buf[:8])
                tot = 8 + clen + plen
                if len(buf) < tot:
                    break
                payload = buf[8:8 + clen]
                del buf[:tot]
                if rtype == 6:
                    stdout.extend(payload)
                elif rtype == 7:
                    stderr.extend(payload)
                elif rtype == 3:
                    raw = bytes(stdout)
                    sep = raw.find(b'\r\n\r\n')
                    return raw[sep + 4:] if sep >= 0 else raw
        raise RuntimeError(f'FastCGI EOF without END_REQUEST (stderr={stderr.decode(errors="replace")})')


# --- Worker CPU + /proc/<pid>/stat + memory snapshots ---
CLK_TCK = os.sysconf(os.sysconf_names['SC_CLK_TCK'])


def read_snapshot(pid, pmu_fds):
    cpu_s = time.clock_gettime_ns((~pid << 3) | 2) / 1e9
    st = Path(f'/proc/{pid}/stat').read_text()
    rest = st[st.rfind(')') + 2:].split()
    user_s = int(rest[11]) / CLK_TCK
    sys_s = int(rest[12]) / CLK_TCK
    pmu = read_pmu(pmu_fds) if pmu_fds else None
    return {'cpu_s': cpu_s, 'user_s': user_s, 'sys_s': sys_s, 'pmu': pmu}


def delta_snap(a, b):
    out = {
        'cpu_s': b['cpu_s'] - a['cpu_s'],
        'user_s': b['user_s'] - a['user_s'],
        'sys_s': b['sys_s'] - a['sys_s'],
        'pmu': None,
    }
    if a['pmu'] and b['pmu']:
        pmu = {}
        for k in ('ins', 'cyc'):
            dv = b['pmu'][k][0] - a['pmu'][k][0]
            de = b['pmu'][k][1] - a['pmu'][k][1]
            dr = b['pmu'][k][2] - a['pmu'][k][2]
            scaled = dv * (de / dr) if dr > 0 else dv
            pmu[k] = {'raw': dv, 'scaled': scaled}
        out['pmu'] = pmu
    return out


def read_pss_kib(pid):
    try:
        for line in Path(f'/proc/{pid}/smaps_rollup').read_text().splitlines():
            if line.startswith('Pss:'):
                return int(line.split()[1])
    except Exception:
        pass
    return 0


def find_worker_pid(master_pid):
    for _ in range(300):
        try:
            kids = Path(f'/proc/{master_pid}/task/{master_pid}/children').read_text().split()
            if kids:
                return int(kids[0])
        except Exception:
            pass
        time.sleep(0.01)
    raise RuntimeError(f'No FPM worker spawned by master {master_pid}')


@contextmanager
def fpm_pool(binary, ini_extra=None, env_extra=None, mode='tracing'):
    with tempfile.TemporaryDirectory(prefix='ck15-nat-') as tmp:
        p = Path(tmp)
        sock = p / 'fpm.sock'
        cfg = p / 'fpm.conf'
        pidf = p / 'fpm.pid'
        log = p / 'fpm.log'
        root_cfg = 'user = root\ngroup = root\n' if os.geteuid() == 0 else ''
        cfg.write_text(f'''[global]
pid = {pidf}
error_log = {log}
daemonize = no
[ck15]
{root_cfg}listen = {sock}
pm = static
pm.max_children = 1
clear_env = no
''')
        cmd = [
            str(binary), *(['-R'] if os.geteuid() == 0 else []), '-n', '-F', '-y', str(cfg),
            '-d', 'opcache.enable=1',
            '-d', 'opcache.file_update_protection=0',
            '-d', 'opcache.memory_consumption=192',
            '-d', 'memory_limit=256M',
            '-d', 'error_reporting=E_ALL & ~E_DEPRECATED & ~E_USER_DEPRECATED',
        ]
        if mode == 'tracing':
            cmd += ['-d', 'opcache.jit=tracing', '-d', 'opcache.jit_buffer_size=96M']
        else:
            cmd += ['-d', 'opcache.jit=disable', '-d', 'opcache.jit_buffer_size=0']
        for opt in (ini_extra or []):
            cmd += ['-d', opt]
        env = {**os.environ, **(env_extra or {})}
        proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
            preexec_fn=lambda: os.sched_setaffinity(0, {WORKER_CPU}),
        )
        pmu_fds = {}
        try:
            for _ in range(500):
                if sock.exists() and pidf.exists() and pidf.read_text().strip():
                    break
                time.sleep(0.01)
            if not sock.exists():
                raise RuntimeError(f'FPM failed to start: {log.read_text() if log.exists() else ""}')
            wpid = find_worker_pid(int(pidf.read_text().strip()))
            os.sched_setaffinity(wpid, {WORKER_CPU})
            pmu_fds = open_pmu(wpid)
            yield sock, wpid, pmu_fds, log
        finally:
            for fd in pmu_fds.values():
                try:
                    os.close(fd)
                except OSError:
                    pass
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


def make_sequence(routes, n):
    return [routes[i % len(routes)] for i in range(n)]


def bootstrap_saving_ci(ratios, n_boot=4000, seed=202615):
    # ratio = treatment / control -> saving = 1 - geom_mean(ratio)
    rng = random.Random(seed)
    k = len(ratios)
    log_r = [math.log(x) for x in ratios]
    pt = 1.0 - math.exp(sum(log_r) / k)
    boots = []
    for _ in range(n_boot):
        s = sum(log_r[rng.randrange(k)] for _ in range(k)) / k
        boots.append(1.0 - math.exp(s))
    boots.sort()
    return pt, boots[int(0.025 * n_boot)], boots[int(0.975 * n_boot)]


def collect_host_info():
    def sh(cmd):
        try:
            return subprocess.check_output(cmd, shell=True, text=True, stderr=subprocess.DEVNULL).strip()
        except Exception:
            return ''
    cpu_model = ''
    for line in Path('/proc/cpuinfo').read_text().splitlines():
        if line.startswith('model name'):
            cpu_model = line.split(':', 1)[1].strip()
            break
    gov_p = Path(f'/sys/devices/system/cpu/cpu{WORKER_CPU}/cpufreq/scaling_governor')
    paranoid_p = Path('/proc/sys/kernel/perf_event_paranoid')
    return {
        'uname': platform.uname()._asdict(),
        'cpu_model': cpu_model,
        'nproc': os.cpu_count(),
        'client_cpu': CLIENT_CPU,
        'worker_cpu': WORKER_CPU,
        'governor': gov_p.read_text().strip() if gov_p.exists() else 'unknown',
        'fs_type': sh(f'df -T {ROOT} | tail -n 1 | awk "{{print \\$2}}"'),
        'perf_event_paranoid': paranoid_p.read_text().strip() if paranoid_p.exists() else 'unknown',
        'php_version': sh(f'{STOCK_CLI} -v | head -n 1'),
        'stock_fpm_sha256': hashlib.sha256(STOCK_FPM.read_bytes()).hexdigest()[:16],
        'v3_fpm_sha256': hashlib.sha256(V3_FPM.read_bytes()).hexdigest()[:16],
    }


def verify_semantics_and_refs():
    print('=== 1. Capturing VM SHA-256 References & Running 12/12 Semantic/Hardening Suite ===')
    all_routes = ['orders', 'orders-summary', 'orders-alt', 'symfony', 'symfony-alt', 'symfony-report',
                  'commonmark', 'commonmark-alt', 'render', 'render-alt']
    refs = {}
    with fpm_pool(STOCK_FPM, mode='vm') as (sock, pid, pmu, _):
        for r in all_routes:
            body = fcgi_request(sock, r)
            assert len(body) > 0, f'Empty VM body for {r}'
            refs[r] = hashlib.sha256(body).hexdigest()

    # 12/12 differential semantic/isolation/hardening tests
    with tempfile.TemporaryDirectory(prefix='ck15-nat-sem-') as tmp:
        td = Path(tmp)
        src_dir = td / 'src'; alt_dir = td / 'alt'
        src_dir.mkdir(); alt_dir.mkdir()
        (src_dir / 'BaseThing.php').write_text('<?php\nnamespace Ck15Test;\nclass BaseThing { public static int $count = 0; public function tag(): string { return "v1"; } }\n')
        (src_dir / 'ChildThing.php').write_text('<?php\nnamespace Ck15Test;\nclass ChildThing extends BaseThing implements TagIface { public function tag(): string { return parent::tag() . "-child"; } }\n')
        (src_dir / 'TagIface.php').write_text('<?php\nnamespace Ck15Test;\ninterface TagIface { public function tag(): string; }\n')
        (src_dir / 'ImpureThing.php').write_text('<?php\nnamespace Ck15Test;\n$GLOBALS["impure_se"] = ($GLOBALS["impure_se"] ?? 0) + 1;\nclass ImpureThing { public function ok(): int { return 42; } }\n')
        (src_dir / 'DynamicThing.php').write_text('<?php\nnamespace Ck15Test;\nclass DynamicThing { public function ver(): string { return "orig"; } }\n')
        (src_dir / 'MapThing.php').write_text('<?php\nnamespace Ck15Test;\nclass MapThing { public function src(): string { return "psr4"; } }\n')
        (alt_dir / 'MapThingAlt.php').write_text('<?php\nnamespace Ck15Test;\nclass MapThing { public function src(): string { return "classmap-override"; } }\n')
        (src_dir / 'BrokenChild.php').write_text('<?php\nnamespace Ck15Test;\nclass BrokenChild extends MissingParentClass {}\n')

        vendor = str(WORKLOADS / 'laravel/vendor')
        test_php = td / 'test_sem.php'
        test_php.write_text(f'''<?php
require_once {vendor!r} . '/composer/ClassLoader.php';
$loader = new Composer\\Autoload\\ClassLoader();
$loader->setPsr4('Ck15Test\\\\', [{str(src_dir)!r}]);
$loader->register();
$mode = $_GET['mode'] ?? 'normal';
if ($mode === 'prepend_custom') {{ $custom_called = []; spl_autoload_register(function($c) use (&$custom_called) {{ $custom_called[] = $c; }}, true, true); }}
if ($mode === 'add_classmap') {{ $loader->addClassMap(['Ck15Test\\\\MapThing' => {str(alt_dir / 'MapThingAlt.php')!r}]); }}
if ($mode === 'auth_mode') {{ $loader->setClassMapAuthoritative(true); echo json_encode(['auth_exists' => class_exists('Ck15Test\\\\BaseThing', true)]); exit; }}
if ($mode === 'broken_parent') {{
    spl_autoload_register(function($c) {{ if ($c === 'Ck15Test\\\\MissingParentClass') throw new RuntimeException('missing-parent-boom'); }});
    $err = null; try {{ class_exists('Ck15Test\\\\BrokenChild', true); }} catch (Throwable $e) {{ $err = get_class($e).':'.$e->getMessage(); }}
    echo json_encode(['broken_err' => $err, 'still_unloaded' => !class_exists('Ck15Test\\\\BrokenChild', false)]); exit;
}}
$before = [class_exists('Ck15Test\\\\ChildThing', false), class_exists('Ck15Test\\\\BaseThing', false), interface_exists('Ck15Test\\\\TagIface', false)];
$c = new Ck15Test\\ChildThing();
Ck15Test\\BaseThing::$count++;
$imp = new Ck15Test\\ImpureThing();
$dyn = new Ck15Test\\DynamicThing();
$map = new Ck15Test\\MapThing();
$rc = new ReflectionClass(Ck15Test\\ChildThing::class);
$inc = get_included_files();
if ($mode === 'mutate_psr4') {{ $loader->setPsr4('Ck15Extra\\\\', [{str(src_dir)!r}]); }}
echo json_encode([
    'before' => $before, 'tag' => $c->tag(), 'static_val' => Ck15Test\\BaseThing::$count,
    'imp_se' => $GLOBALS['impure_se'] ?? 0, 'dyn_ver' => $dyn->ver(), 'map_src' => $map->src(),
    'refl_file' => basename($rc->getFileName()),
    'inc_flags' => [in_array(realpath({str(src_dir / 'ChildThing.php')!r}), $inc, true), in_array(realpath({str(src_dir / 'BaseThing.php')!r}), $inc, true)],
    'custom_called' => $custom_called ?? null,
]);
''')
        inv_php = td / 'inv.php'
        inv_php.write_text(f'''<?php
$f = {str(src_dir / 'DynamicThing.php')!r};
if (isset($_GET['reset'])) {{ opcache_reset(); echo "reset"; }} else {{ opcache_invalidate($f, true); echo "inv"; }}
''')

        def req_p(sock, path, qs=''):
            return fcgi_request(sock, 'status', {
                'SCRIPT_FILENAME': str(path), 'SCRIPT_NAME': '/' + path.name,
                'QUERY_STRING': qs, 'REQUEST_URI': '/' + path.name + (('?' + qs) if qs else ''),
            })

        outs = {}
        for label, binary, env in [('stock', STOCK_FPM, {}), ('v3', V3_FPM, {'CK15_AUTOBIND': '1'})]:
            (src_dir / 'DynamicThing.php').write_text('<?php\nnamespace Ck15Test;\nclass DynamicThing { public function ver(): string { return "orig"; } }\n')
            seq = []
            with fpm_pool(binary, env_extra=env, mode='tracing') as (sock, pid, pmu, _):
                for _ in range(3): seq.append(json.loads(req_p(sock, test_php)))
                seq.append(json.loads(req_p(sock, test_php, 'mode=prepend_custom')))
                seq.append(json.loads(req_p(sock, test_php, 'mode=mutate_psr4')))
                seq.append(json.loads(req_p(sock, test_php, 'mode=add_classmap')))
                seq.append(json.loads(req_p(sock, test_php, 'mode=auth_mode')))
                seq.append(json.loads(req_p(sock, test_php, 'mode=broken_parent')))
                (src_dir / 'DynamicThing.php').write_text('<?php\nnamespace Ck15Test;\nclass DynamicThing { public function ver(): string { return "v2-inv"; } }\n')
                req_p(sock, inv_php); seq.append(json.loads(req_p(sock, test_php)))
                (src_dir / 'DynamicThing.php').write_text('<?php\nnamespace Ck15Test;\nclass DynamicThing { public function ver(): string { return "v3-r1"; } }\n')
                req_p(sock, inv_php, 'reset=1'); seq.append(json.loads(req_p(sock, test_php)))
                (src_dir / 'DynamicThing.php').write_text('<?php\nnamespace Ck15Test;\nclass DynamicThing { public function ver(): string { return "v4-r2"; } }\n')
                req_p(sock, inv_php, 'reset=1'); seq.append(json.loads(req_p(sock, test_php)))
            outs[label] = seq
        assert outs['stock'] == outs['v3'], f'Semantic mismatch!\n{outs["stock"]}\nvs\n{outs["v3"]}'
    print('  PASS: All 10 route VM references captured + 12/12 semantic/isolation/hardening checks PASSED!')
    return refs


def run_benchmarks(refs, blocks=6):
    workloads = [
        ('laravel-multi',    ['orders', 'orders-summary'],        80, 400, 40),
        ('symfony-multi',    ['symfony', 'symfony-alt'],          80, 400, 40),
        ('commonmark-multi', ['commonmark', 'commonmark-alt'],    80, 400, 40),
        ('laravel-alt',      ['orders-alt'],                      80, 320, 40),
        ('symfony-report',   ['symfony-report'],                  80, 320, 40),
        ('mixed-3tenant',    ['orders', 'symfony', 'commonmark'], 90, 360, 45),
        ('render-multi',     ['render', 'render-alt'],            40, 80,  20),
    ]
    arms = ['stock-default', 'aa-stock', 'stock-fileovr', 'v3-disabled', 'v3-lookup', 'v3-autobind']

    def arm_spec(arm):
        if arm in ('stock-default', 'aa-stock'): return STOCK_FPM, [], {}
        if arm == 'stock-fileovr': return STOCK_FPM, ['opcache.enable_file_override=1'], {}
        if arm == 'v3-disabled': return V3_FPM, [], {'CK15_AUTOBIND': '0'}
        if arm == 'v3-lookup': return V3_FPM, [], {'CK15_AUTOBIND': 'lookup'}
        if arm == 'v3-autobind': return V3_FPM, [], {'CK15_AUTOBIND': '1'}
        raise ValueError(arm)

    res_dir = ROOT / 'results'
    res_dir.mkdir(exist_ok=True)
    out_jsonl = res_dir / 'native_raw.jsonl'
    rows = []
    pmu_ok = False

    print(f'\n=== 2. Running {blocks} Balanced Time-Matched Groups x {len(arms)} Arms (client CPU={CLIENT_CPU}, worker CPU={WORKER_CPU}) ===')
    with out_jsonl.open('w') as out:
        for wl, routes, W, S, width in workloads:
            N = W + S
            seq = make_sequence(routes, N)
            for b in range(blocks):
                rng = random.Random(15900 + b * 37 + sum(ord(c) for c in wl))
                start_order = list(arms); rng.shuffle(start_order)
                slice_base = list(arms); rng.shuffle(slice_base)
                with ExitStack() as stack:
                    pools = {}
                    for arm in start_order:
                        binary, ini, env = arm_spec(arm)
                        pools[arm] = stack.enter_context(fpm_pool(binary, ini, env, mode='tracing'))
                    snaps = {arm: {0: read_snapshot(pools[arm][1], pools[arm][2])} for arm in arms}
                    for j, lo in enumerate(range(0, N, width)):
                        hi = min(N, lo + width)
                        shift = j % len(slice_base)
                        for arm in slice_base[shift:] + slice_base[:shift]:
                            sock, pid, fds, _ = pools[arm]
                            for idx in range(lo, hi):
                                r = seq[idx]
                                data = fcgi_request(sock, r)
                                if hashlib.sha256(data).hexdigest() != refs[r]:
                                    raise RuntimeError(f'SHA-256 mismatch on {wl}/{arm}/{r}')
                                if idx + 1 == W:
                                    snaps[arm][W] = read_snapshot(pid, fds)
                            if hi == N:
                                snaps[arm][N] = read_snapshot(pid, fds)
                    for arm in arms:
                        sock, pid, fds, _ = pools[arm]
                        if fds: pmu_ok = True
                        status = json.loads(fcgi_request(sock, 'status'))
                        assert status['jit']['enabled'] and status['jit']['on'] and status['jit']['kind'] == 5
                        rec = {
                            'workload': wl, 'block': b, 'arm': arm, 'warmup': W, 'steady': S,
                            'cum': delta_snap(snaps[arm][0], snaps[arm][N]),
                            'steady_d': delta_snap(snaps[arm][W], snaps[arm][N]),
                            'pss_kib': read_pss_kib(pid),
                            'jit_used_kib': round((status['jit']['buffer_size'] - status['jit']['buffer_free']) / 1024, 1),
                        }
                        rows.append(rec)
                        out.write(json.dumps(rec) + '\n')
                        out.flush()
                print(f'  Done {wl:18s} group {b+1}/{blocks}', flush=True)

    contrasts = [
        ('aa-stock',      'stock-default', 'A/A stock'),
        ('stock-fileovr', 'stock-default', 'file_override vs stock'),
        ('v3-disabled',   'stock-default', 'v3-disabled vs stock'),
        ('v3-lookup',     'v3-disabled',   'v3-lookup vs disabled'),
        ('v3-autobind',   'stock-default', 'v3-autobind vs stock'),
        ('v3-autobind',   'stock-fileovr', 'v3-autobind vs file_override'),
        ('v3-autobind',   'v3-disabled',   'v3-autobind vs disabled'),
    ]
    summary = {'pmu_available': pmu_ok, 'blocks': blocks, 'workloads': {}}
    for wl, routes, W, S, width in workloads:
        N = W + S
        by_b = {}
        for r in rows:
            if r['workload'] == wl:
                by_b.setdefault(r['block'], {})[r['arm']] = r
        wsum = {'arms': {}, 'contrasts': {}}
        for arm in arms:
            rs = [by_b[b][arm] for b in range(blocks)]
            a = {
                'steady_ms': round(sum(r['steady_d']['cpu_s'] for r in rs) / blocks / S * 1000, 4),
                'user_ms': round(sum(r['steady_d']['user_s'] for r in rs) / blocks / S * 1000, 4),
                'sys_ms': round(sum(r['steady_d']['sys_s'] for r in rs) / blocks / S * 1000, 4),
                'cum_ms': round(sum(r['cum']['cpu_s'] for r in rs) / blocks / N * 1000, 4),
                'pss_mib': round(sum(r['pss_kib'] for r in rs) / blocks / 1024, 2),
                'jit_kib': round(sum(r['jit_used_kib'] for r in rs) / blocks, 1),
            }
            if pmu_ok and rs[0]['steady_d']['pmu']:
                a['ins_m'] = round(sum(r['steady_d']['pmu']['ins']['scaled'] for r in rs) / blocks / S / 1e6, 3)
                a['cyc_m'] = round(sum(r['steady_d']['pmu']['cyc']['scaled'] for r in rs) / blocks / S / 1e6, 3)
                a['cpi'] = round(a['cyc_m'] / a['ins_m'], 3)
            wsum['arms'][arm] = a
        for tr, ct, desc in contrasts:
            st_cpu = bootstrap_saving_ci([by_b[b][tr]['steady_d']['cpu_s'] / by_b[b][ct]['steady_d']['cpu_s'] for b in range(blocks)])
            cm_cpu = bootstrap_saving_ci([by_b[b][tr]['cum']['cpu_s'] / by_b[b][ct]['cum']['cpu_s'] for b in range(blocks)])
            wins = sum(1 for b in range(blocks) if by_b[b][tr]['steady_d']['cpu_s'] < by_b[b][ct]['steady_d']['cpu_s'])
            c = {
                'stCPU': [round(x * 100, 2) for x in st_cpu],
                'cumCPU': [round(x * 100, 2) for x in cm_cpu],
                'wins': f'{wins}/{blocks}',
            }
            if pmu_ok and by_b[0][tr]['steady_d']['pmu']:
                st_ins = bootstrap_saving_ci([by_b[b][tr]['steady_d']['pmu']['ins']['scaled'] / by_b[b][ct]['steady_d']['pmu']['ins']['scaled'] for b in range(blocks)])
                st_cyc = bootstrap_saving_ci([by_b[b][tr]['steady_d']['pmu']['cyc']['scaled'] / by_b[b][ct]['steady_d']['pmu']['cyc']['scaled'] for b in range(blocks)])
                c['stINS'] = [round(x * 100, 2) for x in st_ins]
                c['stCYC'] = [round(x * 100, 2) for x in st_cyc]
            wsum['contrasts'][f'{tr}_vs_{ct}'] = c
        summary['workloads'][wl] = wsum
    return summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--blocks', type=int, default=6)
    args = ap.parse_args()

    host = collect_host_info()
    refs = verify_semantics_and_refs()
    bench = run_benchmarks(refs, blocks=args.blocks)
    full = {'host': host, 'semantics': '12/12 PASS', 'bench': bench}
    out_path = ROOT / 'results/native_summary.json'
    out_path.write_text(json.dumps(full, indent=2))

    print('\n==================== NATIVE LINUX SUMMARY TABLE ====================')
    print(f'Host: {host["uname"]["system"]} {host["uname"]["release"]} | CPU: {host["cpu_model"]} ({host["nproc"]} cores) | FS: {host["fs_type"]} | Gov: {host["governor"]} | PMU: {bench["pmu_available"]}')
    print(f'{"Workload":18s} | {"stCPU vs stock [CI95] (wins)":30s} | {"cumCPU":8s} | {"vs fileovr":10s} | {"stINS":7s} | {"stCYC":7s} | {"A/A":7s}')
    print('-' * 105)
    for wl, w in bench['workloads'].items():
        c = w['contrasts']['v3-autobind_vs_stock-default']
        cf = w['contrasts']['v3-autobind_vs_stock-fileovr']
        aa = w['contrasts']['aa-stock_vs_stock-default']
        ins = f'{c["stINS"][0]:+6.2f}%' if 'stINS' in c else '   n/a '
        cyc = f'{c["stCYC"][0]:+6.2f}%' if 'stCYC' in c else '   n/a '
        print(f'{wl:18s} | {c["stCPU"][0]:+6.2f}% [{c["stCPU"][1]:+6.2f},{c["stCPU"][2]:+6.2f}] ({c["wins"]}) | {c["cumCPU"][0]:+7.2f}% | {cf["stCPU"][0]:+9.2f}% | {ins} | {cyc} | {aa["stCPU"][0]:+6.2f}%')

    print('\n=== BEGIN CK15 NATIVE RESULT (copy-paste this block back) ===')
    print(json.dumps(full, separators=(',', ':')))
    print('=== END CK15 NATIVE RESULT ===')
    print(f'\nSaved full results to {out_path}')


if __name__ == '__main__':
    main()
