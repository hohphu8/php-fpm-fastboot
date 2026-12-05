--TEST--
OPcache Auto-Bind: mid-request COW array mutation invalidates loader resolution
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
$dir = __DIR__ . '/autobind_cow_mut_tmp';
@mkdir($dir . '/old', 0777, true);
@mkdir($dir . '/new', 0777, true);

file_put_contents($dir . '/old/First.php', "<?php\nnamespace CowMut;\nclass First { public const ORIGIN = 'old'; }\n");
file_put_contents($dir . '/old/Second.php', "<?php\nnamespace CowMut;\nclass Second { public const ORIGIN = 'old'; }\n");
file_put_contents($dir . '/new/Second.php', "<?php\nnamespace CowMut;\nclass Second { public const ORIGIN = 'new'; }\n");

class NestedMapLoader {
    public array $prefixes;
    public function __construct(array $prefixes) { $this->prefixes = $prefixes; }
    public function load(string $class): void {
        foreach ($this->prefixes as $prefix => $dirs) {
            if (str_starts_with($class, $prefix)) {
                $short = substr($class, strlen($prefix));
                foreach ($dirs as $base) {
                    $path = $base . '/' . $short . '.php';
                    if (is_file($path)) {
                        require $path;
                        return;
                    }
                }
            }
        }
    }
}

$shared = ['CowMut\\' => [$dir . '/old']];
$copy = $shared; // force refcount > 1 for COW separation on mutation
$loader = new NestedMapLoader($shared);
spl_autoload_register([$loader, 'load']);

echo \CowMut\First::ORIGIN, "\n";

// Mutate nested array entry mid-request via COW
$loader->prefixes['CowMut\\'][0] = $dir . '/new';

echo \CowMut\Second::ORIGIN, "\n";
echo count($copy['CowMut\\']), "\n";
?>
--CLEAN--
<?php
$dir = __DIR__ . '/autobind_cow_mut_tmp';
@unlink($dir . '/old/First.php');
@unlink($dir . '/old/Second.php');
@unlink($dir . '/new/Second.php');
@rmdir($dir . '/old');
@rmdir($dir . '/new');
@rmdir($dir);
?>
--EXPECT--
old
new
1
