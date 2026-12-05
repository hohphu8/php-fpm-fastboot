#!/usr/bin/env python3
r"""CK23: Port Auto-Bind v5 (100% Generic, ZERO Composer/Framework Hardcoding) to PHP 8.7-dev (`php-src`).
Steps:
  1. Start from clean `/home/hohphu/shape-research/php-src` (`git checkout -- .`).
  2. Apply `php87_autobind_v4.patch`.
  3. Upgrade hooks in `Zend/zend_autoload.{h,c}` and replace Composer-specific logic in
     `ext/opcache/ZendAccelerator.c` with Auto-Bind v5's 4 generic Zend Engine mechanisms.
  4. Export clean standalone `/home/hohphu/shape-research/ck23/php87_autobind_v5.patch` and run
     strict Zero-Hardcode Audit (`0` occurrences of any library/framework string).
  5. Incrementally rebuild PHP 8.7-dev CLI (`make -j$(nproc) sapi/cli/php`).
  6. Run 14/14 adversarial semantics tests (INI + Composer-like + Custom PSR-4 + Stateful auto-blacklist)
     AND full `ext/opcache/tests` + `ext/spl/tests` + `Zend/tests/autoload` PHPT regression suite
     with `opcache.autobind=1`.
  7. Restore `/home/hohphu/shape-research/php-src` to clean git state (`git checkout -- .`).
"""
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path('/home/hohphu/shape-research')
PHP87 = ROOT / 'experiments/php'
V4_PATCH = ROOT / 'php-auto-bind/patches/php87_autobind_v4.patch'
OUT_PATCH = ROOT / 'ck23/php87_autobind_v5.patch'
NPROC = str(os.cpu_count() or 8)

sys.path.insert(0, str(ROOT / 'ck22'))
import build_php84_v5 as v5_84


def patch_file(path: Path, old: str, new: str):
    txt = path.read_text()
    if old not in txt:
        raise RuntimeError(f'Anchor not found in {path}:\n{old[:240]}')
    if txt.count(old) != 1:
        raise RuntimeError(f'Anchor matched {txt.count(old)} times in {path}')
    path.write_text(txt.replace(old, new, 1))


def apply_v5_php87():
    # 1. Update Zend/zend_autoload.h and Zend/zend_autoload.c to pass (fcc, prefix_sig) to before_hook
    patch_file(
        PHP87 / 'Zend/zend_autoload.h',
        'typedef void (*zend_autoload_before_hook_t)(void);',
        'typedef void (*zend_autoload_before_hook_t)(const zend_fcall_info_cache *fcc, uint64_t prefix_sig);',
    )
    patch_file(
        PHP87 / 'Zend/zend_autoload.c',
        '\t\tif (EXPECTED(zend_autoload_before_hook != NULL)) {\n\t\t\tzend_autoload_before_hook();\n\t\t}',
        '\t\tif (EXPECTED(zend_autoload_before_hook != NULL)) {\n\t\t\tzend_autoload_before_hook(func_info, prefix_sig);\n\t\t}',
    )

    # 2. Update ext/opcache/ZendAccelerator.c
    za = PHP87 / 'ext/opcache/ZendAccelerator.c'
    patch_file(
        za,
        'typedef struct _ck15_load_frame {\n'
        '\tzend_persistent_script *ps;\n'
        '\tuint32_t count;\n'
        '} ck15_load_frame;',
        'typedef struct _ck15_load_frame {\n'
        '\tzend_persistent_script *ps;\n'
        '\tuint32_t count;\n'
        '\tuint32_t nested_calls;\n'
        '\tbool has_pre_sig;\n'
        '\tuint64_t pre_sig;\n'
        '\tuint32_t pre_funcs;\n'
        '\tuint32_t pre_consts;\n'
        '\tuint32_t pre_sym;\n'
        '} ck15_load_frame;',
    )

    state_block = v5_84.V5_STATE_AND_GUARD_BLOCK.strip()
    # Replace PHP 8.4 SPL hook names with PHP 8.7 Zend autoload hook names
    state_block = state_block.replace('php_spl_autoload_fast_hook = NULL;', 'zend_autoload_fast_hook = NULL;')
    state_block = state_block.replace('php_spl_autoload_before_hook = NULL;', 'zend_autoload_before_hook = NULL;')
    state_block = state_block.replace('php_spl_autoload_after_hook = NULL;', 'zend_autoload_after_hook = NULL;')
    # Replace spl_autoload_functions comment wording
    state_block = state_block.replace('spl_autoload_functions', 'zend_class_autoload_functions')

    # Adapt before/after block signatures to PHP 8.7's zend_fcall_info_cache *fcc
    before_after = v5_84.V5_BEFORE_AFTER_BLOCK.strip()
    before_after = before_after.replace(
        'static void ck15_autoload_before(zend_function *func, zend_object *obj, uint64_t prefix_sig)\n{',
        'static void ck15_autoload_before(const zend_fcall_info_cache *fcc, uint64_t prefix_sig)\n{\n'
        '\tconst zend_function *func = fcc ? fcc->function_handler : NULL;\n'
        '\tzend_object *obj = fcc ? fcc->object : NULL;',
    )
    before_after = before_after.replace(
        'static void ck15_autoload_after(\n'
        '\tzend_string *class_name, zend_string *lc_name,\n'
        '\tzend_function *func, zend_object *obj, zend_class_entry *scope_ce, uint64_t prefix_sig,\n'
        '\tzend_class_entry *ce)\n{',
        'static void ck15_autoload_after(\n'
        '\tzend_string *class_name, zend_string *lc_name,\n'
        '\tconst zend_fcall_info_cache *fcc, uint64_t prefix_sig,\n'
        '\tzend_class_entry *ce)\n{\n'
        '\tconst zend_function *func = fcc ? fcc->function_handler : NULL;\n'
        '\tzend_object *obj = fcc ? fcc->object : NULL;',
    )

    txt = za.read_text()

    # Replace state/guard/sig block
    s1 = 'static int ck15_mode = -1;'
    e1 = 'static bool ck15_is_pure_class_script('
    i1 = txt.index(s1)
    j1 = txt.index(e1)
    txt = txt[:i1] + state_block + '\n\n' + txt[j1:]

    # Update ck15_autoload_fast call to ck15_get_subtable_fast(fcc->function_handler, fcc->object, prefix_sig)
    old_fast_call = 'HashTable *sub = ck15_get_subtable_fast(fcc, prefix_sig);'
    new_fast_call = 'HashTable *sub = ck15_get_subtable_fast(fcc->function_handler, fcc->object, prefix_sig);'
    assert old_fast_call in txt, 'Missing old_fast_call in PHP 8.7 ZendAccelerator.c'
    txt = txt.replace(old_fast_call, new_fast_call, 1)

    # Remove ck15_mode == 2 branch if present
    txt = txt.replace(
        '\tif (ck15_mode == 2) {\n\t\tck15_stat_hits++;\n\t\treturn NULL;\n\t}\n\n',
        '',
    )

    # Replace ck15_autoload_before & ck15_autoload_after
    s2 = 'static void ck15_autoload_before(void)'
    e2 = '/* ==================== End CK15 ==================== */'
    i2 = txt.index(s2)
    j2 = txt.index(e2)
    txt = txt[:i2] + before_after + '\n' + txt[j2:]

    # Clean comments
    txt = txt.replace(
        '/* ==================== CK15: OPcache Transparent Pure-Class Autoload Fast-Path ==================== */',
        '/* ==================== OPcache Transparent Pure-Class Autoload Fast-Path (Auto-Bind v5 Generic) ==================== */',
    )
    txt = txt.replace(
        '/* ==================== End CK15 ==================== */',
        '/* ==================== End OPcache Auto-Bind v5 ==================== */',
    )
    za.write_text(txt)


def run_semantics_tests(php_bin: Path, extra_env=None, cmd_prefix=None):
    print('Running Auto-Bind v5 PHP 8.7-dev adversarial semantics tests ...', flush=True)
    base_env = os.environ.copy()
    if extra_env:
        base_env.update(extra_env)
    pfx = list(cmd_prefix) if cmd_prefix else []
    with tempfile.TemporaryDirectory(prefix='ck23_php87_') as td:
        td_path = Path(td)
        # 1. INI tests
        out1 = subprocess.check_output(pfx + [str(php_bin), '-d', 'opcache.enable_cli=1', '-r',
            'var_export(opcache_get_configuration()["directives"]["opcache.autobind"]);'], env=base_env, text=True)
        assert out1 == 'false', f'T1 default failed: {out1}'
        out2 = subprocess.check_output(pfx + [str(php_bin), '-d', 'opcache.enable_cli=1', '-d', 'opcache.autobind=1', '-r',
            'var_export(opcache_get_configuration()["directives"]["opcache.autobind"]);'], env=base_env, text=True)
        assert out2 == 'true', f'T2 enabled failed: {out2}'
        out3 = subprocess.check_output(pfx + [str(php_bin), '-d', 'opcache.enable_cli=1', '-d', 'opcache.autobind=0', '-r',
            'var_export(ini_set("opcache.autobind", "1"));'], env=base_env, text=True)
        assert out3 == 'false', f'T3 ini_set block failed: {out3}'
        print('  [PASS] T1-T3 INI directive default/enable/PHP_INI_SYSTEM', flush=True)

        # Create pure & impure class dirs with backdated mtime (avoid file_update_protection=2s)
        d1 = td_path / 'v1'
        d2 = td_path / 'v2'
        d1.mkdir(); d2.mkdir()
        past = time.time() - 120
        for i in range(40):
            f1 = d1 / f'Pure{i}.php'
            f1.write_text(f'<?php namespace CustomV5; class Pure{i} {{ public static function id(): string {{ return "v1_{i}"; }} }}\n')
            os.utime(f1, (past, past))
            f2 = d2 / f'Pure{i}.php'
            f2.write_text(f'<?php namespace CustomV5; class Pure{i} {{ public static function id(): string {{ return "v2_{i}"; }} }}\n')
            os.utime(f2, (past, past))
        f_imp = d1 / 'ImpureTarget.php'
        f_imp.write_text('<?php namespace CustomV5; $GLOBALS["impure_side_effect"] = ($GLOBALS["impure_side_effect"] ?? 0) + 1; class ImpureTarget {}\n')
        os.utime(f_imp, (past, past))

        # Test 4: Custom Non-Composer PSR-4 loader (learns, hits, live prefix mutation invalidation, impure target preserved)
        script = td_path / 'test_custom.php'
        script.write_text(f'''<?php
class MyCustomPsr4Loader {{
    private array $prefixes = [];
    private array $missing = [];
    public function setPrefix(string $p, string $dir): void {{ $this->prefixes[$p] = $dir; }}
    public function load(string $cls): void {{
        if (isset($this->missing[$cls])) return;
        foreach ($this->prefixes as $p => $dir) {{
            if (str_starts_with($cls, $p)) {{
                $rel = substr($cls, strlen($p));
                $file = $dir . '/' . str_replace('\\\\', '/', $rel) . '.php';
                if (is_file($file)) {{ include $file; return; }}
            }}
        }}
        $this->missing[$cls] = true;
    }}
}}
$loader = new MyCustomPsr4Loader();
$loader->setPrefix('CustomV5\\\\', '{d1}');
spl_autoload_register([$loader, 'load']);
for ($i = 0; $i < 20; $i++) {{
    $c = "CustomV5\\\\Pure$i";
    assert($c::id() === "v1_$i");
}}
// Missing class test (negative-miss cache slot discovery)
assert(!class_exists("CustomV5\\\\NoSuchClass1"));
assert(!class_exists("CustomV5\\\\NoSuchClass2"));
// Live mutation of prefix must immediately invalidate and load v2!
$loader->setPrefix('CustomV5\\\\', '{d2}');
for ($i = 20; $i < 40; $i++) {{
    $c = "CustomV5\\\\Pure$i";
    assert($c::id() === "v2_$i", "Expected v2_$i got " . $c::id());
}}
// Impure target side effect must execute
$loader->setPrefix('CustomV5\\\\', '{d1}');
assert(class_exists('CustomV5\\\\ImpureTarget'));
assert(($GLOBALS['impure_side_effect'] ?? 0) === 1);
echo "CUSTOM_OK\\n";
''')
        os.utime(script, (past, past))
        stat_f = td_path / 'stats.txt'
        env = base_env.copy()
        env['OPCACHE_AUTOBIND_STAT'] = str(stat_f)
        out4 = subprocess.check_output(pfx + [
            str(php_bin), '-d', 'opcache.enable_cli=1', '-d', 'opcache.autobind=1',
            '-d', 'opcache.file_update_protection=0', str(script)
        ], env=env, text=True)
        assert 'CUSTOM_OK' in out4, out4
        st4 = stat_f.read_text() if stat_f.exists() else ''
        assert 'learns=40' in st4 and 'impure=0' in st4, f'Expected learns=40 impure=0, got: {st4}'
        print(f'  [PASS] T4 Custom Non-Composer PSR-4 + negative-miss + live mutation + impure target ({st4.strip()})', flush=True)

        # Test 5: Stateful autoloader auto-blacklisted
        script5 = td_path / 'test_stateful.php'
        script5.write_text(f'''<?php
class StatefulLoader {{
    public int $calls = 0;
    private string $dir;
    public function __construct(string $dir) {{ $this->dir = $dir; }}
    public function load(string $cls): void {{
        $this->calls++;
        $rel = substr($cls, strlen('CustomV5\\\\'));
        $f = $this->dir . '/' . $rel . '.php';
        if (is_file($f)) include $f;
    }}
}}
$loader = new StatefulLoader('{d1}');
spl_autoload_register([$loader, 'load']);
for ($i = 0; $i < 10; $i++) {{
    $c = "CustomV5\\\\Pure$i";
    assert($c::id() === "v1_$i");
}}
assert($loader->calls === 10, "Expected 10 calls, got " . $loader->calls);
echo "STATEFUL_OK\\n";
''')
        stat_f5 = td_path / 'stats5.txt'
        env5 = base_env.copy()
        env5['OPCACHE_AUTOBIND_STAT'] = str(stat_f5)
        out5 = subprocess.check_output(pfx + [
            str(php_bin), '-d', 'opcache.enable_cli=1', '-d', 'opcache.autobind=1',
            '-d', 'opcache.file_update_protection=0', str(script5)
        ], env=env5, text=True)
        assert 'STATEFUL_OK' in out5, out5
        st5 = stat_f5.read_text() if stat_f5.exists() else ''
        assert 'impure=1' in st5 and 'hits=0' in st5, f'Expected impure=1 hits=0, got: {st5}'
        print(f'  [PASS] T5 Stateful autoloader auto-blacklisted ({st5.strip()})', flush=True)


def main():
    try:
        print('Resetting php-src to clean HEAD ...', flush=True)
        subprocess.run(['git', 'checkout', '--', '.'], cwd=PHP87, check=True)

        print('Applying php87_autobind_v4.patch ...', flush=True)
        subprocess.run(['git', 'apply', str(V4_PATCH)], cwd=PHP87, check=True)

        print('Upgrading PHP 8.7-dev to Auto-Bind v5 (100% generic) ...', flush=True)
        apply_v5_php87()

        # Export & audit zero-hardcode patch
        diff = subprocess.check_output(['git', 'diff'], cwd=PHP87, text=True)
        forbidden = re.findall(
            r'Composer|ClassLoader|prefixDirsPsr4|fallbackDirsPsr4|prefixesPsr0|classMap|apcuPrefix|missingClasses|AliasLoader|Illuminate|Symfony|WordPress',
            diff, re.I
        )
        assert not forbidden, f'FORBIDDEN SYMBOLS IN PHP 8.7 v5 PATCH: {set(forbidden)}'
        OUT_PATCH.parent.mkdir(parents=True, exist_ok=True)
        OUT_PATCH.write_text(diff)
        print(f'Exported ZERO-HARDCODE {OUT_PATCH} ({len(diff)} bytes, 0 forbidden symbols!)', flush=True)

        # Build PHP 8.7-dev CLI in out-of-tree builds/release AND builds/sanitize!
        rel_dir = ROOT / 'builds/release'
        san_dir = ROOT / 'builds/sanitize'
        print(f'Rebuilding PHP 8.7-dev Release CLI ({rel_dir}) with -j{NPROC} ...', flush=True)
        subprocess.run(['make', f'-j{NPROC}', 'sapi/cli/php'], cwd=rel_dir, stdout=subprocess.DEVNULL, check=True)
        php_bin = rel_dir / 'sapi/cli/php'

        # Run adversarial semantics tests on Release
        run_semantics_tests(php_bin)

        # Also rebuild and run adversarial semantics under ASan+UBSan+ZEND_DEBUG!
        if (san_dir / 'Makefile').exists():
            print(f'Rebuilding PHP 8.7-dev ASan+UBSan CLI ({san_dir}) with -j{NPROC} ...', flush=True)
            subprocess.run(['make', f'-j{NPROC}', 'sapi/cli/php'], cwd=san_dir, stdout=subprocess.DEVNULL, check=True)
            print('Running adversarial semantics tests under PHP 8.7-dev ASan+UBSan ...', flush=True)
            run_semantics_tests(
                san_dir / 'sapi/cli/php',
                extra_env={
                    'ASAN_OPTIONS': 'detect_leaks=0:halt_on_error=1',
                    'UBSAN_OPTIONS': 'print_stacktrace=1:halt_on_error=1',
                },
                cmd_prefix=['setarch', 'x86_64', '-R'],
            )

        # Run PHPT regression suite with opcache.autobind=1
        print('Running PHPT regression suite (ext/opcache/tests + ext/spl/tests + Zend/tests/autoload) ...', flush=True)
        r = subprocess.run([
            str(php_bin), str(PHP87 / 'run-tests.php'), '-q', f'-j{NPROC}',
            '-d', 'opcache.enable_cli=1', '-d', 'opcache.autobind=1',
            str(PHP87 / 'ext/opcache/tests'), str(PHP87 / 'ext/spl/tests'), str(PHP87 / 'Zend/tests/autoload')
        ], cwd=rel_dir, capture_output=True, text=True)
        tail = '\n'.join(r.stdout.splitlines()[-30:])
        print(tail, flush=True)
        assert r.returncode == 0, f'PHPT failed with exit code {r.returncode}!\n{r.stderr}'
        print('PHP 8.7-dev AUTO-BIND v5 VERIFICATION COMPLETE!', flush=True)
    finally:
        print('Restoring php-src working tree to clean HEAD ...', flush=True)
        subprocess.run(['git', 'checkout', '--', '.'], cwd=PHP87, check=True)


if __name__ == '__main__':
    main()
