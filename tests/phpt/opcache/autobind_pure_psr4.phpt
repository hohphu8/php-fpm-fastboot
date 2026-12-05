--TEST--
OPcache Auto-Bind: pure PSR-4 autoloader resolves class hierarchy cleanly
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
opcache.validate_timestamps=1
--FILE--
<?php
$dir = __DIR__ . '/autobind_pure_psr4_tmp';
@mkdir($dir . '/Sub', 0777, true);

file_put_contents($dir . '/BaseItem.php', "<?php\nnamespace PurePsr4;\nclass BaseItem { public function tag(): string { return 'base'; } }\n");
file_put_contents($dir . '/Sub/ChildItem.php', "<?php\nnamespace PurePsr4\\Sub;\nclass ChildItem extends \\PurePsr4\\BaseItem { public function tag(): string { return parent::tag() . ':child'; } }\n");
file_put_contents($dir . '/DirectLeaf.php', "<?php\nnamespace PurePsr4;\nfinal class DirectLeaf { public const ID = 42; }\n");

class MiniPsr4Loader {
    public array $prefixMap;
    public function __construct(array $prefixMap) { $this->prefixMap = $prefixMap; }
    public function loadClass(string $class): void {
        foreach ($this->prefixMap as $prefix => $baseDir) {
            if (str_starts_with($class, $prefix)) {
                $rel = str_replace('\\', '/', substr($class, strlen($prefix)));
                $file = $baseDir . '/' . $rel . '.php';
                if (is_file($file)) {
                    require $file;
                    return;
                }
            }
        }
    }
}

$loader = new MiniPsr4Loader(['PurePsr4\\' => $dir]);
spl_autoload_register([$loader, 'loadClass']);

$cfg = opcache_get_configuration();
var_dump($cfg['directives']['opcache.autobind']);

$child = new \PurePsr4\Sub\ChildItem();
echo $child->tag(), "\n";
echo \PurePsr4\DirectLeaf::ID, "\n";
var_dump(class_exists('PurePsr4\\DoesNotExist'));
?>
--CLEAN--
<?php
$dir = __DIR__ . '/autobind_pure_psr4_tmp';
@unlink($dir . '/Sub/ChildItem.php');
@rmdir($dir . '/Sub');
@unlink($dir . '/BaseItem.php');
@unlink($dir . '/DirectLeaf.php');
@rmdir($dir);
?>
--EXPECT--
bool(true)
base:child
42
bool(false)
