# Pollen Connector (WordPress plugin)

Working prototype of the two homosapien.me integrations, built to the designs
agreed with JT. It is a reference implementation for the WordPress side: adopt
it as is, or lift the pieces into the existing plugin set.

## What it does

**Cached topic summaries.** Every interest term gets a Pollen summary generated
ahead of time and stored in term meta. The popup endpoint only ever reads the
cache; nothing calls Pollen on a page view. A miss answers "summary coming
soon" and queues the term. Summaries refresh after 30 days, and editing or
adding an interest re-queues it.

**Agent tasks.** A `pollen_agent_task` post holds a plain-language description
and a plain-language schedule ("every morning", "mondays at 9", "weekdays at
8:30"). The phrase is parsed once at save time; a phrase the parser does not
understand falls back to daily at 8 and the `schedule_fallback_used` meta says
so, so the UI can tell the user. Results are stored as dated
`pollen_agent_result` posts (with sources), optionally emailed.

**One queue, one worker.** Both features feed the same queue table and one
worker processes it, at most 4 Pollen calls per minute (headroom under the
API's 6/min), with exponential backoff on failures and a full stop when the
API answers 429. The two features cannot starve each other.

## Install

1. Copy `pollen-connector/` into `wp-content/plugins/` and activate.
2. In `wp-config.php` (server side only, never in the database):

```php
define( 'POLLEN_API_URL', 'https://pollen.organized.info' );
define( 'POLLEN_API_KEY', '<the live key>' );
define( 'POLLEN_INTEREST_TAXONOMY', 'interest' ); // whatever holds interests
```

3. WP-Cron on page views is too unreliable for a worker that must run every
   minute. Use real cron:

```php
define( 'DISABLE_WP_CRON', true );
```

```cron
* * * * * php /path/to/wp/wp-cron.php
```

## Popup endpoint

`GET /wp-json/pollen/v1/summary?term_id=N`

Ready: `{"status":"ready","term":...,"summary":...,"sources":[{title,url,authority}],"generated_at":...}`
Render the sources list under the summary; showing sources is the point of
Pollen.

Pending: `{"status":"pending","term":...,"message":"summary coming soon"}`

## Admin page

Tools -> Pollen Connector (read only, `manage_options`): key configured,
API base, taxonomy, worker budget and next run, cached-summary count, queue
counts by status, and the last 10 queue rows with errors. First place to look
when summaries stop appearing.

## Uninstall

Deleting the plugin from the Plugins screen removes everything it created:
the queue table, all `pollen_*` term meta, all task and result posts, the
cron events and the worker transients. Deactivating alone only stops the
cron ticks.

## Notes

- The Pollen API answers `{"ok":true,"outputs":"<text>","rag_sources":[...]}`;
  a generation takes 30-60s, which is why everything is queued.
- Rate limit discipline lives in ONE place (the worker). Do not add other
  callers of `/api/v1/generate` on this site without routing them through the
  queue.
- Values stored through `update_term_meta` / `update_post_meta` /
  `wp_insert_post` are wrapped in `wp_slash()`. The meta API unslashes its
  input, which silently corrupts JSON (quotes and `\uXXXX` escapes in source
  titles) and strips backslashes from text. Keep the `wp_slash()` calls if
  you lift the storage code.
- The agent-task prompt prefix ("Answer as a scheduled briefing...") is
  sometimes echoed back at the start of the model's answer. Cosmetic; reword
  in `Pollen_Agent_Tasks::enqueue_due_tasks()` if it bothers users.

## Verified end to end (staging, 2026-12-24)

Tested on WordPress 6.x + PHP 8.4 (SQLite) against the live Pollen API:
activation (table + crons created), interest scan and enqueue, worker ticks
with real generations, summary + sources cached in term meta, popup endpoint
(ready and pending paths, miss enqueues), agent task save -> schedule parse ->
due tick -> dated result post with sources, Tools page, and full uninstall
cleanup. All files pass `php -l`.
