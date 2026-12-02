#!/bin/bash
# Bring the observability server's containers up to the configuration in this
# checkout. CI runs it on that server right after checking out the deployed commit
# (.github/workflows/deploy.yml, "Roll the same commit out to the monitoring server").
#
# Why it exists (audit F08, 2 Dec 2026): the monitoring server was configured once,
# at first boot, from whatever main was then. Alert rules, AlertManager routing and
# dashboards were tested in CI and then never reached it: a fixed alert rule could
# pass every test and still not be the rule that was running.
#
#   bash scripts/deploy-monitoring.sh          (on the observability server)
set -eo pipefail

APP_DIR="${APP_DIR:-/opt/observeops}"
# The same services the boot script and the systemd unit start on this host.
SERVICES=(prometheus grafana loki alloy alertmanager node-exporter tempo)

log() { echo "[monitoring] $*"; }

cd "$APP_DIR"

# --force-recreate, not a reload. These containers bind-mount single config files,
# and a checkout replaces each changed file with a new inode that a running
# container never sees: POST /-/reload would re-read the OLD rules. Recreating
# costs a short gap in scraping and log ingestion; the data stays in the named
# volumes.
log "recreating: ${SERVICES[*]}"
docker compose up -d --force-recreate "${SERVICES[@]}"

wait_ready() {   # wait_ready <name> <url> [seconds, default 60]
    local limit="${3:-60}" waited=0
    while [ "$waited" -lt "$limit" ]; do
        if curl -sf -m 5 "$2" > /dev/null 2>&1; then
            log "$1 ready after ${waited}s"
            return 0
        fi
        sleep 2
        waited=$((waited + 2))
    done
    log "$1 not ready after ${limit}s: $2"
    return 1
}

wait_ready prometheus   http://localhost:9090/prometheus/-/ready
wait_ready alertmanager http://localhost:9093/-/ready
# Grafana 13 at half a CPU took 128 s to answer after a recreate (measured on the
# local stack, 2 Dec 2026). The first version of this script allowed 60 s and
# failed on its first real run. 240 s is about twice the measured time.
wait_ready grafana      http://localhost:3000/api/health "${GRAFANA_READY_SECONDS:-240}"

# Prove what is loaded, not only that the process started: a rule file Prometheus
# rejected leaves it running with no rules at all.
RULES=$(curl -sf -m 10 http://localhost:9090/prometheus/api/v1/rules | python3 -c '
import json, sys
groups = json.load(sys.stdin)["data"]["groups"]
print(sum(len(g["rules"]) for g in groups))
')
log "Prometheus has ${RULES} rules loaded"
if [ "${RULES:-0}" -le 0 ]; then
    log "no rules loaded: check docker logs prometheus"
    exit 1
fi

log "monitoring server now on commit $(git rev-parse --short HEAD)"
