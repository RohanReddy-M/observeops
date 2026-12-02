#!/usr/bin/env bash
# Tests for what scripts/deploy.sh does when a deploy fails (audit F07 and F31).
#
# Before December 2026: a failure outside the three hand-written health checks
# (for example `docker compose up` for StatusService) ended the script with no
# rollback; a rollback restored the images but kept the new commit's configuration;
# it checked only SecureShip, so a rollback that left RAGService down said
# "verified"; and a failed deploy was never reported, so the DORA change failure
# rate could not rise above 0%.
#
# The real script runs against stub docker, curl and aws commands, and a real
# temporary git checkout with two commits: the release that is running and the
# new one. Nothing here talks to Docker, AWS or the network.
#
#   bash scripts/tests/test_deploy_rollback.sh       (exit 0 = all passed)
#   DEPLOY_SCRIPT=/path/to/other/deploy.sh bash scripts/tests/test_deploy_rollback.sh
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT="${DEPLOY_SCRIPT:-$HERE/../deploy.sh}"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
STUBS="$WORK/stubs"
mkdir -p "$STUBS"

# docker: records calls; "starting" a service writes the IMAGE_TAG it ran with.
# FAIL_UP=<service>@<tag> makes `compose up` of that service fail for that tag.
cat > "$STUBS/docker" <<'EOF'
#!/usr/bin/env bash
echo "docker $*" >> "$STATE/calls"
case "$1" in
  login) cat > /dev/null ;;    # like the real one, read the password from stdin
                               # (exiting early broke the pipe: random exit 141)
  inspect)
    case "$*" in
      *Config.Image*) echo "registry.example/observeops/secureship:${RUNNING_TAG}" ;;
      *Health*)       echo "healthy" ;;
    esac ;;
  compose)
    shift
    [ "$1" = "-f" ] && shift 2
    sub=$1; shift
    if [ "$sub" = "up" ]; then
      for arg in "$@"; do
        case "$arg" in -*) continue ;; esac
        if [ -n "${FAIL_UP:-}" ] && [ "$arg" = "${FAIL_UP%%@*}" ] && [ "${IMAGE_TAG:-}" = "${FAIL_UP##*@}" ]; then
          echo "Error response from daemon: simulated failure starting $arg" >&2
          exit 1
        fi
        echo "${IMAGE_TAG:-}" > "$STATE/svc_$arg"
      done
    fi ;;
esac
exit 0
EOF

# curl: health checks answer by which tag each service runs. BROKEN=<service>@<tag|any>
# makes that service unhealthy. POSTs to /deploy-event are recorded.
cat > "$STUBS/curl" <<'EOF'
#!/usr/bin/env bash
url="" data=""
while [ $# -gt 0 ]; do
  case "$1" in
    -d|--data) data=$2; shift 2 ;;
    -H|-m|-o|-w|-u|-X) shift 2 ;;
    http*) url=$1; shift ;;
    *) shift ;;
  esac
done
case "$url" in
  */deploy-event) echo "$data" >> "$STATE/events"; exit 0 ;;
  *:8001/*) svc=secureship ;;
  *:8002/*) svc=statusservice ;;
  *:8003/*) svc=ragservice ;;
  *:8080/*) svc=llm-alert-autopilot ;;
  http://localhost/*) svc=nginx ;;
  *) exit 0 ;;
esac
tag=$(cat "$STATE/svc_$svc" 2>/dev/null || echo "$RUNNING_TAG")
if [ -n "${BROKEN:-}" ] && [ "$svc" = "${BROKEN%%@*}" ]; then
  if [ "${BROKEN##*@}" = any ] || [ "${BROKEN##*@}" = "$tag" ]; then exit 22; fi
fi
if [ "$svc" = ragservice ]; then
  echo '{"status":"ok","knowledge_base_source":"runbooks","vector_store_docs":42}'
fi
exit 0
EOF

# aws: an ECR login token, and no SSM parameters.
cat > "$STUBS/aws" <<'EOF'
#!/usr/bin/env bash
case "$*" in
  *"ecr get-login-password"*) echo "token" ;;
  *) exit 1 ;;
esac
EOF
chmod +x "$STUBS/docker" "$STUBS/curl" "$STUBS/aws"

# A checkout with two releases. The configuration differs, so a test can tell
# which commit's files are in place after a rollback.
APP="$WORK/app"
export GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.invalid
export GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.invalid
git init -q "$APP"
echo "# release: old" > "$APP/docker-compose.yml"
git -C "$APP" add docker-compose.yml && git -C "$APP" commit -q -m "running release"
OLD=$(git -C "$APP" rev-parse --short=7 HEAD)
echo "# release: new" > "$APP/docker-compose.yml"
git -C "$APP" commit -q -am "new release"
NEW=$(git -C "$APP" rev-parse --short=7 HEAD)

FAILED=0
# scenario <name> <expected exit> <expected event or ""> <expected config: old|new> <secureship tag: old|new> [VAR=value ...]
scenario() {
    local name=$1 want_exit=$2 want_event=$3 want_config=$4 want_tag=$5
    shift 5
    STATE="$WORK/state"
    rm -rf "$STATE" && mkdir -p "$STATE"
    rm -f "$APP/.env" "$APP/.previous-version" "$APP/.last-registered-deploy"
    git -C "$APP" checkout -q --detach "$NEW"           # what CI checks out before deploying

    local out code problems=""
    out=$(env "$@" STATE="$STATE" RUNNING_TAG="$OLD" IMAGE_TAG="$NEW" \
        ECR_REGISTRY=registry.example/observeops APP_DIR="$APP" DEPLOY_LOG_DIR="$WORK/log" \
        DEPLOY_USER=test POLL_INTERVAL=0.1 SECURESHIP_TIMEOUT=1 RAG_TIMEOUT=1 SMOKE_TIMEOUT=1 \
        PATH="$STUBS:$PATH" bash "$SCRIPT" 2>&1)
    code=$?

    [ "$code" = "$want_exit" ] || problems="$problems exit=$code(want $want_exit)"
    if [ -n "$want_event" ]; then
        grep -qE "\"status\":[[:space:]]*\"$want_event\"" "$STATE/events" 2>/dev/null \
            || problems="$problems no '$want_event' deploy event"
    fi
    grep -q "release: $want_config" "$APP/docker-compose.yml" \
        || problems="$problems config is not the $want_config release"
    local tag_now expected_tag
    tag_now=$(cat "$STATE/svc_secureship" 2>/dev/null || echo "$OLD")
    expected_tag=$([ "$want_tag" = old ] && echo "$OLD" || echo "$NEW")
    [ "$tag_now" = "$expected_tag" ] || problems="$problems secureship runs $tag_now (want $want_tag)"

    if [ -z "$problems" ]; then
        echo "PASS  $name"
    else
        echo "FAIL  $name:$problems"
        sed 's/^/      /' <<<"$out" | tail -n 12
        FAILED=1
    fi
}

scenario "a service that will not start rolls the whole release back" \
    1 rolled_back old old  FAIL_UP="statusservice@$NEW"
scenario "a failed smoke test rolls back images AND configuration" \
    1 rolled_back old old  BROKEN="statusservice@$NEW"
scenario "a rollback that cannot restore RAGService says so (exit 2)" \
    2 failed      old old  BROKEN="ragservice@any"
scenario "a good release stays, and is reported as a success" \
    0 success     new new

exit "$FAILED"
