#!/bin/sh
# Every 5 minutes: is the shop up, are the containers healthy, is there disk space, is the backup recent?
# When something goes wrong (and again every 6 hours while it lasts, and once when it is fixed) staff
# get a text/WhatsApp/email on the order-alert channels (Admin > Shop settings > Order alerts).
# If WATCHDOG_PING_URL is set (healthchecks.io), it is pinged every run, so you are also warned
# when this server is down or cron stopped. For "the whole server is off", also use an outside
# checker such as UptimeRobot on https://YOUR_DOMAIN/healthz - see docs/OPERATIONS.md section 6.
#   */5 * * * * cd /opt/shop && sh deploy/watchdog.sh >> backups/watchdog.log 2>&1
set -u
umask 077
cd "$(dirname "$0")/.."
mkdir -p backups

env_get() {
  [ -f .env ] || return 0
  sed -n "s/^$1=//p" .env | tail -n 1 | sed -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/"
}
DOMAIN=${DOMAIN:-$(env_get DOMAIN)}
PING_URL=${WATCHDOG_PING_URL:-$(env_get WATCHDOG_PING_URL)}
DISK_MIN=${WATCHDOG_DISK_MIN_PERCENT:-$(env_get WATCHDOG_DISK_MIN_PERCENT)}; DISK_MIN=${DISK_MIN:-10}
BACKUP_HOURS=${WATCHDOG_BACKUP_HOURS:-$(env_get WATCHDOG_BACKUP_HOURS)}; BACKUP_HOURS=${BACKUP_HOURS:-36}
COMPOSE=${COMPOSE:-docker compose}
STATE=backups/.watchdog_state
REPEAT_SECONDS=21600   # remind every 6 hours while a problem lasts

problems=""
add() { problems="$problems- $1
"; }

# 1. Containers running and healthy
for svc in db web caddy; do
  st=$($COMPOSE ps --format '{{.State}} {{.Health}}' "$svc" 2>/dev/null | head -n 1)
  case "$st" in
    running*unhealthy*) add "$svc is unhealthy" ;;
    running*) ;;
    "") add "$svc is not running" ;;
    *) add "$svc is $st" ;;
  esac
done

# 2. The shop answers over HTTPS (through Caddy, like a customer)
if [ -n "$DOMAIN" ]; then
  curl -fsS -m 15 -o /dev/null "https://$DOMAIN/healthz" 2>/dev/null || add "the shop does not answer at https://$DOMAIN"
fi

# 3. Disk space (the project folder and Docker's data, where the database lives)
for dir in . /var/lib/docker; do
  [ -d "$dir" ] || continue
  used=$(df -P "$dir" 2>/dev/null | awk 'NR==2 {sub("%", "", $5); print $5}')
  [ -n "$used" ] || continue
  if [ $((100 - used)) -lt "$DISK_MIN" ]; then
    add "disk almost full: only $((100 - used))% free on $(df -P "$dir" | awk 'NR==2 {print $6}')"
  fi
done

# 4. A backup in the last BACKUP_HOURS hours
if [ -z "$(find backups -maxdepth 1 -name 'db_*.dump' -mmin -$((BACKUP_HOURS * 60)) 2>/dev/null | head -n 1)" ]; then
  add "no backup in the last $BACKUP_HOURS hours (see backups/backup.log)"
fi

send() {   # send "subject" "text"
  $COMPOSE exec -T web flask --app app send-alert "$1" "$2" >/dev/null 2>&1 || echo "(could not send the alert through the shop)"
}

now=$(date +%s)
old_key=""; old_time=0
[ -f "$STATE" ] && read -r old_key old_time < "$STATE" 2>/dev/null
case "$old_time" in ''|*[!0-9]*) old_time=0 ;; esac

if [ -n "$problems" ]; then
  key=$(printf '%s' "$problems" | cksum | cut -d' ' -f1)
  if [ "$key" != "$old_key" ] || [ $((now - old_time)) -ge $REPEAT_SECONDS ]; then
    echo "$(date): PROBLEM"; printf '%s' "$problems"
    send "Shop problem" "Shop server check:
$problems"
    echo "$key $now" > "$STATE"
  fi
  [ -n "$PING_URL" ] && curl -fsS -m 10 --retry 2 -o /dev/null --data-raw "$problems" "$PING_URL/fail" 2>/dev/null
else
  if [ -n "$old_key" ] && [ "$old_key" != ok ]; then
    echo "$(date): all clear"
    send "Shop OK again" "Shop server check: everything is working again."
  fi
  [ "$old_key" = ok ] || echo "ok $now" > "$STATE"
  [ -n "$PING_URL" ] && curl -fsS -m 10 --retry 2 -o /dev/null "$PING_URL" 2>/dev/null
fi
exit 0
