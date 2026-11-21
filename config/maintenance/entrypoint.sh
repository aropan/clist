#!/bin/sh
set -eu

export TZ=UTC
export PYTHONDONTWRITEBYTECODE=1

crontab /opt/maintenance/cron
exec crond -f -l 8 -L /dev/stdout
