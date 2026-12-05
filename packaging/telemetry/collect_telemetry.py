#!/usr/bin/env python3
"""CK29 Production Runtime Telemetry Collector for php84-unified-fpm@* pools.

Zero-overhead passive collector intended to run every 5 minutes via systemd timer.
Auto-discovers all running php84-unified-fpm@* units (no hardcoded domains),
records worker PID churn, RSS/RssAnon/PSS/FD counts, incremental FPM error-log
anomalies, and optional Nginx access-log request/5xx counts configured in
/etc/php84-unified-v5/telemetry_logs.json.
"""
import argparse
import json
import os
import re
import subprocess
import time
from pathlib import Path

STATE_DEFAULT = Path('/var/lib/php84-unified-telemetry/state.json')
OUT_DEFAULT = Path('/var/log/php84-unified-telemetry/telemetry.jsonl')
LOG_MAP_DEFAULT = Path('/etc/php84-unified-v5/telemetry_logs.json')

NGINX_STATUS_RE = re.compile(r'"\s+(\d{3})\s+')


def discover_pools() -> list[str]:
    r = subprocess.run(
        ['systemctl', 'list-units', '--type=service', '--state=running',
         'php84-unified-fpm@*', '--no-legend', '--plain'],
        capture_output=True, text=True, check=False,
    )
    pools = []
    for ln in r.stdout.splitlines():
        parts = ln.split()
        if not parts:
            continue
        unit = parts[0]
        if unit.startswith('php84-unified-fpm@') and unit.endswith('.service'):
            pools.append(unit[len('php84-unified-fpm@'):-len('.service')])
    return sorted(set(pools))


def get_master_pid(pool: str) -> int:
    r = subprocess.run(
        ['systemctl', 'show', '-p', 'MainPID', '--value', f'php84-unified-fpm@{pool}.service'],
        capture_output=True, text=True, check=False,
    )
    try:
        return int(r.stdout.strip())
    except ValueError:
        return 0


def get_worker_pids(master_pid: int) -> list[int]:
    if master_pid <= 0:
        return []
    pids = []
    task_dir = Path(f'/proc/{master_pid}/task')
    if not task_dir.exists():
        return []
    for ch in task_dir.glob('*/children'):
        try:
            for tok in ch.read_text().split():
                pids.append(int(tok))
        except OSError:
            pass
    return sorted(set(pids))


def read_proc_mem_fd(pid: int) -> dict | None:
    try:
        status = Path(f'/proc/{pid}/status').read_text()
    except OSError:
        return None
    m = {}
    for ln in status.splitlines():
        for k in ('VmRSS:', 'RssAnon:', 'VmData:'):
            if ln.startswith(k):
                m[k[:-1]] = int(ln.split()[1])
    pss = 0
    try:
        for ln in Path(f'/proc/{pid}/smaps_rollup').read_text().splitlines():
            if ln.startswith('Pss:'):
                pss = int(ln.split()[1])
                break
    except OSError:
        pass
    try:
        fds = len(os.listdir(f'/proc/{pid}/fd'))
    except OSError:
        fds = -1
    return {
        'pid': pid,
        'vm_rss_kib': m.get('VmRSS', 0),
        'rss_anon_kib': m.get('RssAnon', 0),
        'pss_kib': pss,
        'fds': fds,
    }


def scan_incremental_text(path: Path, state_entry: dict) -> str:
    if not path.exists():
        return ''
    try:
        st = path.stat()
    except OSError:
        return ''
    prev_ino = state_entry.get('ino', 0)
    prev_off = state_entry.get('off', 0)
    if st.st_ino != prev_ino or st.st_size < prev_off:
        # Log rotated or first observation: start from end on first run, start from 0 on rotation
        if prev_ino == 0:
            state_entry['ino'] = st.st_ino
            state_entry['off'] = st.st_size
            return ''
        prev_off = 0
    if st.st_size == prev_off:
        return ''
    try:
        with path.open('rb') as f:
            f.seek(prev_off)
            data = f.read(min(st.st_size - prev_off, 16 * 1024 * 1024))
            state_entry['ino'] = st.st_ino
            state_entry['off'] = f.tell()
        return data.decode('utf-8', 'replace')
    except OSError:
        return ''


def scan_fpm_log(pool: str, log_state: dict) -> dict:
    p = Path(f'/var/log/php84-unified-{pool}.log')
    txt = scan_incremental_text(p, log_state)
    counts = {
        'declines': 0,
        'fatal_snap': 0,
        'signal_exits': 0,
        'oom_or_segv': 0,
    }
    if not txt:
        return counts
    for ln in txt.splitlines():
        if 'Declining snapshot' in ln:
            counts['declines'] += 1
        if 'Fatal: snapshot' in ln or 'did not converge' in ln:
            counts['fatal_snap'] += 1
        if 'exited on signal' in ln or 'terminated by signal' in ln:
            counts['signal_exits'] += 1
        if 'SIGSEGV' in ln or 'SIGABRT' in ln or 'SIGBUS' in ln:
            counts['oom_or_segv'] += 1
    return counts


def scan_nginx_log(log_path: Path, log_state: dict) -> dict:
    txt = scan_incremental_text(log_path, log_state)
    c = {'total': 0, '2xx': 0, '3xx': 0, '4xx': 0, '5xx': 0}
    if not txt:
        return c
    for ln in txt.splitlines():
        m = NGINX_STATUS_RE.search(ln)
        if not m:
            continue
        code = int(m.group(1))
        c['total'] += 1
        if 200 <= code < 300:
            c['2xx'] += 1
        elif 300 <= code < 400:
            c['3xx'] += 1
        elif 400 <= code < 500:
            c['4xx'] += 1
        elif 500 <= code < 600:
            c['5xx'] += 1
    return c


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--state', type=Path, default=STATE_DEFAULT)
    ap.add_argument('--out', type=Path, default=OUT_DEFAULT)
    ap.add_argument('--log-map', type=Path, default=LOG_MAP_DEFAULT)
    args = ap.parse_args()

    args.state.parent.mkdir(parents=True, exist_ok=True)
    args.out.parent.mkdir(parents=True, exist_ok=True)

    state = json.loads(args.state.read_text()) if args.state.exists() else {}
    log_map = json.loads(args.log_map.read_text()) if args.log_map.exists() else {}

    pools = discover_pools()
    pool_records = {}
    for pool in pools:
        pstate = state.setdefault('pools', {}).setdefault(pool, {})
        master = get_master_pid(pool)
        workers = get_worker_pids(master)
        wstats = [s for s in (read_proc_mem_fd(w) for w in workers) if s is not None]

        prev_master = pstate.get('master_pid', 0)
        prev_workers = set(pstate.get('worker_pids', []))
        cur_workers = set(workers)

        master_restarted = (prev_master != 0 and master != prev_master)
        unexpected_worker_churn = 0
        if prev_master != 0 and master == prev_master and prev_workers:
            unexpected_worker_churn = len(prev_workers - cur_workers)

        pstate['master_pid'] = master
        pstate['worker_pids'] = workers

        fpm_ev = scan_fpm_log(pool, pstate.setdefault('fpm_log', {}))
        http_ev = {'total': 0, '2xx': 0, '3xx': 0, '4xx': 0, '5xx': 0}
        if pool in log_map:
            http_ev = scan_nginx_log(Path(log_map[pool]), pstate.setdefault('nginx_log', {}))

        pool_records[pool] = {
            'master_pid': master,
            'worker_count': len(wstats),
            'master_restarted': master_restarted,
            'unexpected_worker_churn': unexpected_worker_churn,
            'avg_rss_anon_kib': round(sum(w['rss_anon_kib'] for w in wstats) / len(wstats), 1) if wstats else 0.0,
            'sum_pss_kib': sum(w['pss_kib'] for w in wstats),
            'max_fds': max((w['fds'] for w in wstats), default=0),
            'fpm_events': fpm_ev,
            'http': http_ev,
        }

    # Host loadavg & available memory
    load1 = float(Path('/proc/loadavg').read_text().split()[0])
    mem_avail_kib = 0
    for ln in Path('/proc/meminfo').read_text().splitlines():
        if ln.startswith('MemAvailable:'):
            mem_avail_kib = int(ln.split()[1])
            break

    sample = {
        'ts': int(time.time()),
        'iso': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'pool_count': len(pools),
        'host_load1': load1,
        'host_mem_avail_mib': round(mem_avail_kib / 1024.0, 1),
        'pools': pool_records,
    }
    with args.out.open('a', encoding='utf-8') as f:
        f.write(json.dumps(sample) + '\n')
    args.state.write_text(json.dumps(state, indent=2))


if __name__ == '__main__':
    main()
