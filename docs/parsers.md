# Parsers

← [AGENTS.md](../AGENTS.md)

## What & when

**Django standings parsers** under
[`src/ranking/management/modules/`](../src/ranking/management/modules/)
collect results and feed the rating and leaderboard pipeline. Use this area
when adding a standings source or fixing a broken scoreboard scrape.

## For the step-by-step playbook

**Read the [`add-parser` skill](../.agents/skills/add-parser/SKILL.md)** for
the module structure, the `Statistic.get_standings` contract, and safe
verification choices. It is loaded on
demand by Codex / Copilot / Gemini CLI / Antigravity / Claude Code.
See the [skills index in AGENTS.md](../AGENTS.md#skills) for how skills are discovered.

## Legacy PHP parsers

Legacy PHP schedule parsers live under
[`legacy/module/<host>/index.php`](../legacy/module/). A judge may exist in
one codebase or both. For a PHP parser, follow
[`Legacy schedule parser tests`](testing.md#legacy-schedule-parser-tests).

## Checking a parser

Run recorded parser fixtures offline without making network requests or changing
the development database:

```bash
docker compose exec dev ./manage.py test --keepdb ranking.tests.test_parsers
```

To select or record a fixture, see [testing.md](testing.md#parser-regression-tests).
`parse_statistic --no-update-results` is a live command and can still write
contest problems and event logs; use it only when those effects are acceptable.

## Download limits

- `REQ.get` limits transferred and decoded bodies, including error responses.
  One deadline covers redirects, reads, retry waits and waits for the proxy
  lock. The urllib connection and idle timeouts apply alongside it.
  See the `DEFAULT_*` constants in [http_limits.py](../src/utils/http_limits.py).
- The curl path also caps redirects and response headers. Redirects share the
  transfer budget with the final response. If a transfer fails after curl receives
  an HTTP status, the requester keeps the status for error handling and discards
  the incomplete body and subprocess diagnostics.
  See `curl_response` and `_capture_curl` in [the requester](../src/utils/requester/__init__.py).
- Each proxy-list source has a download deadline and limits on response size
  and entry count. A failed download falls back to the next source.
  [Proxy-list limits](../src/utils/proxy_list.py)

If a size budget is exceeded or the operation deadline expires, the requester raises
`ResponseLimitError`, stops retrying, and closes the response or terminates and
reaps curl. Only complete responses within the limits reach the cache.

## Resource-specific notes

- [Coding Contest](parsers/codingcontest.md) — public results and contest-scoped identities.
- [Universal Cup](parsers/ucup.md) — season ratings and special participation.
