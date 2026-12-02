# Runbook: LLMHighErrorRate / LLMHighLatency

**Alert:** `LLMHighErrorRate` (>10% LLM failures) / `LLMHighLatency` (p95 > 15s)
**Severity:** Warning
**Environment:** RAGService + Groq API

---

## Step 0 — Understand the blast radius

This alert means the LLM is failing, NOT that the application is down. SecureShip, StatusService, and the core APIs still work. Only the AI assistant (`/ai/query`) is degraded.

Before acting — is this affecting users or just the AI feature?

```bash
# Is secureship still healthy?
curl -s http://localhost:8001/health

# Is the AI endpoint specifically failing?
curl -s -X POST http://localhost:8003/query \
  -H "Content-Type: application/json" \
  -d '{"question": "test"}' | python3 -m json.tool
```

---

## Step 1 — Is this Groq or our code?

```bash
# Check ragservice logs for the actual error
sudo docker logs ragservice --tail=50 2>&1 | grep -i "groq\|error\|exception\|llm"

# Test the key and the configured model from inside the service. The key never
# appears on screen or in shell history. (This used to print the key, and to test
# a hardcoded model the provider had already retired.)
sudo docker exec ragservice python -c "
import json, os, urllib.error, urllib.request
model = os.environ.get('GROQ_MODEL') or 'openai/gpt-oss-20b'   # empty = the default in rag_pipeline.py
req = urllib.request.Request('https://api.groq.com/openai/v1/models',
                             headers={'Authorization': 'Bearer ' + os.environ.get('GROQ_API_KEY', '')})
try:
    ids = [m['id'] for m in json.load(urllib.request.urlopen(req, timeout=10))['data']]
    print('key OK;', model, 'is offered' if model in ids else 'is NOT offered: set GROQ_MODEL to a listed model')
except urllib.error.HTTPError as e:
    print('HTTP', e.code)
"
```

| Groq response | Meaning |
|---|---------|
| `200 OK` with content | Groq is fine — bug is in our code |
| `401 Unauthorized` | API key expired or invalid |
| `429 Too Many Requests` | Rate limit hit — free tier has limits |
| `Connection refused` / timeout | Groq API is down |
| `500` from Groq | Groq internal error |

---

## Step 2 — Diagnose by root cause

### Root Cause A — API key expired or invalid (401)

```bash
# Generate a new key at console.groq.com → API Keys → Create

# 1. Parameter Store first: it is the source of truth. Every deploy rewrites .env from
#    it, so a key changed only in .env is silently replaced by the old one at the next deploy.
#    `read -rs` keeps the key off the screen and out of shell history.
read -rs NEW_KEY
MSYS_NO_PATHCONV=1 aws ssm put-parameter --overwrite --type SecureString \
  --name /observeops/production/groq_api_key --value "$NEW_KEY"

# 2. Then this server's .env, and recreate both services that use the key.
sudo sed -i "s|^GROQ_API_KEY=.*|GROQ_API_KEY=${NEW_KEY}|" /opt/observeops/.env
unset NEW_KEY
sudo docker compose -f /opt/observeops/docker-compose.yml up -d --no-deps ragservice llm-alert-autopilot
```

### Root Cause B — Rate limit hit (429)

Groq free tier has token-per-minute limits. High query volume hits this.

Evidence: `429` in ragservice logs, errors happen in bursts.

Immediate: wait for rate limit window to reset (usually 1 minute).
Permanent: implement request queuing in RAGService, or upgrade Groq plan.

The system already has a fallback — when LLM fails, it returns raw logs. Users get something, not nothing.

### Root Cause C — Groq API outage

Check status.groq.com. Nothing to do except wait. This is an external dependency.

The LLM Alert Autopilot has a fallback that sends raw logs to Slack when Groq is unavailable. Core alerting still works.

### Root Cause D — Our code is sending malformed requests

Evidence: `400 Bad Request` from Groq in logs.

```bash
sudo docker logs ragservice --tail=20 2>&1 | grep -A5 "400\|BadRequest\|Invalid"
```

This means a recent code change broke the Groq API call format. Roll back the last deploy.

---

## Step 3 — Verify recovery

```bash
curl -s -X POST http://localhost:8003/query \
  -H "Content-Type: application/json" \
  -d '{"question": "what do I do if a service is down?"}'
# Should return {"answer": "...", "is_relevant": true, "sources": [...]}
```

---

## This alert does NOT require waking someone up at 3am

The LLM failing degrades the quality of incident diagnosis but does not break the system. Core alerts still fire, Slack still gets notifications, runbook links still work. LLM diagnosis is an enhancement, not a critical dependency.

Escalate only if LLM errors are causing on-call engineers to miss critical context during a simultaneous infrastructure incident.
