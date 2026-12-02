"""
LLM Alert Autopilot
===================
Receives AlertManager webhooks. For each firing alert:
  1. Fetches recent deploy history (so LLM knows if this correlates with a deploy)
  2. Queries Loki for recent error logs from the affected service
  3. Sends (alert + deploy context + logs) to a hosted model for a hypothesis
  4. Posts the hypothesis, labelled unverified, and one read-only next check to Slack

Also tracks DORA metrics:
  - deployments_total: incremented by deploy.sh via POST /deploy-event
  - alert_mttr_seconds: calculated from AlertManager resolved-alert timestamps

Why deploy context matters:
  The most common root cause of incidents is "someone deployed something recently."
  A raw alert without deploy context forces the on-call to manually check git log.
  With deploy context in the LLM prompt, the diagnosis includes: "This error rate spike
  started 8 minutes after commit abc1234 by Rohan — likely a regression."

Endpoints:
  POST /webhook       — AlertManager firing/resolved webhook receiver
  POST /deploy-event  — Called by deploy.sh to register a deployment
  GET  /health        — Liveness probe
  GET  /metrics       — Prometheus metrics (autopilot + DORA)
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime, timezone
from typing import Any

from fastapi import BackgroundTasks, FastAPI, Request, HTTPException, Response
from fastapi.responses import JSONResponse
from groq import Groq
from timeutil import parse_rfc3339
from prometheus_client import Counter, Histogram, Gauge, generate_latest, CONTENT_TYPE_LATEST
from pydantic import BaseModel

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)

app = FastAPI(title="LLM Alert Autopilot", version="2.0.0")

# ─── Config ──────────────────────────────────────────────────────────────────
GROQ_API_KEY  = os.getenv("GROQ_API_KEY", "")
SLACK_WEBHOOK = os.getenv("SLACK_WEBHOOK_URL", "")
LOKI_URL      = os.getenv("LOKI_URL", "http://loki:3100")
# The model id is configuration, not code. It was hardcoded to
# "llama-3.1-8b-instant" until the provider retired that model: every diagnosis
# then failed with a 404, nothing alerted on it, and the fix needed a code change
# and an image rebuild. A hosted model name is a dependency with a deprecation
# schedule you do not control, so it belongs in the environment.
LLM_MODEL     = os.getenv("GROQ_MODEL") or "openai/gpt-oss-20b"
# Reasoning models spend completion tokens thinking before they answer. At the
# default effort gpt-oss-20b used the entire token budget on reasoning and
# returned a truncated 7-character "answer". "low" is plenty for a short triage
# summary and is accepted by the non-reasoning models too. Empty = do not send it.
LLM_REASONING = os.getenv("GROQ_REASONING_EFFORT", "low")
LLM_MAX_TOKENS = 800
LOG_LINES     = 30
LOKI_LOOKBACK_SECONDS = 300
LLM_TIMEOUT   = 15

# Graceful degradation: container starts even without GROQ key.
# Without a key, diagnosis returns a clear "not configured" message instead of crashing.
# Set GROQ_API_KEY in .env (free at console.groq.com) to enable LLM diagnosis.
if GROQ_API_KEY:
    groq_client = Groq(api_key=GROQ_API_KEY)
else:
    groq_client = None
    logger.warning("GROQ_API_KEY not set — LLM diagnosis disabled. Add it to .env to enable.")

# ─── In-memory deploy history (max 10, survives until container restart) ────
# Populated by POST /deploy-event from deploy.sh.
# Used to give the LLM context about recent changes.
_recent_deploys: list[dict] = []

# ─── Prometheus Metrics ───────────────────────────────────────────────────────

# Autopilot operational metrics
alerts_received   = Counter("autopilot_alerts_received_total",   "AlertManager webhooks received",        ["alertname", "status"])
alerts_diagnosed  = Counter("autopilot_alerts_diagnosed_total",  "Alerts successfully diagnosed by LLM",  ["alertname"])
diagnosis_errors  = Counter("autopilot_diagnosis_errors_total",  "Errors during diagnosis",               ["stage"])
diagnosis_latency = Histogram("autopilot_diagnosis_latency_seconds", "End-to-end diagnosis latency",
                              buckets=[0.5, 1, 2, 5, 10, 20, 30])

# DORA metrics
# These give you the language to talk about engineering performance, not just system health.
# `commit` must NOT be a label here. A counter labelled with the commit SHA creates
# one time series per deployment, permanently — unbounded cardinality that grows
# with every deploy and is never reclaimed. It also broke the DORA panel: with a
# commit label, increase(deployments_total[7d]) returns N series of 1 each instead
# of a deployment count. High-cardinality identifiers belong in logs and in the
# /deploy-history response, not in label values.
deployments_total           = Counter("deployments_total", "Total production deployments", ["status"])
# The current commit is still exposed, but as a single series: clear() drops the
# previous child before the new one is set, so this stays at exactly one series.
deployment_info             = Gauge("deployment_info", "Most recent deployment", ["commit", "deployer", "status"])
last_deployment_timestamp   = Gauge("last_deployment_timestamp_seconds", "Unix timestamp of the most recent deployment")
alert_mttr_seconds          = Histogram(
    "alert_mttr_seconds",
    "Alert mean time to recovery — time from alert firing to alert resolving",
    ["alertname"],
    buckets=[30, 60, 120, 300, 600, 1800, 3600, 7200],
)


# ─── Deploy event model ───────────────────────────────────────────────────────

class DeployEvent(BaseModel):
    commit: str
    deployer: str = "ci"
    status: str = "success"   # success | rollback | failed
    services: list[str] = []


# ─── Loki log fetching ────────────────────────────────────────────────────────

def _fetch_loki_logs(service: str) -> list[str]:
    """Fetch recent error-level logs from Loki for a service.

    Two things here were wrong before, and together they meant this function had
    never returned a log line:

    - The selector was {job="<service>"}. the log shipper labels every container's logs
      with job="docker" and puts the container name in `container`, so that
      selector matched no stream at all.
    - `start` was the string "now-5m". Loki's HTTP API takes a Unix timestamp (or
      RFC 3339) there and answered 400 Bad Request, which was logged as a warning
      and treated as "no logs".
    """
    query = f'{{container="{service}"}} |~ "(?i)(error|exception|traceback|critical|oom|killed)"'
    now_ns = time.time_ns()
    params = urllib.parse.urlencode({
        "query": query,
        "limit": LOG_LINES,
        "start": now_ns - LOKI_LOOKBACK_SECONDS * 1_000_000_000,
        "end": now_ns,
        "direction": "backward",
    })
    url = f"{LOKI_URL}/loki/api/v1/query_range?{params}"
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read())
        entries = []
        for stream in data.get("data", {}).get("result", []):
            entries.extend(stream.get("values", []))
        entries.sort(key=lambda e: int(e[0]))          # oldest first, across streams
        return [line for _, line in entries][-LOG_LINES:]
    except Exception as exc:
        logger.warning("Loki query failed for service=%s: %s", service, exc)
        return []


# ─── Deploy context ───────────────────────────────────────────────────────────

def _build_deploy_context() -> str:
    """
    Return a plain-text summary of recent deployments for the LLM prompt.
    Includes: commit SHA, deployer, time elapsed, and deploy status.
    This is the key insight that lets the LLM say "this alert started 8 minutes
    after commit abc1234 was deployed by Rohan."
    """
    if not _recent_deploys:
        return "(no deployments recorded since autopilot started)"

    now = time.time()
    lines = []
    for d in _recent_deploys[:5]:
        elapsed = int(now - d.get("timestamp_unix", now))
        if elapsed < 60:
            when = f"{elapsed}s ago"
        elif elapsed < 3600:
            when = f"{elapsed // 60}m ago"
        else:
            when = f"{elapsed // 3600}h ago"

        line = (
            f"- commit {d['commit'][:12]} by {d['deployer']} "
            f"({when}, status={d['status']})"
        )
        if d.get("services"):
            line += f" services={','.join(d['services'])}"
        lines.append(line)

    return "\n".join(lines)


def _service_from_alert(labels: dict) -> str:
    return labels.get("job") or labels.get("service") or labels.get("alertname", "unknown")


# ─── LLM Diagnosis ────────────────────────────────────────────────────────────

# What the model is asked for. It used to be asked for the ROOT CAUSE and a shell
# FIX, which went to Slack as an answer, even when it had seen no log line at all
# (audit F34). A model that cannot run commands can only offer a hypothesis, and a
# responder under pressure should get one safe way to test it, not a command that
# changes the system.
SYSTEM_PROMPT = """You are an SRE on-call assistant for ObserveOps.
You receive an alert, recent deployment history and recent error logs. You cannot
run commands or see anything else, so what you write is a hypothesis for a human
to check.

Write exactly:
HYPOTHESIS: <the most likely cause in 2-3 sentences. Say what it rests on: a quoted
log line, the time of a deploy, or only the alert text.>
NEXT CHECK: <one read-only command that would confirm or rule out the hypothesis on
the Docker Compose app server, such as docker ps, docker logs, docker inspect, curl,
df or free. Never a command that restarts, stops, removes or changes anything.>

Rules:
- If the alert started soon after a deploy, say so and name the commit.
- If there are no log lines, say that the hypothesis rests on the alert text alone.
"""

# Commands that change the system. The prompt forbids them; this makes sure one
# that slips through never reaches the on-call channel looking like advice.
_UNSAFE_COMMAND = re.compile(
    r"\b(rm|rmdir|kill|pkill|killall|reboot|shutdown|halt|poweroff|mkfs|dd|truncate|chmod|chown)\b"
    r"|\bdocker\s+(rm|rmi|kill|stop|restart|prune|system\s+prune|volume\s+rm|network\s+rm)\b"
    r"|\bdocker[\s-]compose\s+(down|rm|stop|restart|kill|up|pull)\b"
    r"|\bterraform\s+(apply|destroy|import|taint)\b"
    r"|\bsystemctl\s+(stop|restart|disable|kill)\b"
    r"|\b(drop|delete|truncate)\s+(table|from)\b"
    r"|>\s*/",
    re.IGNORECASE,
)


def _diagnose(alertname: str, labels: dict, annotations: dict,
              log_lines: list[str], deploy_context: str) -> str:
    if groq_client is None:
        return (
            "HYPOTHESIS: No model was asked: GROQ_API_KEY is not set for the autopilot, "
            "so there is no hypothesis for this alert.\n"
            "NEXT CHECK: grep -c '^GROQ_API_KEY=.' /opt/observeops/.env"
        )

    log_block = "\n".join(log_lines) if log_lines else "(no recent error logs found in Loki)"

    user_content = f"""ALERT: {alertname}
Severity: {labels.get('severity', 'unknown')}
Summary: {annotations.get('summary', 'N/A')}
Description: {annotations.get('description', 'N/A')}

RECENT DEPLOYMENTS (check if alert correlates with a deploy):
{deploy_context}

RECENT ERROR LOGS from Loki ({len(log_lines)} lines):
{log_block}
"""
    extra = {"reasoning_effort": LLM_REASONING} if LLM_REASONING else {}
    response = groq_client.chat.completions.create(
        model=LLM_MODEL,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user",   "content": user_content},
        ],
        temperature=0,
        max_tokens=LLM_MAX_TOKENS,
        timeout=LLM_TIMEOUT,
        extra_body=extra,
    )
    choice = response.choices[0]
    content = (choice.message.content or "").strip()
    # A response cut off by the token limit, or with no content at all, is a failed
    # diagnosis. Raising makes it count in autopilot_diagnosis_errors_total (and so
    # reach the AutopilotDiagnosisFailing alert) instead of posting half a sentence
    # to the on-call channel as though it were an answer.
    if not content or choice.finish_reason == "length":
        raise RuntimeError(
            f"LLM returned an unusable answer (finish_reason={choice.finish_reason}, "
            f"{len(content)} chars) from model {LLM_MODEL}"
        )
    return content


# ─── Slack notification ───────────────────────────────────────────────────────

_SEVERITY_COLOR = {"critical": "danger", "warning": "warning"}


def _parse_answer(text: str) -> tuple[str, str]:
    """Split a model answer into (hypothesis, next check).

    Accepts the current HYPOTHESIS / NEXT CHECK format and the older
    DIAGNOSIS / FIX one, and text that runs over several lines.
    """
    hypothesis: list[str] = []
    check: list[str] = []
    current = None
    for raw in text.splitlines():
        line = raw.strip()
        upper = line.upper()
        if upper.startswith(("HYPOTHESIS:", "DIAGNOSIS:")):
            current, line = hypothesis, line.split(":", 1)[1].strip()
        elif upper.startswith(("NEXT CHECK:", "FIX:")):
            current, line = check, line.split(":", 1)[1].strip()
        if current is not None and line:
            current.append(line)
    return " ".join(hypothesis), " ".join(check).strip().strip("`").strip()


def _build_slack_payload(alertname: str, severity: str, answer: str,
                         log_count: int, deploy_context: str) -> dict:
    """The Slack message for one alert.

    It used to be titled "AI Diagnosis" with a "Root Cause" and a "Suggested Fix"
    command, even when the model had seen zero log lines (audit F34). It now says
    what it is, what it rests on, and never passes on a command that changes the
    system.
    """
    hypothesis, next_check = _parse_answer(answer)
    if not hypothesis:
        hypothesis = answer.strip()
    if _UNSAFE_COMMAND.search(hypothesis):
        hypothesis = "(withheld: the model's answer contained a command that changes the system)"
    if next_check and _UNSAFE_COMMAND.search(next_check):
        logger.warning("Withheld a suggestion that is not read-only for %s: %r", alertname, next_check)
        check_value = "(withheld: the model suggested a command that changes the system)"
    else:
        check_value = f"`{next_check}`" if next_check else "—"
    evidence = (f"{log_count} recent error log lines from Loki" if log_count
                else "no log lines found in Loki: this rests on the alert text alone")

    color = _SEVERITY_COLOR.get(severity, "#439FE0")
    emoji = "🚨" if severity == "critical" else "⚠️"
    return {
        "attachments": [{
            "color": color,
            "title": f"{emoji} {alertname}: AI hypothesis (unverified)",
            "fields": [
                {"title": "Hypothesis (unverified)", "value": hypothesis, "short": False},
                {"title": "Suggested next check (read-only)", "value": check_value, "short": False},
                {"title": "Evidence used", "value": evidence, "short": False},
                {"title": "Recent deploys", "value": deploy_context or "—", "short": False},
                {"title": "Severity", "value": severity, "short": True},
            ],
            "footer": f"ObserveOps alert autopilot | model {LLM_MODEL} | a model's guess, not a diagnosis",
        }]
    }


def _send_slack(alertname: str, severity: str, diagnosis: str,
                log_count: int, deploy_context: str):
    if not SLACK_WEBHOOK:
        return
    payload = _build_slack_payload(alertname, severity, diagnosis, log_count, deploy_context)
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        SLACK_WEBHOOK,
        data=data,
        headers={"Content-Type": "application/json"},
    )
    urllib.request.urlopen(req, timeout=10)


# ─── MTTR calculation ─────────────────────────────────────────────────────────

def _record_mttr(alert: dict):
    """
    When AlertManager sends a resolved alert, calculate MTTR from the payload
    timestamps and record it as a Prometheus histogram observation.
    MTTR = endsAt - startsAt in seconds.
    """
    starts_at = alert.get("startsAt", "")
    ends_at   = alert.get("endsAt", "")
    alertname = alert.get("labels", {}).get("alertname", "unknown")

    if not starts_at or not ends_at:
        return
    try:
        start_dt = parse_rfc3339(starts_at)
        end_dt   = parse_rfc3339(ends_at)
        mttr = (end_dt - start_dt).total_seconds()
        if 0 < mttr < 86400:  # sanity check: between 0 and 24 hours
            alert_mttr_seconds.labels(alertname=alertname).observe(mttr)
            logger.info("MTTR for %s: %.0fs (%.1f minutes)", alertname, mttr, mttr / 60)
    except Exception as exc:
        logger.warning("Could not parse MTTR timestamps: %s", exc)


# ─── Endpoints ────────────────────────────────────────────────────────────────

@app.post("/webhook")
async def webhook(request: Request, background_tasks: BackgroundTasks):
    """
    AlertManager webhook receiver.
    Resolved alerts are recorded here (cheap). Firing alerts are acknowledged at
    once and diagnosed on a worker thread.
    """
    try:
        body: dict[str, Any] = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON")

    # Track MTTR for resolved alerts
    for alert in body.get("alerts", []):
        if alert.get("status") == "resolved":
            _record_mttr(alert)
            alerts_received.labels(
                alertname=alert.get("labels", {}).get("alertname", "unknown"),
                status="resolved"
            ).inc()

    firing_alerts = [a for a in body.get("alerts", []) if a.get("status") == "firing"]
    if not firing_alerts:
        return JSONResponse({"status": "ok", "queued": 0})
    for alert in firing_alerts:
        alerts_received.labels(
            alertname=alert.get("labels", {}).get("alertname", "UnknownAlert"), status="firing"
        ).inc()

    # The diagnosis calls Loki, the model and Slack with blocking clients and can
    # take many seconds. Done here, on this single worker's event loop, it froze
    # /health and /metrics for that long, during an incident of all times, and
    # AlertManager, kept waiting, could time out and send the same alert again
    # (audit F12). Starlette runs a plain-function background task on a worker
    # thread after the response is sent. The trade-off: the work is held only in
    # memory, so a restart in the next few seconds loses it, and AlertManager will
    # not resend an alert it saw accepted.
    background_tasks.add_task(_diagnose_and_notify, firing_alerts)
    return JSONResponse({"status": "accepted", "queued": len(firing_alerts)}, status_code=202)


def _diagnose_and_notify(firing_alerts: list[dict]) -> None:
    """Diagnose each firing alert and post it to Slack. Runs on a worker thread."""
    deploy_context = _build_deploy_context()

    for alert in firing_alerts:
        labels      = alert.get("labels", {})
        annotations = alert.get("annotations", {})
        alertname   = labels.get("alertname", "UnknownAlert")

        logger.info("Processing firing alert: %s", alertname)

        start = time.time()
        try:
            service   = _service_from_alert(labels)
            log_lines = _fetch_loki_logs(service)
            diagnosis = _diagnose(alertname, labels, annotations, log_lines, deploy_context)

            logger.info("Diagnosis for %s: %s", alertname, diagnosis[:150])
            _send_slack(alertname, labels.get("severity", "warning"),
                        diagnosis, len(log_lines), deploy_context)

            alerts_diagnosed.labels(alertname=alertname).inc()

        except Exception as exc:
            diagnosis_errors.labels(stage=type(exc).__name__).inc()
            logger.error("Diagnosis failed for %s: %s", alertname, exc, exc_info=True)
        finally:
            diagnosis_latency.observe(time.time() - start)


@app.post("/deploy-event")
async def deploy_event(event: DeployEvent):
    """
    Called by deploy.sh after every production deployment.
    Stores the deploy for LLM context and increments the DORA deployment counter.

    Why this endpoint exists:
    When an alert fires 10 minutes after a deploy, the LLM should automatically
    say "this started after commit X was deployed." Without this, the on-call
    has to manually correlate alert time with git log — wasting minutes during an incident.
    """
    record = {
        "commit":         event.commit,
        "deployer":       event.deployer,
        "status":         event.status,
        "services":       event.services,
        "timestamp_unix": time.time(),
        "timestamp_iso":  datetime.now(timezone.utc).isoformat(),
    }
    _recent_deploys.insert(0, record)
    del _recent_deploys[10:]  # keep last 10

    deployments_total.labels(status=event.status).inc()
    deployment_info.clear()  # drop the previous commit's series before setting this one
    deployment_info.labels(
        commit=event.commit[:12], deployer=event.deployer, status=event.status
    ).set(1)
    last_deployment_timestamp.set(time.time())

    logger.info("Deploy recorded: commit=%s deployer=%s status=%s",
                event.commit[:12], event.deployer, event.status)

    return {
        "status":    "recorded",
        "commit":    event.commit[:12],
        "deployer":  event.deployer,
        "timestamp": record["timestamp_iso"],
    }


@app.get("/deploy-history")
def deploy_history():
    """Returns recent deployment history (used by LLM context + debugging)."""
    return {"deploys": _recent_deploys, "count": len(_recent_deploys)}


@app.get("/health")
def health():
    return {
        "status":            "ok",
        "service":           "llm-alert-autopilot",
        "recent_deploys":    len(_recent_deploys),
        "groq_model":        LLM_MODEL,
    }


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
