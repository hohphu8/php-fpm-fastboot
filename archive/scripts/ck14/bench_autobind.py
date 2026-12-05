"""CK14-C Primary Benchmark: 6 balanced time-matched pool groups across discovery + held-out workloads.
Compares stock-default, aa-stock, stock-fileovr (opcache.enable_file_override=1),
exp-disabled (CK14_AUTOBIND=0), exp-lookup (CK14_AUTOBIND=lookup), and exp-autobind (CK14_AUTOBIND=1)."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import random
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'ck13/scripts'))
import harness as h

os.sched_setaffinity(0, {2})

CK14 = Path(__file__).resolve().parents[1]
CK13 = CK14.parent / 'ck13'
h.WORKLOADS = CK14 / 'workloads'
REFS = json.loads((CK13 / 'raw/vm-references.json').read_text())
EXP_BIN = CK14 / 'build/php-fpm-autobind'

ARMS = ['stock-default', 'aa-stock', 'stock-fileovr', 'exp-disabled', 'exp-lookup', 'exp-autobind']


def arm_spec(arm):
    if arm in ('stock-default', 'aa-stock'):
        return h.STOCK_FPM, [], {}
    if arm == 'stock-fileovr':
        return h.STOCK_FPM, ['opcache.enable_file_override=1'], {}
    if arm == 'exp-disabled':
        return EXP_BIN, [], {'CK14_AUTOBIND': '0'}
    if arm == 'exp-lookup':
        return EXP_BIN, [], {'CK14_AUTOBIND': 'lookup'}
    if arm == 'exp-autobind':
        return EXP_BIN, [], {'CK14_AUTOBIND': '1'}
    raise ValueError(arm)


def run_suite(workloads, out_jsonl, out_summary, blocks=6, seed_base=14500):
    rows = []
    with out_jsonl.open('w') as out:
        for wl, routes, W, S, width in workloads:
            N = W + S
            seq = h.make_sequence(routes, N)
            for b in range(blocks):
                rng = random.Random(seed_base + b * 29 + hash(wl) % 1000)
                start_order = list(ARMS); rng.shuffle(start_order)
                slice_base = list(ARMS); rng.shuffle(slice_base)
                with ExitStack() as stack:
                    pools = {}
                    for arm in start_order:
                        binary, ini, env = arm_spec(arm)
                        pools[arm] = stack.enter_context(h.fpm_pool(binary=binary, ini_extra=ini, env=env, mode='tracing'))
                    snaps = {arm: {0: h.read_snapshot(pools[arm][1], pools[arm][2])} for arm in ARMS}

                    for j, lo in enumerate(range(0, N, width)):
                        hi = min(N, lo + width)
                        shift = j % len(slice_base)
                        for arm in slice_base[shift:] + slice_base[:shift]:
                            sock, pid, fds, _ = pools[arm]
                            for idx in range(lo, hi):
                                r = seq[idx]
                                data = h.fcgi_request(sock, r)
                                if hashlib.sha256(data).hexdigest() != REFS[r]:
                                    raise ValueError(f'Hash mismatch {wl}/{arm}/{r}')
                                if idx + 1 == W:
                                    snaps[arm][W] = h.read_snapshot(pid, fds)
                            if hi == N:
                                snaps[arm][N] = h.read_snapshot(pid, fds)

                    for arm in ARMS:
                        sock, pid, _, _ = pools[arm]
                        mem = h.read_memory(pid)
                        status = json.loads(h.fcgi_request(sock, 'status'))
                        assert status['jit']['enabled'] and status['jit']['on'] and status['jit']['kind'] == 5
                        rec = {
                            'workload': wl, 'block': b, 'arm': arm, 'warmup': W, 'steady': S,
                            'cum': h.delta_snap(snaps[arm][0], snaps[arm][N]),
                            'steady_d': h.delta_snap(snaps[arm][W], snaps[arm][N]),
                            'mem': mem, 'jit': status['jit'],
                        }
                        rows.append(rec)
                        out.write(json.dumps(rec) + '\n')
                        out.flush()
                print(f'Completed {wl} group {b+1}/{blocks}', flush=True)

    contrasts = [
        ('aa-stock',      'stock-default', 'A/A stock control'),
        ('stock-fileovr', 'stock-default', 'Stock opcache.enable_file_override=1'),
        ('exp-disabled',  'stock-default', 'Exp binary disabled (CK14_AUTOBIND=0)'),
        ('exp-lookup',    'exp-disabled',  'Lookup-only overhead vs disabled'),
        ('exp-autobind',  'stock-default', 'AUTO-BIND vs stock-default'),
        ('exp-autobind',  'stock-fileovr', 'AUTO-BIND vs stock file_override=1'),
        ('exp-autobind',  'exp-disabled',  'AUTO-BIND vs same-binary disabled'),
        ('exp-autobind',  'exp-lookup',    'AUTO-BIND vs same-binary lookup-only'),
    ]
    summary = {}
    for wl, routes, W, S, width in workloads:
        N = W + S
        by_b = {}
        for r in rows:
            if r['workload'] == wl:
                by_b.setdefault(r['block'], {})[r['arm']] = r
        summary[wl] = {'arms': {}, 'contrasts': {}}
        print(f'\n==================== CK14 AUTO-BIND: {wl} (W={W}, S={S}, {blocks} groups) ====================')
        for arm in ARMS:
            rs = [by_b[b][arm] for b in range(blocks)]
            st_ms = sum(r['steady_d']['cpu_s'] for r in rs) / blocks / S * 1000
            cm_ms = sum(r['cum']['cpu_s'] for r in rs) / blocks / N * 1000
            u_ms = sum(r['steady_d']['user_s'] for r in rs) / blocks / S * 1000
            sy_ms = sum(r['steady_d']['sys_s'] for r in rs) / blocks / S * 1000
            ins_m = sum(r['steady_d']['pmu']['ins']['scaled'] for r in rs) / blocks / S / 1e6
            cyc_m = sum(r['steady_d']['pmu']['cyc']['scaled'] for r in rs) / blocks / S / 1e6
            pss = sum(r['mem']['Pss'] for r in rs) / blocks / 1024
            jit_k = sum(r['jit']['buffer_size'] - r['jit']['buffer_free'] for r in rs) / blocks / 1024
            summary[wl]['arms'][arm] = {
                'steady_ms': round(st_ms, 4), 'cum_ms': round(cm_ms, 4),
                'user_ms': round(u_ms, 4), 'sys_ms': round(sy_ms, 4),
                'ins_m': round(ins_m, 3), 'cyc_m': round(cyc_m, 3), 'cpi': round(cyc_m / ins_m, 3),
                'pss_mib': round(pss, 2), 'jit_kib': round(jit_k, 1),
            }
            print(f'  {arm:14s}: st={st_ms:7.3f}ms (u={u_ms:6.3f},s={sy_ms:5.3f}) cum={cm_ms:7.3f}ms '
                  f'ins={ins_m:6.2f}M cyc={cyc_m:6.2f}M CPI={cyc_m/ins_m:.3f} PSS={pss:5.1f}MiB JIT={jit_k:5.0f}KiB')
        for tr, ct, desc in contrasts:
            st_cpu = h.bootstrap_saving_ci([by_b[b][tr]['steady_d']['cpu_s'] / by_b[b][ct]['steady_d']['cpu_s'] for b in range(blocks)])
            cm_cpu = h.bootstrap_saving_ci([by_b[b][tr]['cum']['cpu_s'] / by_b[b][ct]['cum']['cpu_s'] for b in range(blocks)])
            st_ins = h.bootstrap_saving_ci([by_b[b][tr]['steady_d']['pmu']['ins']['scaled'] / by_b[b][ct]['steady_d']['pmu']['ins']['scaled'] for b in range(blocks)])
            st_cyc = h.bootstrap_saving_ci([by_b[b][tr]['steady_d']['pmu']['cyc']['scaled'] / by_b[b][ct]['steady_d']['pmu']['cyc']['scaled'] for b in range(blocks)])
            wins = sum(1 for b in range(blocks) if by_b[b][tr]['steady_d']['cpu_s'] < by_b[b][ct]['steady_d']['cpu_s'])
            summary[wl]['contrasts'][f'{tr}_vs_{ct}'] = {
                'desc': desc,
                'steady_cpu': [round(x * 100, 2) for x in st_cpu],
                'cum_cpu': [round(x * 100, 2) for x in cm_cpu],
                'steady_ins': [round(x * 100, 2) for x in st_ins],
                'steady_cyc': [round(x * 100, 2) for x in st_cyc],
                'wins': f'{wins}/{blocks}',
            }
            print(f'  {desc:38s}: stCPU={st_cpu[0]*100:+6.2f}% [{st_cpu[1]*100:+6.2f},{st_cpu[2]*100:+6.2f}] ({wins}/{blocks}) | '
                  f'cumCPU={cm_cpu[0]*100:+6.2f}% | stINS={st_ins[0]*100:+6.2f}% | stCYC={st_cyc[0]*100:+6.2f}%')
    out_summary.write_text(json.dumps(summary, indent=2))


if __name__ == '__main__':
    tag = sys.argv[1] if len(sys.argv) > 1 else 'v2'
    discovery = [
        ('laravel-multi', ['orders', 'orders-summary'],      80, 400, 40),
        ('symfony-multi', ['symfony', 'symfony-alt'],        80, 400, 40),
        ('wp-multi',      ['wordpress', 'wordpress-search'], 24, 24,  6),
    ]
    heldout = [
        ('laravel-alt',    ['orders-alt'],           80, 320, 40),
        ('symfony-report', ['symfony-report'],       80, 320, 40),
        ('mixed-tenant',   ['orders', 'symfony'],    80, 320, 40),
        ('render-multi',   ['render', 'render-alt'], 40, 80,  20),
    ]
    run_suite(discovery, CK14 / f'raw/autobind_{tag}_discovery.jsonl', CK14 / f'raw/autobind_{tag}_discovery_summary.json', blocks=6, seed_base=14600)
    run_suite(heldout,   CK14 / f'raw/autobind_{tag}_heldout.jsonl',   CK14 / f'raw/autobind_{tag}_heldout_summary.json',   blocks=6, seed_base=14900)
