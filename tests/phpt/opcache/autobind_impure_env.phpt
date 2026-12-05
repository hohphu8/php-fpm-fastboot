--TEST--
OPcache Auto-Bind: impure autoloader reading getenv() is not falsely memoized
--EXTENSIONS--
opcache
--SKIPIF--
<?php
if (!function_exists('opcache_get_configuration')) die('skip opcache required');
$cfg = opcache_get_configuration();
if (!isset($cfg['directives']['opcache.autobind'])) die('skip opcache.autobind directive not available');
?>
--INI--
opcache.enable_cli=1
opcache.autobind=1
opcache.memory_consumption=64
--FILE--
<?php
$dir = __DIR__ . '/autobind_impure_env_tmp';
@mkdir($dir . '/v1', 0777, true);
@mkdir($dir . '/v2', 0777, true);

file_put_contents($dir . '/v1/Alpha.php', "<?php\nnamespace ImpureEnv;\nclass Alpha { public const SRC = 'v1'; }\n");
file_put_contents($dir . '/v1/Beta.php', "<?php\nnamespace ImpureEnv;\nclass Beta { public const SRC = 'v1'; }\n");
file_put_contents($dir . '/v2/Beta.php', "<?php\nnamespace ImpureEnv;\nclass Beta { public const SRC = 'v2'; }\n");

spl_autoload_register(function (string $class) use ($dir): void {
    if (!str_starts_with($class, 'ImpureEnv\\')) {
        return;
    }
    $ver = getenv('FASTBOOT_AB_VER') ?: 'v1';
    $short = substr($class, strlen('ImpureEnv\\'));
    $file = $dir . '/' . $ver . '/' . $short . '.php';
    if (is_file($file)) {
        require $file;
    }
});

putenv('FASTBOOT_AB_VER=v1');
echo \ImpureEnv\Alpha::SRC, "\n";

putenv('FASTBOOT_AB_VER=v2');
echo \ImpureEnv\Beta::SRC, "\n";
?>
--CLEAN--
<?php
$dir = __DIR__ . '/autobind_impure_env_tmp';
@unlink($dir . '/v1/Alpha.php');
@unlink($dir . '/v1/Beta.php');
@unlink($dir . '/v2/Beta.php');
@rmdir($dir . '/v1');
@rmdir($dir . '/v2');
@rmdir($dir);
?>
--EXPECT--
v1
v2
