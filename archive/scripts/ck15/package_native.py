"""Assemble self-contained ck15/native/ck15-native-replay.tar.gz with portable relative workload paths."""
from pathlib import Path
import shutil
import subprocess

CK15 = Path(__file__).resolve().parents[1]
ROOT = CK15.parent
NAT = CK15 / 'native'
STAGE = NAT / 'ck15-native-replay'

if STAGE.exists():
    shutil.rmtree(STAGE)
STAGE.mkdir(parents=True)

# 1. Scripts, patch, docs
for fname in ('build_native.sh', 'native_bench.py', 'run_native_replay.sh', 'README.md'):
    dst = STAGE / fname
    shutil.copy2(NAT / fname, dst)
    if fname.endswith('.sh') or fname.endswith('.py'):
        dst.chmod(0o755)
shutil.copy2(CK15 / 'patches/ck15_autobind_v3.patch', STAGE / 'ck15_autobind_v3.patch')

# 2. Pinned php-src archive (reuse exact verified ck11 archive or git archive)
pinned_tar = ROOT / 'ck11/native/pinned-source.tar.gz'
if pinned_tar.exists():
    shutil.copy2(pinned_tar, STAGE / 'php-src-pinned.tar.gz')
else:
    subprocess.run(
        ['git', '-C', str(ROOT / 'php-src'), 'archive', '--format=tar.gz',
         '-o', str(STAGE / 'php-src-pinned.tar.gz'), 'faf555d6c019e6f4325e1a03662eb15b37f42835'],
        check=True,
    )

# 3. Portable workloads (relative paths inside STAGE/workloads/)
W = STAGE / 'workloads'
W.mkdir()
# Copy Laravel vendor, Symfony app, Parsedown
shutil.copytree(ROOT / 'workloads/laravel', W / 'laravel', symlinks=True)
shutil.copytree(CK15 / 'workloads/symfony', W / 'symfony', symlinks=True)
# Clear stale hardcoded Symfony cache (rebuilt cleanly on target host by run_native_replay.sh)
sym_cache = W / 'symfony/var/cache'
if sym_cache.exists():
    shutil.rmtree(sym_cache)
shutil.copytree(ROOT / 'workloads/parsedown', W / 'parsedown', symlinks=True)

# Copy & relativize PHP entrypoints
for fname in ('status.php', 'orders.php', 'orders-summary.php', 'orders-alt.php',
              'symfony.php', 'symfony-alt.php', 'symfony-report.php',
              'commonmark_autoload.php', 'commonmark.php', 'commonmark-alt.php'):
    txt = (CK15 / 'workloads' / fname).read_text()
    txt = txt.replace("/../../workloads/laravel/vendor", "/laravel/vendor")
    (W / fname).write_text(txt)

# Portable render.php and render-alt.php
render_orig = (ROOT / 'workloads/render.php').read_text()
(W / 'render_core.php').write_text(render_orig.replace("__DIR__ . '/parsedown/", "__DIR__ . '/parsedown/"))
(W / 'render.php').write_text("<?php\nrequire __DIR__ . '/render_core.php';\n")
(W / 'render-alt.php').write_text(
    "<?php\nrequire __DIR__ . '/parsedown/Parsedown.php';\n"
    "echo hash('sha256', (new Parsedown())->text(file_get_contents(__DIR__ . '/parsedown/LICENSE.txt')));\n"
)

# 4. Pack tarball
tar_out = NAT / 'ck15-native-replay.tar.gz'
if tar_out.exists():
    tar_out.unlink()
subprocess.run(['tar', '-czf', str(tar_out), '-C', str(NAT), 'ck15-native-replay'], check=True)
size_mb = tar_out.stat().st_size / (1024 * 1024)
print(f'Packed {tar_out} ({size_mb:.1f} MiB)')
