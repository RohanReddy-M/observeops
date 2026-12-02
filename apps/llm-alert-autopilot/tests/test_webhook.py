"""
Tests for the webhook path: what happens between AlertManager and Slack.

The other tests in this folder cover timestamp parsing only. These cover two
defects from the December 2026 audit:

- F12: the webhook was `async` but called Loki, the model and Slack with blocking
  clients on the service's only event loop, so /health and /metrics froze for as
  long as a diagnosis took, which is exactly during an incident.
- F34: the model was asked for a shell "FIX" that went to Slack as an answer. A
  hypothesis written from zero log lines read like a verified root cause.
"""
import asyncio
import json
import os
import sys
import time

import pytest

pytest.importorskip("groq")
pytest.importorskip("fastapi")
import httpx  # noqa: E402

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["GROQ_API_KEY"] = ""          # never call a real model from a test
os.environ["SLACK_WEBHOOK_URL"] = ""
import main  # noqa: E402

FIRING = {"alerts": [{
    "status": "firing",
    "labels": {"alertname": "HighErrorRate", "job": "secureship", "severity": "critical"},
    "annotations": {"summary": "error rate above 5%"},
}]}


def test_a_slow_diagnosis_does_not_freeze_the_service(monkeypatch):
    monkeypatch.setattr(main, "_fetch_loki_logs", lambda service: [])
    monkeypatch.setattr(main, "_send_slack", lambda *args, **kwargs: None)

    def slow_diagnosis(*args, **kwargs):
        time.sleep(1.0)                      # a model call that takes a second
        return "HYPOTHESIS: x\nNEXT CHECK: docker compose ps"

    monkeypatch.setattr(main, "_diagnose", slow_diagnosis)

    async def scenario():
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://autopilot") as c:
            # The clock starts before the webhook. A first version of this test
            # started it after a short sleep and passed against the broken code:
            # the loop had already been frozen, and thawed, during that sleep.
            started = time.perf_counter()
            webhook = asyncio.create_task(c.post("/webhook", json=FIRING))
            await asyncio.sleep(0.2)          # the diagnosis is now under way
            health = await c.get("/health")
            elapsed = time.perf_counter() - started
            delivered = await webhook
            return health.status_code, elapsed, delivered.status_code

    health_status, elapsed, webhook_status = asyncio.run(scenario())
    assert webhook_status in (200, 202)
    assert health_status == 200
    # 0.2 s of deliberate waiting plus a fast /health; a frozen loop makes it 1 s+.
    assert elapsed < 0.7, f"/health answered {elapsed:.2f}s after the alert arrived"


def test_slack_message_is_labelled_a_hypothesis():
    payload = main._build_slack_payload(
        "HighErrorRate", "critical",
        "HYPOTHESIS: errors began after the last deploy.\nNEXT CHECK: docker logs secureship --tail 50",
        log_count=12, deploy_context="- commit abc1234 by ci (5m ago, status=success)")
    text = json.dumps(payload)
    assert "unverified" in text.lower()
    assert "docker logs secureship --tail 50" in text


def test_a_destructive_suggestion_is_withheld():
    for command in ("docker compose down", "rm -rf /opt/observeops", "docker rm -f secureship",
                    "kill -9 1", "terraform destroy -auto-approve", "sudo reboot"):
        payload = main._build_slack_payload("ServiceDown", "critical",
                                            f"HYPOTHESIS: x\nNEXT CHECK: {command}",
                                            log_count=5, deploy_context="-")
        assert command not in json.dumps(payload), command


def test_zero_log_lines_are_called_out():
    payload = main._build_slack_payload("ServiceDown", "critical",
                                        "HYPOTHESIS: the container stopped.\nNEXT CHECK: docker ps -a",
                                        log_count=0, deploy_context="-")
    assert "no log lines" in json.dumps(payload).lower()


def test_the_old_answer_format_still_renders():
    """A model that answers in the old DIAGNOSIS/FIX format must not lose its text."""
    payload = main._build_slack_payload("ServiceDown", "warning",
                                        "DIAGNOSIS: disk is full.\nFIX: df -h",
                                        log_count=3, deploy_context="-")
    text = json.dumps(payload)
    assert "disk is full." in text and "df -h" in text
