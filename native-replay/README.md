# CK15 Auto-Bind v3 — Native Linux Replay Package

Self-contained replication package for **CK15 Auto-Bind v3** (`ck15_autobind_v3.patch` against pinned PHP `php-src` @ `faf555d6c019e6f4325e1a03662eb15b37f42835`).

## Prerequisites (Linux bare-metal / VM)

Ubuntu / Debian:
```bash
sudo apt-get update && sudo apt-get install -y \
  build-essential clang autoconf bison re2c pkg-config \
  libssl-dev zlib1g-dev libsqlite3-dev libonig-dev python3 patch
```

RHEL / Rocky / Fedora:
```bash
sudo dnf install -y \
  gcc clang autoconf bison re2c pkgconfig \
  openssl-devel zlib-devel sqlite-devel oniguruma-devel python3 patch
```

*(Optional for hardware PMU `instructions` & `cycles` counters: `sudo sysctl -w kernel.perf_event_paranoid=1`. If not permitted, the script still runs cleanly and reports exact `clock_gettime` + `/proc/<pid>/stat` user/sys CPU.)*

## Run (1 command)

```bash
tar -xzf ck15-native-replay.tar.gz
cd ck15-native-replay
./run_native_replay.sh
```

- Runtime: ~3–5 min build + ~4–6 min benchmark (6 balanced groups × 6 arms × 7 workloads).
- Optional overrides:
  - `CK15_CLIENT_CPU=0 CK15_WORKER_CPU=2 ./run_native_replay.sh` (pin client and FPM worker to two physical cores)
  - `CK15_BLOCKS=2 ./run_native_replay.sh` (quick 2-group smoke run)
- Output: Copy-paste the `=== BEGIN CK15 NATIVE RESULT === ... === END CK15 NATIVE RESULT ===` block (or `results/native_summary.json`).
