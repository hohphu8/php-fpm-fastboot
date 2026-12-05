#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

echo "=== CK15 Native Linux Replay ==="
bash "$ROOT/build_native.sh"

# Rebuild Symfony local container caches for this host directory
echo "[prep] Warming Symfony caches for local path ($ROOT/workloads/symfony)..."
rm -rf "$ROOT/workloads/symfony/var/cache" "$ROOT/build/summary-cache"
mkdir -p "$ROOT/workloads/symfony/var/cache" "$ROOT/build/summary-cache"
"$ROOT/build/src-stock/sapi/cli/php" -n -d memory_limit=256M "$ROOT/workloads/symfony.php" >/dev/null
"$ROOT/build/src-stock/sapi/cli/php" -n -d memory_limit=256M "$ROOT/workloads/symfony-report.php" >/dev/null

BLOCKS="${CK15_BLOCKS:-6}"
echo "[run] Launching native benchmark (blocks=$BLOCKS)..."
python3 -B "$ROOT/native_bench.py" --blocks "$BLOCKS"
