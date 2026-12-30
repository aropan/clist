# Infrastructure

← [AGENTS.md](../AGENTS.md)

How CLIST is containerized and operated. **High-risk area** — change only with a plan.

## Docker Compose services ([`docker-compose.yml`](../docker-compose.yml))

| Service | Role |
|---------|------|
| `dev` | Local development: `runserver 0.0.0.0:10042` + RQ workers. Long-running. |
| `prod` | Production app, run via supervisord. |
| `db` | PostgreSQL 18 plus `pg_repack` 1.5.3 (built via the `postgres` Dockerfile stage) |
| `backup` | On-demand PostgreSQL logical backup tool in the `tools` profile |
| `redis` | Non-persistent shared Django cache; production RQ and Channels use the Redis process inside `prod`, with RDB stored in `./volumes/redis_data` |
| `pgadmin` | Postgres admin UI |
| `nginx` | Reverse proxy (`nginx:stable-alpine` + crond) |
| `certbot` | TLS certificate renewal |
| `netdata` | System metrics |
| `legacy` | Legacy PHP app (`legacy/Dockerfile`, `php:8.6.0-fpm-trixie`) served alongside Django |
| `loki`, `alloy`, `grafana` | Log collection, aggregation, and dashboards |
| `rustrak` | Error tracking, cron monitoring, and request tracing |

PostgreSQL and Redis expose Compose health checks. Database-dependent services
start only after PostgreSQL accepts connections, and `prod`, `dev` and `legacy`
additionally run their own PostgreSQL wait loop before starting application
processes. The in-container wait is
intentional: unlike `docker compose up`, Docker restart policies do not reevaluate
Compose dependency conditions after a daemon or host restart. Nginx remains
independent so static files, certificate challenges and monitoring endpoints are not
blocked by an application database outage.

## PostgreSQL backups

The `backup` Compose profile creates an online logical backup of every connectable
non-template database in `db`, including `rustrak`, plus roles and tablespaces.
Redis, media/shared files, Rustrak's ingest spool and source maps, certificates,
`.env` files, and other Docker volumes are outside this backup.

Production RQ state is stored separately in `volumes/redis_data/dump.rdb`; it is not
part of the PostgreSQL backup. Before maintenance where exact queue state matters,
stop task producers and workers, run `docker compose exec -T prod redis-cli SAVE`,
then snapshot `volumes/redis_data`. This Redis uses RDB without AOF, so a clean
container shutdown is persisted, while a sudden host failure can lose changes since
the most recent snapshot. The separate `redis` service is only a cache and has both
RDB and AOF disabled.

Build the tool image:

```bash
docker compose build backup
```

Run a discovery-only check, then create a backup:

```bash
./src/scripts/backup-postgres.bash --dry-run
./src/scripts/backup-postgres.bash
```

Backups are written to `backups/postgres/` by default. Use
`CLIST_BACKUP_DIR=/another/host/path` to override the destination. The defaults
are two parallel workers per database, compression level 6, and retention of verified
backups for seven days. Override them with `--jobs`, `--compression`, and
`--retention-days`; setting retention to `0` disables deletion. A low-space warning
requires an explicit `--allow-low-space` override.

Each completed `postgresql-<UTC>` directory contains `globals.sql`, one compressed
directory-format archive per database, `manifest.json`, and `SHA256SUMS`. Work is
written to a hidden `.in-progress` directory on the same host mount and renamed only
after every archive passes `pg_restore --list` and all checksums are written. The Rich
display shows the current step, database and tables, bytes written, elapsed time, and
an approximate ETA; PostgreSQL does not provide an exact total for `COPY TO`.

Restoration is destructive and should first be tested on a separate empty PostgreSQL
18 cluster. Verify `SHA256SUMS`, stop writers, restore `globals.sql` first, then
restore every database archive listed in `manifest.json` with `pg_restore`. Run
application smoke tests before enabling writers again.

The active cluster is mounted from `volumes/postgres_data`. The previous PostgreSQL
14 cluster is retained outside Compose at `volumes/postgres_data_14` as a recovery
reference. Once PostgreSQL 18 has accepted new writes, PostgreSQL 14 is stale and is
not a direct rollback target without a separate data synchronization step.

## Rustrak setup

In the `db` PostgreSQL cluster, create the `rustrak` database and a dedicated
login role named `rustrak` that owns it. Give the Rustrak container write access
to its data directory.

```bash
mkdir -p volumes/rustrak_data
sudo chown 65532:65532 volumes/rustrak_data
```

Use the [environment template](../.env.rustrak.template) to configure the database
connection, administrator, and session key in `.env.rustrak`. Initialize the
managed image (adopting a running versioned container if present), then start Rustrak:

```bash
./src/scripts/update_rustrak.py --initialize
docker compose up -d rustrak
docker compose exec -T prod curl -fsS -o /dev/null http://rustrak:8080/health/ready
```

With existing data and no managed state, start the previous Rustrak version before
initializing; a new image can only be initialized directly on an empty installation.

Set up DNS and issue a TLS certificate for `rustrak.clist.by` through the
[HTTP-01 challenge location](../config/nginx/conf.d/certbot.conf). Validate and
reload Nginx with [the Rustrak vhost](../config/nginx/conf.d/rustrak.conf). Ensure
`ALLOWED_HOSTS` in `src/.env.prod` includes the domain, then
[apply the production settings](#reload-production-settings) before signing in.

Grant `true_coders.can_rustrak_auth` to the relevant users or groups in Django
admin. If the permission is missing, create `can_rustrak_auth` on the
`true_coders.Coder` content type in the Django shell. Users sign in to CLIST,
then to Rustrak.

### GitHub integration

Ensure `PUBLIC_URL` in `.env.rustrak` matches the external Rustrak URL before
connecting GitHub. The [Rustrak Nginx vhost](../config/nginx/conf.d/rustrak.conf)
allows signed POST requests to `/api/github/webhook` without a CLIST session;
Rustrak verifies the webhook signature. The UI and other API routes still
require CLIST authentication.

Follow the [Rustrak GitHub integration guide](https://rustrak.dev/configuration/github/)
to create a private GitHub App and grant it access only to the required repository.
Link the repository in the Rustrak project settings and add the Django path mappings
`/usr/src/clist/` → `src/`, then an empty stack root → `src/` for relative frame
filenames. Rustrak applies the first matching mapping. Keep automatic GitHub issue
creation disabled, and review any issue or synced comment before publishing it to
a public repository.

Verify a successful webhook delivery in the GitHub App and a source link in Rustrak.
Use `Fixes <issue-id>` in commit messages to resolve Rustrak issues when the commit
reaches the default branch.

### Cron monitoring

In Rustrak, create an API token under **Settings → API Tokens** with access to
**All authorized projects**. Allow it to create projects and manage retention
and monitors. Save it as `RUSTRAK_API_TOKEN` in `.env.rustrak`. For Telegram cron
alerts, include access to manage integrations and alert rules, and fill in the
Telegram settings in `.env.rustrak`.

Run the [provisioner](../src/scripts/provision_rustrak.py) to set up the `clist`
project, cron monitors, retention, and optional alerts. Rerun it when the
provisioned settings change.

```bash
docker compose exec -T prod python scripts/provision_rustrak.py --env-file - < .env.rustrak
```

Use `dev` in this command to apply definitions from the working tree. Keep the
monitor definitions in sync with the cron schedules.

In `.env.monitoring`, set `SENTRY_DSN=http://<sentry_key>@rustrak:8080/<project_id>`
using the key and project ID from the `clist` DSN. Recreate `prod` and `legacy` to
apply it, then verify errors and cron check-ins in Rustrak. After that check,
retire any previous Bugsink, Healthchecks, and `maintenance` containers. Keep
the old databases during the cutover.

### Django performance tracing

Performance shows timings for sampled Django HTTP requests. To collect a 1%
sample, set `SENTRY_TRACES_SAMPLE_RATE=0.01` in `.env.monitoring` and
[apply the production settings](#reload-production-settings). The default `0.0`
disables tracing.

### Rustrak updates

The [host updater](../src/scripts/update_rustrak.py) requires Python 3.11+ and
Docker Engine 28+. It backs up PostgreSQL and `/data` online and tests the new
image against the restored backup in an isolated Compose stack before switching
production. Allow extra disk space for the test database.
Schedule the updater twice a week in the host user's crontab, for example on
Tuesday and Friday mornings, and append output to `logs/rustrak-update.log`.
The `update-rustrak` mise task is available for manual runs. Normal updates wait
three days after release; `--dry-run` downloads and validates the latest stable
release without switching production or recording a new managed version.
Override the waiting period with `--release-delay-days` and the two parallel
restore workers with `--jobs`.

Backups and `state.json` live in `backups/rustrak/` (override with
`CLIST_RUSTRAK_BACKUP_DIR`). Successful updates and dry runs retain the last three
completed backups (override with `--keep-backups`). Keep an off-host copy;
`--initialize` restores a lost local image. Avoid concurrent Compose maintenance.
Failed updates require manual
recovery and `./src/scripts/update_rustrak.py --acknowledge`.
Do not downgrade after migrations without restoring the matching backup; the
online dump is a recovery point from before the cutover.

## Scheduled jobs and integrations

The Django cron runs `ensure_telegram_webhook` from [`config/cron`](../config/cron).
It restores a missing or mismatched registration for `/telegram/incoming/`.

Apply pending `tg` migrations from the new build (`./manage.py migrate tg`)
before starting the new web workers. Set `TELEGRAM_WEBHOOK_SECRET` to an
independent random URL-safe value. Once the workers have loaded it, run
`docker compose exec prod ./manage.py ensure_telegram_webhook --force` and verify
a bot command. Registration keeps pending updates. Old pairing links expire on
upgrade and users can get a new link in settings.

Telegram sign-in uses the [Login Widget credentials from BotFather](https://core.telegram.org/bots/telegram-login#registering-your-allowed-urls).
In dev, set `TELEGRAM_OIDC_CLIENT_SECRET` to the dev bot's Login Widget secret.
The client ID comes from `TELEGRAM_TOKEN`. Production uses the credentials in `Service`.

API clients should use `Authorization: Bearer <token>` or
`Authorization: ApiKey <username>:<key>`. Requests that supply credentials only
in the URL receive HTTP 401 on authenticated routes. Review the retention of
previously collected logs and backups, and coordinate rotation for credentials
that may have been recorded.

Nginx access logs keep ordinary `args` and the `Referer` origin, with credential
parameters and sensitive paths redacted. Start Alloy before reloading Nginx so
the **Nginx Overview** dashboard receives error reasons and codes. Use
`connection` to match an error to its access entry in Loki.

Google Calendar event synchronization and the separate
`ensure_google_calendars_public` job are also scheduled in
[`config/cron`](../config/cron). The latter keeps the aggregate `CLIST` calendar and
calendars referenced by `Resource.uid` publicly readable without spending ACL quota
on every synchronization pass. New resource calendars are made public immediately.
Use `--dryrun` to audit access without changing Google ACLs.

To enroll Google Calendar, run `docker compose exec legacy python api/google_calendar/create-token.py`.
Open the consent URL and run the same command again once the callback confirms receipt.
The URL is valid for 15 minutes. Use `--restart` to replace a pending attempt.
The next CLI run replaces an expired attempt and removes abandoned temporary files.

Resource Activity is recalculated daily at 03:30 UTC by
`update_resource_activity` through [`config/cron`](../config/cron) and
`src/run-manage.bash`. It reads recent contests and linked active CLIST coders,
then publishes a 0–100 score for every resource. After deploying the additive
`clist` migration, run a manual refresh in the development container with:

```bash
docker compose exec dev ./manage.py update_resource_activity
```

Until the first successful refresh, `/resources/` shows Activity as unavailable
and orders resources by host. All `Resource.priority_objects` queries order by
Activity descending, with uncalculated scores last and host as the tie-breaker;
the legacy calculated priority is no longer used.

Static network `10.42.0.x`. `dev` mounts `./src/:/usr/src/clist/`.

## Routine Compose update

Validate the rendered configuration, update the production service, then run the basic
application check:

```bash
docker compose config --quiet
mise run build-prod
docker compose up --detach prod
docker compose ps
docker compose exec -T prod python manage.py check
```

The `backup` service is not started by this command because it belongs to the `tools`
profile. Check active RQ jobs before intentionally recreating `prod`; interrupted jobs
can be restored from Redis but may need to be requeued if RQ marks them abandoned.

The production build records `SENTRY_RELEASE=clist@<git-sha>` for Django, including
RQ workers and cron commands, and appends `-dirty` for a dirty checkout. A direct
Compose build without `CLIST_REVISION` leaves `SENTRY_RELEASE` unset.

### Reload production settings

For the first deployment with Rustrak or Performance support, build the updated
image using the [routine Compose update](#routine-compose-update).

After changing only a mounted settings file such as `.env.monitoring` or
`src/.env.prod`, force Compose to recreate `prod` so Django reads the new
settings.

```bash
docker compose up --detach --no-deps --force-recreate prod
```

### Runtime image updates

Runtime services use a mix of version channels and pinned releases in
[`docker-compose.yml`](../docker-compose.yml): Redis, Netdata and pgAdmin follow a
major release; Grafana and Loki follow a minor release; Certbot is pinned to a
version and digest, Alloy to an exact version tag, and Rustrak uses a managed local tag.
A routine `up` reuses locally available images and the build cache.
Refresh runtime and base images explicitly, then recreate affected containers:

```bash
docker compose pull --ignore-buildable
docker compose build --pull
docker compose up --detach
```

Do not use `--policy always` for a global pull; it overrides Rustrak's local-only
policy. Tags can be republished, so a pull may fetch different content without a
Compose change. Certbot's digest fixes its image content until updated in Compose.
The Python application base remains pinned to its tested patch and digest.

Grafana stores its SQLite database, users, plugins, and unified-storage data in
`grafana_data`. Before a Grafana major upgrade, stop only Grafana and make a cold
copy of that volume. After the Grafana 13 unified-storage migration, rollback also
requires restoring the pre-upgrade volume copy; switching only the image back is
not sufficient.

Alloy reads the nginx access and error logs, preserves the existing Loki labels and
structured metadata, and stores file offsets in `volumes/alloy_data`. On its first
start it imports the legacy Promtail `positions.yaml` from that directory, avoiding
a full replay of existing logs. Its configuration can be validated with the Alloy
service defined in Compose before restarting the monitoring stack.

## Dockerfile ([`Dockerfile`](../Dockerfile))

Multi-stage: `base` (Python 3.15.2, installs locked deps via `uv`) → `dev` / `prod` /
`nginx` / `postgres` / backup tools. The `dev` stage runs `redis-server`,
`watchdog.bash rqworker`, then `manage.py runserver 0.0.0.0:10042`.
The production image precompiles the legacy rating forecast for integer and
fractional ratings and its experience weight. RQ and cron use the image's
`NUMBA_CACHE_DIR=/var/cache/clist/numba`. Keep the cron setting in sync with
the Dockerfile. A different CPU target can cause Numba to compile again on
first use. To warm the cache on the target host or in the bind-mounted dev
container, run `python -c "from ranking.legacy_rating import warmup; warmup()"`
from the application directory. This needs neither Django nor a database.

Before starting supervisord, the production stage builds static files in an isolated
temporary directory, then publishes them to the shared volume with delayed updates
and deletions. Nginx therefore keeps serving the previous complete set while
`collectstatic` runs and never observes a cleared volume. Static collection is not
performed by individual WSGI or ASGI processes.
Only Font Awesome CSS/webfonts and the runtime Bootswatch/FullCalendar bundles are
included; package metadata, source files, and alternative builds are excluded.
The PostgreSQL stage runs the database and its weekly `pg_repack` cron through
supervisord. Development Redis has snapshots disabled and uses `/tmp` as its working
directory; production Redis persists RQ state in `./volumes/redis_data`.

The `db` service sets the `nofile` soft limit to 8192 in Compose, and its supervisor
also sets `minfds=8192`, inherited by the database processes. This applies on
container recreation even before rebuilding the image. It leaves room above
PostgreSQL's default `max_files_per_process=1000` cache; the default OS soft limit
of 1024 otherwise reaches about 97% under normal I/O.

## Supervisord & RQ queues ([`config/supervisord.conf`](../config/supervisord.conf))

Production runs ASGI (Daphne), uWSGI, cron, redis, logrotate, and **four RQ queues**:
`system`, `default`, `parse_statistics`, `parse_accounts`
(see the `rqworker-*` programs in
[`config/supervisord.conf`](../config/supervisord.conf)).

## `config/` tree

| Path | Purpose |
|------|---------|
| [`config/supervisord.conf`](../config/supervisord.conf) | Prod process supervisor |
| [`config/uwsgi.ini`](../config/uwsgi.ini) | uWSGI config |
| [`config/redis.conf`](../config/redis.conf) | Internal production Redis and RDB config |
| [`config/ipython_config.py`](../config/ipython_config.py) | Enhanced Django shell |
| [`config/logrotate.conf`](../config/logrotate.conf) | Log rotation |
| [`config/cron`](../config/cron) | crontab triggers for management commands |
| `config/nginx/` | nginx `conf.d/`, `logrotate.d/`, cron |
| `config/postgres/` | `postgresql.conf`, supervisord, cron |
| `config/grafana/` | Grafana provisioning |
| `config/alloy/` | nginx-to-Loki log pipeline |
| `config/loki/` | Loki `local-config.yaml` |

## Legacy image ([`legacy/Dockerfile`](../legacy/Dockerfile))

`php:8.6.0-fpm-trixie` running `cron && php-fpm` — serves the legacy PHP app alongside
the Django app. The base image is pinned by digest; PHP updates must change both the
version tag and its digest, then rebuild the image and recreate the container.
