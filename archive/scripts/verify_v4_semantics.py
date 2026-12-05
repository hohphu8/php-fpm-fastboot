#!/usr/bin/env python3
"""Strict verification suite for Auto-Bind v4 (PHP 8.4.28 & PHP 8.7-dev):
Tests INI `opcache.autobind`, `opcache_get_configuration()`, Laravel AliasLoader fast-miss skips,
and all 7 adversarial AliasLoader edge cases (registered alias, dynamic mid-request alias,
real-time facade prefix, dynamic setFacadeNamespace, subclass override, monkey-patched AliasLoader.php,
and shadowed Illuminate\\Foundation\\str_starts_with).
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

PHP_BIN = Path(sys.argv[1]) if len(sys.argv) > 1 else Path('/opt/pab-lab/php84-v4/bin/php')
OPCACHE_FLAGS = ['-d', 'zend_extension=opcache.so', '-d', 'opcache.enable_cli=1', '-d', 'opcache.file_update_protection=0']


def run_php(code: str, autobind: bool, extra_env=None, extra_args=None):
    cmd = [str(PHP_BIN), *OPCACHE_FLAGS, f'-d', f'opcache.autobind={1 if autobind else 0}']
    if extra_args:
        cmd += extra_args
    cmd += ['-r', code]
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    r = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f'PHP exited {r.returncode}:\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}')
    return r.stdout.strip()


def test_ini_config():
    off = run_php('echo json_encode(opcache_get_configuration()["directives"]["opcache.autobind"]);', autobind=False)
    on = run_php('echo json_encode(opcache_get_configuration()["directives"]["opcache.autobind"]);', autobind=True)
    assert off == 'false', f'Expected false, got {off}'
    assert on == 'true', f'Expected true, got {on}'
    print('  [PASS] 1. opcache.autobind INI default=false, enabled=true, visible in opcache_get_configuration()')


def test_alias_loader_normal_and_edge_cases():
    with tempfile.TemporaryDirectory(prefix='ck17_alias_') as td:
        td = Path(td)
        # Write exact Laravel 12-compatible AliasLoader in clean file
        (td / 'AliasLoader.php').write_text(r'''<?php
namespace Illuminate\Foundation;

class AliasLoader
{
    protected $aliases;
    protected $registered = false;
    protected static $facadeNamespace = 'Facades\\';
    protected static $instance;
    public static $facadeCalls = [];

    private function __construct($aliases) { $this->aliases = $aliases; }
    public static function getInstance(array $aliases = []) {
        if (is_null(static::$instance)) return static::$instance = new static($aliases);
        static::$instance->setAliases(array_merge(static::$instance->getAliases(), $aliases));
        return static::$instance;
    }
    public function load($alias)
    {
        if (static::$facadeNamespace && str_starts_with($alias, static::$facadeNamespace)) {
            $this->loadFacade($alias);
            return true;
        }
        if (isset($this->aliases[$alias])) {
            return class_alias($this->aliases[$alias], $alias);
        }
    }
    protected function loadFacade($alias) {
        static::$facadeCalls[] = $alias;
        $short = substr($alias, strrpos($alias, '\\') + 1);
        $ns = substr($alias, 0, strrpos($alias, '\\'));
        eval("namespace {$ns}; class {$short} { public static function who() { return '{$alias}'; } }");
    }
    public function alias($alias, $class) { $this->aliases[$alias] = $class; }
    public function register() {
        if (! $this->registered) { spl_autoload_register($this->load(...), true, true); $this->registered = true; }
    }
    public function getAliases() { return $this->aliases; }
    public function setAliases(array $aliases) { $this->aliases = $aliases; }
    public static function setFacadeNamespace($ns) { static::$facadeNamespace = rtrim($ns, '\\').'\\'; }
}
''')
        # Write 5 normal PSR-4-like classes
        for i in range(1, 6):
            (td / f'Normal{i}.php').write_text(f'<?php namespace Demo; class Normal{i} {{ const ID = {i}; }}\n')

        # Test 2, 3, 4, 5, 6: normal skips + registered alias + dynamic alias + facade + dynamic setFacadeNamespace
        stat_file = td / 'stat.txt'
        script = f'''
require "{td}/AliasLoader.php";
spl_autoload_register(function($c) {{
    if (str_starts_with($c, "Demo\\\\")) {{
        $f = "{td}/" . substr($c, 5) . ".php";
        if (is_file($f)) require $f;
    }}
}});
$al = \\Illuminate\\Foundation\\AliasLoader::getInstance(["ShortOne" => \\Demo\\Normal1::class]);
$al->register();

// 1) Normal classes (must skip AliasLoader in C and load via fallback autoloader)
$sum = \\Demo\\Normal2::ID + \\Demo\\Normal3::ID + \\Demo\\Normal4::ID;

// 2) Registered alias (must NOT skip, must alias)
$s1 = \\ShortOne::ID;

// 3) Dynamic alias added AFTER skips (must NOT skip)
$al->alias("DynFive", \\Demo\\Normal5::class);
$s5 = \\DynFive::ID;

// 4) Real-time facade with default Facades\\ prefix (must NOT skip)
$f1 = \\Facades\\App\\MySvc::who();

// 5) Dynamic setFacadeNamespace (must NOT skip)
\\Illuminate\\Foundation\\AliasLoader::setFacadeNamespace("CustomFac\\\\");
$f2 = \\CustomFac\\Sub\\Other::who();

echo json_encode([
    "sum" => $sum, "s1" => $s1, "s5" => $s5, "f1" => $f1, "f2" => $f2,
    "facades" => \\Illuminate\\Foundation\\AliasLoader::$facadeCalls,
]);
'''
        res_off = run_php(script, autobind=False)
        res_on = run_php(script, autobind=True, extra_env={'CK15_AUTOBIND_STAT': str(stat_file)})
        assert res_off == res_on, f'Mismatch!\nOFF: {res_off}\nON:  {res_on}'
        st = stat_file.read_text().strip()
        assert 'alias_skips=' in st and int(st.split('alias_skips=')[1].split()[0]) >= 4, f'Expected alias_skips>=4, got: {st}'
        print(f'  [PASS] 2-6. Normal skips + alias + dynamic alias + Facades\\ + setFacadeNamespace exact match ({st})')

        # Test 7: Subclass overriding load() MUST NOT be skipped
        sub_script = f'''
require "{td}/AliasLoader.php";
class SubAliasLoader extends \\Illuminate\\Foundation\\AliasLoader {{
    public static $subCalls = 0;
    public function __construct() {{}}
    public function load($alias) {{
        self::$subCalls++;
        return parent::load($alias);
    }}
    public function regSub() {{ spl_autoload_register($this->load(...), true, true); }}
}}
spl_autoload_register(function($c) {{
    if (str_starts_with($c, "Demo\\\\")) require "{td}/" . substr($c, 5) . ".php";
}});
$sub = new SubAliasLoader();
$sub->setAliases([]);
$sub->regSub();
$x = \\Demo\\Normal1::ID + \\Demo\\Normal2::ID;
echo json_encode(["x" => $x, "subCalls" => SubAliasLoader::$subCalls]);
'''
        assert run_php(sub_script, autobind=False) == run_php(sub_script, autobind=True)
        assert json.loads(run_php(sub_script, autobind=True))['subCalls'] == 2
        print('  [PASS] 7. Subclass overriding AliasLoader::load() is NEVER skipped')

        # Test 8: Monkey-patched AliasLoader.php with extra side-effect MUST be rejected by bytecode verifier
        (td / 'PatchedAliasLoader.php').write_text(r'''<?php
namespace Illuminate\Foundation;

class AliasLoader
{
    protected $aliases = [];
    protected static $facadeNamespace = 'Facades\\';
    public static $sideEffects = 0;
    public function load($alias)
    {
        self::$sideEffects++;
        if (static::$facadeNamespace && str_starts_with($alias, static::$facadeNamespace)) {
            return true;
        }
        if (isset($this->aliases[$alias])) {
            return class_alias($this->aliases[$alias], $alias);
        }
    }
    public function register() { spl_autoload_register($this->load(...), true, true); }
}
''')
        patch_script = f'''
require "{td}/PatchedAliasLoader.php";
spl_autoload_register(function($c) {{
    if (str_starts_with($c, "Demo\\\\")) require "{td}/" . substr($c, 5) . ".php";
}});
$al = new \\Illuminate\\Foundation\\AliasLoader();
$al->register();
$x = \\Demo\\Normal1::ID + \\Demo\\Normal2::ID;
echo json_encode(["x" => $x, "sideEffects" => \\Illuminate\\Foundation\\AliasLoader::$sideEffects]);
'''
        out_p_off = run_php(patch_script, autobind=False)
        out_p_on = run_php(patch_script, autobind=True)
        assert out_p_off == out_p_on and json.loads(out_p_on)['sideEffects'] == 2, f'{out_p_off} vs {out_p_on}'
        print('  [PASS] 8. Monkey-patched AliasLoader.php rejected by bytecode proof (sideEffects preserved)')

        # Test 9: Shadowed Illuminate\Foundation\str_starts_with() MUST disable fast-skip
        shadow_script = f'''
namespace Illuminate\\Foundation {{
    $GLOBALS["shadow_hits"] = 0;
    function str_starts_with($h, $n) {{
        $GLOBALS["shadow_hits"]++;
        return \\str_starts_with($h, $n);
    }}
}}
namespace {{
    require "{td}/AliasLoader.php";
    spl_autoload_register(function($c) {{
        if (str_starts_with($c, "Demo\\\\")) require "{td}/" . substr($c, 5) . ".php";
    }});
    $al = \\Illuminate\\Foundation\\AliasLoader::getInstance([]);
    $al->register();
    $x = \\Demo\\Normal1::ID + \\Demo\\Normal2::ID;
    echo json_encode(["x" => $x, "shadow_hits" => $GLOBALS["shadow_hits"]]);
}}
'''
        out_s_off = run_php(shadow_script, autobind=False)
        out_s_on = run_php(shadow_script, autobind=True)
        assert out_s_off == out_s_on and json.loads(out_s_on)['shadow_hits'] == 2, f'{out_s_off} vs {out_s_on}'
        print('  [PASS] 9. Shadowed Illuminate\\Foundation\\str_starts_with() disables fast-skip safely')


if __name__ == '__main__':
    print(f'=== Verifying Auto-Bind v4 Semantics on {PHP_BIN} ===')
    test_ini_config()
    test_alias_loader_normal_and_edge_cases()
    print('ALL 9/9 V4 SEMANTIC & ALIASLOADER GUARD TESTS PASSED!')
