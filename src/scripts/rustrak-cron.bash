#!/usr/bin/env bash
# Shared by run-manage.bash and the legacy update runner.
set +x # Keep the DSN and authentication header out of shell traces.

rustrak_load_monitoring_conf() {
  local conf=${MONITORING_CONF_FILE:-/run/secrets/monitoring_conf}
  if [[ -r $conf ]]; then
    . "$conf"
  fi
}

rustrak_check_in() {
  local url=$1 sentry_key=$2 status=$3 check_in_id=$4
  # Pass the authentication header over stdin to keep the key out of curl's arguments.
  curl -q -fsS -m 10 --retry 3 -o /dev/null --config - >/dev/null 2>&1 <<EOF || true
url = "$url?status=$status&check_in_id=$check_in_id&environment=cron"
header = "X-Sentry-Auth: Sentry sentry_version=7, sentry_key=$sentry_key"
EOF
}

# Usage: rustrak_run <monitor_name> <logfile> <command> [args...]
rustrak_run() {
  local monitor_name=$1 logfile=$2
  shift 2

  local dsn_pattern='^(https?)://([[:alnum:]_-]+)@([[:alnum:].-]+|\[[[:xdigit:]:.]+\])(:[0-9]+)?/([0-9]+)/?$'
  local checkin_url= sentry_key check_in_id status=ok
  if [[ $monitor_name =~ ^[[:alnum:]_-]+$ && ${SENTRY_DSN:-} =~ $dsn_pattern ]] &&
      read -r check_in_id < /proc/sys/kernel/random/uuid; then
    checkin_url="${BASH_REMATCH[1]}://${BASH_REMATCH[3]}${BASH_REMATCH[4]}/api/${BASH_REMATCH[5]}/cron/$monitor_name/"
    sentry_key=${BASH_REMATCH[2]}
    rustrak_check_in "$checkin_url" "$sentry_key" in_progress "$check_in_id"
  fi

  "$@" 2>&1 | tee -a "$logfile"
  local rc=${PIPESTATUS[0]}
  if (( rc != 0 )); then
    printf 'FAILED rc=%d: %s\n' "$rc" "$*" | tee -a "$logfile"
    status=error
  fi
  if [[ -n $checkin_url ]]; then
    rustrak_check_in "$checkin_url" "$sentry_key" "$status" "$check_in_id"
  fi
  return "$rc"
}
