---
name: add-parser
description: >-
  Add, fix, debug, or review a Django standings parser in
  src/ranking/management/modules/, including Statistic.get_standings,
  leaderboard scraping, safe updates to saved results, and offline regression
  fixtures. Excludes legacy PHP schedule parsers.
---

# Add, fix, or review a CLIST parser

Judge parsers live in `src/ranking/management/modules/`. Most expose a
`Statistic` class that subclasses `BaseModule`; some extend another parser.
Read two similar modules before editing.

## The contract

Implement `Statistic.get_standings(self, users=None, statistics=None, **kwargs)`
using the contest metadata on `self` (`url`, `key`, `info`,
`standings_url`, `resource`). Return site-specific standings in the shape
below. Use a similar existing module for the request and row mapping; there
is no shared response schema across judges.

### Return shape

For a standings update, `get_standings` returns a dict with `result` mapping
`member -> row`. Common row keys:

- `member` (**required**, str) — stable per-user handle/id.
- `place`, `solving`, `name`.
- `problems` — `{short: {'result': '+', 'time': '01:23', ...}}` per-problem.
- `info` — extra per-row data (avatar, rating, country…).

Optional dict keys alongside `result`: `problems` (contest problem list),
`url`, `options`, `hidden_fields`, `season`.

### Rules of the road

- Use `REQ` (`from ...common import REQ`) for HTTP — never raw `requests`. It
  handles cookies, proxies, retries. `REQ.get(url, post=..., return_json=True,
  headers=...)`.
- Reuse helpers in `src/utils/`: `regex`, `timetools`, and
  `clist.templatetags.extras.get_item` for safe nested lookups.
- Raise `ExceptionParseStandings` (from `.excepts`) on bad/unexpected responses,
  not bare `Exception`.
- Keep it minimal and match the style of neighboring modules. Don't add new
  dependencies.
- Optional methods only if needed: `get_users_infos(users, resource, accounts,
  pbar)` (profile/rating data), `get_source_code(contest, problem)`.

Good clean references to read: `highload.py`, `algorithm_yandex.py`,
`codeforces_gym.py`. For HTML scraping (not JSON) look at modules using
`REQ.get(...)` + parsing.

## Can these standings safely replace saved results?

Trace the update in
[parse_statistic.py](../../../src/ranking/management/commands/parse_statistic.py).
Contest-wide updates can delete omitted `Statistics` rows. A nonempty
`users` selection bypasses that deletion. Both paths rebuild `addition`
(including `problems`) for updated members and can reset missing `place`
and `solving` to `None` and `0`.

- **Coverage.** Check response status, shape and expected pages for the
  requested scope. Use available IDs and metadata to detect participants
  moving between pages, wrong page numbers and changes in participant or
  page counts, problem keys or visibility. Only for full scans, including
  unpaged responses, compare the unique participant count before filtering
  with any reported total.
- **Identity.** Check for duplicate IDs and colliding `member` keys within
  and across pages before a dict can overwrite rows. Recover a missing
  handle only from a unique stable ID match. Omit unresolved accounts with
  `keep_results` only if the remaining update is safe. Otherwise reject it.
- **Reparse.** Check first import and reparse. `statistics` maps account keys
  to saved additions. `more_statistics` carries `place` and `score`. Both can
  be filtered or empty. Allow absent optional fields and interpret nulls
  per source. For incomplete breakdowns, fill only unknown values from
  saved data for the same member and visible problem. Respect explicit
  `0`, `False`, corrections and removals.
- **Partial updates.** Use `keep_results=True` through the last partial batch
  to protect omitted rows from deletion. It does not merge returned rows or
  protect the contest problem list. With `--no-stats`, the command rejects
  this mode if saved rows are candidates for deletion. For resumable scans,
  list cursor keys in `result_info_fields` so they advance with saved results.
  Set `require_statistics_update=True` while batches remain and reset the
  cursor on completion.
- **Unsafe response.** If pages disagree or an incomplete response could
  erase data, raise `ExceptionParseStandings` before returning results.
  For retryable failures, pass `preserve_reparse=True` to keep an existing
  `--reparse` request pending.

## Verification

For persistence risks, use an isolated Django `TestCase` with HTTP mocked
and external side effects disabled. Seed saved rows, apply changed input
through `Command().parse_statistic(...)` and reload `Statistics` and `Contest`.
Check intended updates and preservation by member key, including places,
scores, breakdowns, metadata and cursor or retry state as applicable.
Verify rejected input leaves saved results intact. A `Completed` status
or a selected-user fixture alone cannot establish this.

Group variants of the same regression with `subTest` or parameterization.
See [test_hackerrank.py](../../../src/ranking/tests/test_hackerrank.py) for
page variants and [test_codearena.py](../../../src/ranking/tests/test_codearena.py)
for a hidden leaderboard between two published results.

Run a relevant recorded fixture offline when one exists:

```bash
docker compose exec dev ./manage.py test --keepdb ranking.tests.test_parsers
```

See [parser regression tests](../../../docs/testing.md#parser-regression-tests)
for fixture selection and recording. Recording makes live requests and writes
fixture files. `parse_statistic` also makes live requests and can write to the
development database even with `--no-update-results` (contest problems and
event logs). Use it only when the task calls for a live parse and those effects
are acceptable; consult `./manage.py parse_statistic --help` for current flags.

## Wiring a brand-new judge

A parser file alone isn't enough for a *new* site: a `Resource` + its `Module`
(`Module.path = ranking.management.modules.<host>`) must exist in the DB. If the
resource already exists, just edit/add the `.py`. If it's a new resource, say so
and confirm how the resource row should be created before assuming.

## When done, report

Module changed, fixture/test commands and results, and whether any live
requests or database writes were performed.
