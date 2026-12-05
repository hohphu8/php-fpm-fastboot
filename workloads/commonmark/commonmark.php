<?php
declare(strict_types=1);

require __DIR__ . '/commonmark_autoload.php';

use League\CommonMark\GithubFlavoredMarkdownConverter;
use Monolog\Formatter\JsonFormatter;
use Monolog\Handler\TestHandler;
use Monolog\Level;
use Monolog\Logger;

$converter = new GithubFlavoredMarkdownConverter([
    'html_input' => 'strip',
    'allow_unsafe_links' => false,
    'max_nesting_level' => 25,
]);

$markdown = <<<'MD'
# Runtime Performance Report — Service Cluster A

> Summary of **steady-state** worker latency across *independent* PHP applications.

## Throughput Matrix

| Service | Protocol | Warmup | Steady | Status |
| --- | --- | ---: | ---: | --- |
| `api-orders` | FastCGI | 80 | 400 | ~~draft~~ **verified** |
| `catalog-v2` | FastCGI | 80 | 400 | **verified** |
| `docs-render` | FastCGI | 80 | 320 | **verified** |

### Configuration Notes

- Autoloading resolves `PSR-4` prefixes with zero application edits.
- Checklists:
  - [x] Preserve `class_exists($name, false)` semantics
  - [x] Preserve per-request static property isolation
  - [x] Honor `opcache_invalidate()` and `opcache_reset()`
- Reference link: [PHP Documentation](https://www.php.net/manual/en/book.opcache.php)

```php
<?php
final class MetricRecord {
    public function __construct(public string $route, public float $ms) {}
}
```
MD;

$html = (string) $converter->convert($markdown);

$handler = new TestHandler(Level::Info);
$handler->setFormatter(new JsonFormatter());
$logger = new Logger('docs-portal');
$logger->pushHandler($handler);
$logger->info('rendered_markdown', [
    'doc' => 'cluster-a',
    'bytes' => strlen($html),
    'headings' => substr_count($html, '<h'),
    'tables' => substr_count($html, '<table'),
]);

$rec = $handler->getRecords()[0];
header('Content-Type: application/json');
echo json_encode([
    'doc' => 'cluster-a',
    'html_sha256' => hash('sha256', $html),
    'html_len' => strlen($html),
    'log_channel' => $rec->channel,
    'log_msg' => $rec->message,
    'log_ctx' => $rec->context,
], JSON_UNESCAPED_SLASHES);
