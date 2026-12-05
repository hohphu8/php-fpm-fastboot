--TEST--
OPcache Auto-Bind: multi-level inheritance, interfaces, traits, and LSB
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
$dir = __DIR__ . '/autobind_inherit_tmp';
@mkdir($dir, 0777, true);

file_put_contents($dir . '/Contract.php', "<?php\nnamespace InhTest;\ninterface Contract { public function describe(): string; }\n");
file_put_contents($dir . '/StampTrait.php', "<?php\nnamespace InhTest;\ntrait StampTrait { public function stamp(): string { return 'stamped:' . static::KIND; } }\n");
file_put_contents($dir . '/BaseNode.php', "<?php\nnamespace InhTest;\nabstract class BaseNode implements Contract { use StampTrait; public const KIND = 'base'; public function describe(): string { return 'base'; } }\n");
file_put_contents($dir . '/LeafNode.php', "<?php\nnamespace InhTest;\nclass LeafNode extends BaseNode { public const KIND = 'leaf'; public function describe(): string { return parent::describe() . '->leaf'; } }\n");

spl_autoload_register(static function (string $class) use ($dir): void {
    if (str_starts_with($class, 'InhTest\\')) {
        $file = $dir . '/' . substr($class, strlen('InhTest\\')) . '.php';
        if (is_file($file)) {
            require $file;
        }
    }
});

$leaf = new \InhTest\LeafNode();
var_dump($leaf instanceof \InhTest\Contract);
var_dump($leaf instanceof \InhTest\BaseNode);
echo $leaf->describe(), "\n";
echo $leaf->stamp(), "\n";
?>
--CLEAN--
<?php
$dir = __DIR__ . '/autobind_inherit_tmp';
foreach (['Contract.php', 'StampTrait.php', 'BaseNode.php', 'LeafNode.php'] as $f) {
    @unlink($dir . '/' . $f);
}
@rmdir($dir);
?>
--EXPECT--
bool(true)
bool(true)
base->leaf
stamped:leaf
