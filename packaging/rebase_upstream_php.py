#!/usr/bin/env python3
"""Automated Upstream PHP 8.4.x Security Release Rebase & Verification Tool.

Usage:
  python3 packaging/rebase_upstream_php.py --version 8.4.29 --work-dir /tmp/php-rebase
  python3 packaging/rebase_upstream_php.py --tarball /path/to/php-8.4.29.tar.xz --build-check
"""
import argparse
import os
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PATCHES = [
    'patches/php84/autobind.patch',
    'patches/php84/pdo_persistent_reset.patch',
    'patches/php84/mysqli_persistent_reset.patch',
    'patches/php84/unified_stack.patch',
]


def run(cmd, cwd=None):
    print(f'+ {" ".join(str(c) for c in cmd)}', flush=True)
    subprocess.run(cmd, cwd=cwd, check=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--version', default='8.4.28', help='Upstream PHP 8.4.x version (e.g., 8.4.29)')
    ap.add_argument('--tarball', type=Path, default=None, help='Use local PHP source tarball instead of downloading')
    ap.add_argument('--work-dir', type=Path, default=Path('/tmp/php84-unified-rebase'))
    ap.add_argument('--build-check', action='store_true', help='Compile both NTS and ZTS after applying Unified patch')
    ap.add_argument('--zts-only', action='store_true', help='Compile ZTS verification build only')
    ap.add_argument('--jobs', type=int, default=os.cpu_count() or 4)
    args = ap.parse_args()

    args.work_dir.mkdir(parents=True, exist_ok=True)
    tarball = args.tarball
    if tarball is None:
        tarball = args.work_dir / f'php-{args.version}.tar.xz'
        if not tarball.exists():
            url = f'https://www.php.net/distributions/php-{args.version}.tar.xz'
            print(f'Downloading {url} ...', flush=True)
            urllib.request.urlretrieve(url, tarball)

    src_base = args.work_dir / f'php-{args.version}'
    if src_base.exists():
        shutil.rmtree(src_base)
    run(['tar', '-xf', str(tarball), '-C', str(args.work_dir)])
    assert src_base.exists(), f'Expected extracted directory {src_base}'

    print('\n=== Step 1: Dry-run verifying all 4 PHP 8.4 patches against upstream source ===')
    all_clean = True
    for rel in PATCHES:
        p = REPO_ROOT / rel
        r = subprocess.run(['patch', '-p1', '--dry-run', '-i', str(p)], cwd=src_base, capture_output=True, text=True)
        ok = (r.returncode == 0)
        if not ok:
            all_clean = False
        print(f"  [{'PASS' if ok else 'CONFLICT'}] {rel}")
        if not ok:
            print(r.stdout)
            print(r.stderr)
    if not all_clean:
        print('\nPatch conflict detected on upstream PHP release. Refresh hunks manually before building.')
        sys.exit(1)

    if not args.build_check and not args.zts_only:
        print(f'\nREBASE DRY-RUN PASS: All 4 patches apply cleanly on upstream PHP {args.version}!')
        return

    def build_variant(label: str, extra_flags: list[str]):
        bdir = args.work_dir / f'build-{label}'
        idir = args.work_dir / f'inst-{label}'
        if bdir.exists():
            shutil.rmtree(bdir)
        shutil.copytree(src_base, bdir)
        run(['patch', '-p1', '-i', str(REPO_ROOT / 'patches/php84/unified_stack.patch')], cwd=bdir)
        cfg = [
            './configure', f'--prefix={idir}', '--enable-fpm', '--enable-opcache',
            '--with-openssl', '--with-zlib', '--with-sqlite3', '--with-pdo-sqlite',
        ] + extra_flags
        env = os.environ.copy()
        env.setdefault('CC', 'clang')
        print(f'\n=== Building {label.upper()} variant on PHP {args.version} ===', flush=True)
        subprocess.run(cfg, cwd=bdir, env=env, check=True)
        subprocess.run(['make', f'-j{args.jobs}', 'install'], cwd=bdir, env=env, check=True)
        run([str(idir / 'bin/php'), '-v'])
        run([str(idir / 'bin/php'), '-d', 'zend_extension=opcache.so', '-d', 'opcache.enable_cli=1',
             '-d', 'opcache.autobind=1', '-r', f'echo "{label.upper()}_OK\\n";'])

    if args.zts_only:
        build_variant('zts', ['--enable-zts'])
    else:
        build_variant('nts', ['--with-pdo-mysql=mysqlnd', '--with-mysqli=mysqlnd', '--enable-mbstring'])
        build_variant('zts', ['--enable-zts'])
    print(f'\nUPSTREAM REBASE + BUILD VERIFICATION PASS on PHP {args.version}!')


if __name__ == '__main__':
    main()
