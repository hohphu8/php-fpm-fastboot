<?php
declare(strict_types=1);

require __DIR__ . '/commonmark_autoload.php';

use League\CommonMark\GithubFlavoredMarkdownConverter;
use Monolog\Formatter\LineFormatter;
use Monolog\Handler\TestHandler;
use Monolog\Level;
use Monolog\Logger;

$converter = new GithubFlavoredMarkdownConverter([
    'html_input' => 'escape',
    'allow_unsafe_links' => false,
    'max_nesting_level' => 20,
]);

$markdown = <<<'MD'
# Incident Runbook — Cache Invalidation & Deployments

1. Verify `opcache.validate_timestamps` policy before rolling workers.
2. Call `opcache_invalidate($path, true)` for modified PHP files.
3. Confirm worker health endpoint returns `200 OK`.

| Step | Owner | Expected Window | Auto-Rollback |
| --- | --- | --- | --- |
| Canary 5% | SRE | 5m | Yes |
| Regional 50% | SRE | 15m | Yes |
| Global 100% | Release | 30m | Manual |

```bash
php -d opcache.enable_cli=1 -v
```

> **Note:** Never share mutable static state across FastCGI requests.
MD;

$html = (string) $converter->convert($markdown);

$handler = new TestHandler(Level::Notice);
$handler->setFormatter(new LineFormatter("[%level_name%] %message%\n"));
$logger = new Logger('runbook-engine');
$logger->pushHandler($handler);
$logger->notice('rendered_runbook', [
    'doc' => 'invalidation-runbook',
    'bytes' => strlen($html),
    'lists' => substr_count($html, '<ol'),
]);

$rec = $handler->getRecords()[0];
header('Content-Type: application/json');
echo json_encode([
    'doc' => 'invalidation-runbook',
    'html_sha256' => hash('sha256', $html),
    'html_len' => strlen($html),
    'log_channel' => $rec->channel,
    'log_msg' => $rec->message,
    'log_ctx' => $rec->context,
], JSON_UNESCAPED_SLASHES);
