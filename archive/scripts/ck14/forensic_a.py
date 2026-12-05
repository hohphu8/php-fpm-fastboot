"""CK14-A Forensic Deconstruction:
1. Exact per-request syscall paths/counts under validate_timestamps=1 vs validate_timestamps=0.
2. Exact main_op_array purity census across all included files in WordPress, Laravel, Symfony.
3. Exact perf breakdown of wp-load.php (39M ins).
"""
import collections
import hashlib
import json
import os
from pathlib import Path
import re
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
OPMAP_SO = CK13 / 'build/ck13_opmap.so'
h.WORKLOADS = CK14 / 'workloads'
REFS = json.loads((CK13 / 'raw/vm-references.json').read_text())


def strace_paths_per_request(route, validate_ts=1):
    """Capture exact syscalls & paths for 1 warm steady-state request (req #5) via strace."""
    strace = shutil.which('strace')
    with tempfile.TemporaryDirectory(prefix='ck14-st-') as tmp:
        p = Path(tmp)
        sock = p / 'fpm.sock'
        cfg = p / 'fpm.conf'
        pidf = p / 'fpm.pid'
        st_out = p / 'trace.txt'
        cfg.write_text(
            f'[global]\npid={pidf}\nerror_log={p}/log\ndaemonize=no\n'
            f'[ck14]\nlisten={sock}\npm=static\npm.max_children=1\nclear_env=no\n'
        )
        cmd = [
            strace, '-f', '-e', 'trace=access,newfstatat,stat,lstat,fstat,openat,mprotect,fcntl',
            '-o', str(st_out),
            str(h.STOCK_FPM), '-n', '-F', '-y', str(cfg),
            '-d', 'opcache.enable=1',
            '-d', 'opcache.file_update_protection=0',
            '-d', f'opcache.validate_timestamps={validate_ts}',
            '-d', 'opcache.memory_consumption=192',
            '-d', 'memory_limit=256M',
            '-d', 'error_reporting=E_ALL & ~E_DEPRECATED & ~E_USER_DEPRECATED',
            '-d', 'opcache.jit=tracing',
            '-d', 'opcache.jit_buffer_size=96M',
        ]
        proc = subprocess.Popen(cmd, stderr=subprocess.DEVNULL)
        for _ in range(500):
            if sock.exists() and pidf.exists() and pidf.read_text().strip():
                break
            time.sleep(0.01)
        time.sleep(0.1)
        # Warm 4 requests, mark boundary with a tiny status/marker or truncate log before req 5!
        for _ in range(4):
            assert hashlib.sha256(h.fcgi_request(sock, route)).hexdigest() == REFS[route]
        # Truncate trace file right before steady request #5
        # Better: record byte offset of st_out before req 5 and after req 5!
        off0 = st_out.stat().st_size if st_out.exists() else 0
        assert hashlib.sha256(h.fcgi_request(sock, route)).hexdigest() == REFS[route]
        time.sleep(0.05)
        off1 = st_out.stat().st_size
        os.kill(int(pidf.read_text().strip()), signal.SIGTERM)
        proc.wait(timeout=10)
        with st_out.open('rb') as f:
            f.seek(off0)
            chunk = f.read(off1 - off0).decode('utf-8', errors='replace')

    by_sc = collections.Counter()
    access_ok = 0
    access_enoent = 0
    stat_ok = 0
    stat_enoent = 0
    sample_access_ok = []
    sample_access_enoent = []
    sample_stat = []
    sample_open = []
    for line in chunk.splitlines():
        m = re.search(r'\b(access|newfstatat|stat|lstat|fstat|openat|mprotect|fcntl)\((.*)\)\s*=\s*(-?\d+)', line)
        if not m:
            continue
        sc, args, rc = m[1], m[2], int(m[3])
        by_sc[sc] += 1
        pm = re.search(r'"([^"]+)"', args)
        path = pm[1] if pm else ''
        if sc == 'access':
            if rc == 0:
                access_ok += 1
                if len(sample_access_ok) < 5:
                    sample_access_ok.append(path)
            else:
                access_enoent += 1
                if len(sample_access_enoent) < 5:
                    sample_access_enoent.append(path)
        elif sc in ('newfstatat', 'stat', 'lstat'):
            if rc == 0:
                stat_ok += 1
            else:
                stat_enoent += 1
            if path and len(sample_stat) < 5:
                sample_stat.append((path, rc))
        elif sc == 'openat' and path and len(sample_open) < 5:
            sample_open.append((path, rc))
    return {
        'counts': dict(by_sc),
        'access_ok': access_ok,
        'access_enoent': access_enoent,
        'stat_ok': stat_ok,
        'stat_enoent': stat_enoent,
        'sample_access_ok': sample_access_ok,
        'sample_access_enoent': sample_access_enoent,
        'sample_stat': sample_stat,
        'sample_open': sample_open,
    }


def classify_included_scripts():
    """Dump all main_op_arrays via ck13_opmap.so and classify purity of every included file."""
    PURE_OPS = {
        'NOP', 'DECLARE_CLASS', 'DECLARE_CLASS_DELAYED', 'DECLARE_FUNCTION',
        'DECLARE_CONST', 'RETURN', 'EXT_STMT', 'EXT_NOP',
    }
    DATA_OPS = PURE_OPS | {
        'INIT_ARRAY', 'ADD_ARRAY_ELEMENT', 'ADD_ARRAY_UNPACK', 'CONCAT', 'FAST_CONCAT',
        'ROPE_INIT', 'ROPE_ADD', 'ROPE_END', 'ASSIGN', 'QM_ASSIGN', 'FETCH_CONSTANT',
    }
    out = {}
    for route in ('orders', 'orders-summary', 'symfony', 'symfony-report', 'wordpress', 'wordpress-rest'):
        with tempfile.TemporaryDirectory(prefix='ck14-pur-') as tmp:
            trig = Path(tmp) / 'trig'
            opmap = Path(tmp) / 'ops.tsv'
            env = {'CK13_OPMAP_TRIGGER': str(trig), 'CK13_OPMAP_OUT': str(opmap)}
            with h.fpm_pool(ini_extra=[f'extension={OPMAP_SO}'], env=env, mode='tracing') as (sock, pid, fds, _):
                # Warm 1 req, then trigger dump on req 2
                assert hashlib.sha256(h.fcgi_request(sock, route)).hexdigest() == REFS[route]
                trig.write_text('1')
                assert hashlib.sha256(h.fcgi_request(sock, route)).hexdigest() == REFS[route]
            mains = []
            for line in opmap.read_text().splitlines():
                c = line.split('\t')
                if c[0] != 'O':
                    continue
                last, filename, scope, fn = int(c[2]), c[4], c[5], c[6]
                if fn != '$main':
                    continue
                ops = [item.partition(':')[0] for item in (c[7].split(',') if len(c) > 7 and c[7] else [])]
                opset = set(ops)
                if opset <= PURE_OPS:
                    if any(o.startswith('DECLARE_CLASS') for o in opset):
                        cat = 'pure_class_decl'
                    elif 'DECLARE_FUNCTION' in opset:
                        cat = 'pure_func_decl'
                    else:
                        cat = 'pure_empty_or_const'
                elif opset <= DATA_OPS:
                    cat = 'pure_data_return'
                else:
                    cat = 'impure_side_effects'
                mains.append((cat, len(ops), filename, sorted(opset - PURE_OPS)[:6]))
            counts = collections.Counter(cat for cat, _, _, _ in mains)
            impure_samples = [(f.split('/')[-1], n, extra) for cat, n, f, extra in mains if cat == 'impure_side_effects'][:8]
            out[route] = {
                'total_main_scripts': len(mains),
                'counts': dict(counts),
                'pure_pct': round((counts['pure_class_decl'] + counts['pure_func_decl'] + counts['pure_empty_or_const']) / max(1, len(mains)) * 100, 1),
                'impure_examples': impure_samples,
            }
            print(f'PURITY {route:16s}: total={len(mains):3d}  {dict(counts)}  pure={out[route]["pure_pct"]}%')
    return out


def main():
    print('=== 1. Syscall forensics: validate_timestamps=1 vs 0 ===')
    sc_out = {}
    for route in ('orders', 'orders-summary', 'symfony', 'symfony-report', 'wordpress', 'wordpress-rest'):
        r1 = strace_paths_per_request(route, validate_ts=1)
        r0 = strace_paths_per_request(route, validate_ts=0)
        sc_out[route] = {'ts1': r1, 'ts0': r0}
        print(f'{route:16s} ts=1: {r1["counts"]} | access(ok={r1["access_ok"]}, enoent={r1["access_enoent"]}) stat(ok={r1["stat_ok"]}, enoent={r1["stat_enoent"]})')
        print(f'{"":16s} ts=0: {r0["counts"]} | access(ok={r0["access_ok"]}, enoent={r0["access_enoent"]}) stat(ok={r0["stat_ok"]}, enoent={r0["stat_enoent"]})')
        if r1['sample_access_ok'] or r1['sample_access_enoent']:
            print(f'{"":16s}   access_ok sample: {r1["sample_access_ok"][:2]}')
            print(f'{"":16s}   access_enoent   : {r1["sample_access_enoent"][:2]}')
        if r1['sample_stat']:
            print(f'{"":16s}   stat sample     : {r1["sample_stat"][:2]}')

    print('\n=== 2. Included script main_op_array purity census ===')
    pur = classify_included_scripts()

    (CK14 / 'raw/forensic_a.json').write_text(json.dumps({'syscalls': sc_out, 'purity': pur}, indent=2))
    print('\nSaved ck14/raw/forensic_a.json')


if __name__ == '__main__':
    main()
