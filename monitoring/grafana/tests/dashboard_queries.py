#!/usr/bin/env python3
"""
Unit tests for the PromQL behind Grafana panels.

The alert rules have had promtool tests since October (monitoring/prometheus/tests).
The dashboards had none, and five of their queries were wrong: ratios divided a
series by itself, so a 10% error rate showed as 100%, and a label mismatch made
one panel show no data at all (audit F10). Two StatusService panels queried a
metric the service never exports.

This script reads each checked panel's query straight from the dashboard JSON, so
the test cannot drift from what Grafana runs. It feeds that query known input
through promtool's unit-test format and states the right answer:

    python monitoring/grafana/tests/dashboard_queries.py --out monitoring/grafana/tests/generated_test.yml
    promtool test rules monitoring/grafana/tests/generated_test.yml

A panel that cannot be found, or that has no such query, is a failure too.
"""
import argparse
import json
import pathlib
import sys

DASHBOARDS = pathlib.Path(__file__).resolve().parents[1] / "dashboards"
EVAL_TIME = "20m"   # every input below rises steadily for 30 minutes

# Each case: which panel query, what goes in, what must come out.
# Counter values use promtool's expanding notation: '0+90x30' is 0, 90, 180, ...
CASES = [
    {
        "name": "LLM error rate: 90 successes and 10 errors a minute is 10%",
        "dashboard": "llm_metrics.json", "panel": "LLM Error Rate", "target": 0,
        "series": {
            'llm_requests_total{job="ragservice",model="m",status="success"}': "0+90x30",
            'llm_requests_total{job="ragservice",model="m",status="error"}': "0+10x30",
        },
        "expect": 10,
    },
    {
        "name": "grounded rate: 80 grounded and 20 ungrounded answers is 80%",
        "dashboard": "llm_metrics.json", "panel": "Grounded Response Rate", "target": 0,
        "series": {
            'rag_queries_total{job="ragservice",grounded="true"}': "0+80x30",
            'rag_queries_total{job="ragservice",grounded="false"}': "0+20x30",
        },
        "expect": 80,
    },
    {
        "name": "SecureShip error rate: 90 OK and 10 failed requests a minute is 10%",
        "dashboard": "services_overview.json", "panel": "Error Rate (%)", "target": 0,
        "series": {
            'http_requests_total{job="secureship",method="GET",endpoint="/api/v1/ships",status_code="200"}': "0+90x30",
            'http_requests_total{job="secureship",method="GET",endpoint="/api/v1/ships",status_code="500"}': "0+10x30",
        },
        "expect": 10,
    },
    {
        "name": "StatusService error rate reads the metric the service exports",
        "dashboard": "services_overview.json", "panel": "Error Rate (%)", "target": 1,
        "series": {
            'status_requests_total{job="statusservice",endpoint="/fail",status="200"}': "0+90x30",
            'status_requests_total{job="statusservice",endpoint="/fail",status="500"}': "0+10x30",
        },
        "expect": 10,
    },
    {
        "name": "StatusService request rate reads the metric the service exports",
        "dashboard": "services_overview.json", "panel": "Request Rate (req/s)", "target": 1,
        "series": {
            'status_requests_total{job="statusservice",endpoint="/status",status="200"}': "0+60x30",
        },
        "expect": 1,
    },
    {
        "name": "AI diagnosis success: 9 diagnosed out of 10 firing alerts is 90%",
        "dashboard": "dora_dashboard.json", "panel": "AI Diagnosis Success Rate", "target": 0,
        "series": {
            'autopilot_alerts_diagnosed_total{job="llm-alert-autopilot",alertname="HighErrorRate"}': "0+9x30",
            'autopilot_alerts_received_total{job="llm-alert-autopilot",alertname="HighErrorRate",status="firing"}': "0+10x30",
            'autopilot_alerts_received_total{job="llm-alert-autopilot",alertname="HighErrorRate",status="resolved"}': "0+10x30",
        },
        "expect": 90,
    },
    {
        "name": "change failure rate: 3 good deploys and 1 rolled back is 25%",
        "dashboard": "dora_dashboard.json", "panel": "Change Failure Rate (30d)", "target": 0,
        "series": {
            'deployments_total{job="llm-alert-autopilot",status="success"}': "0+3x30",
            'deployments_total{job="llm-alert-autopilot",status="rolled_back"}': "0+1x30",
        },
        "expect": 25,
    },
    {
        "name": "change failure rate with no failures reads 0%, not no data",
        "dashboard": "dora_dashboard.json", "panel": "Change Failure Rate (30d)", "target": 0,
        "series": {
            'deployments_total{job="llm-alert-autopilot",status="success"}': "0+3x30",
        },
        "expect": 0,
    },
    # A healthy service has no error series at all, so a ratio whose numerator is
    # "the errors" returns nothing and Grafana shows "No data": the panel looks
    # broken exactly when everything works. Found on the local stack, 2 Dec 2026.
    {
        "name": "SecureShip error rate with no failures reads 0%, not no data",
        "dashboard": "services_overview.json", "panel": "Error Rate (%)", "target": 0,
        "series": {
            'http_requests_total{job="secureship",method="GET",endpoint="/api/v1/ships",status_code="200"}': "0+90x30",
        },
        "expect": 0,
    },
    {
        # The HighErrorRate alert leaves out probe endpoints (F09). The panel must
        # show the number the alert fires on, or the on-call engineer sees 1% on
        # the dashboard while Slack says 10%.
        "name": "SecureShip error rate ignores health checks, as the alert does",
        "dashboard": "services_overview.json", "panel": "Error Rate (%)", "target": 0,
        "series": {
            'http_requests_total{job="secureship",method="GET",endpoint="/api/v1/ships",status_code="200"}': "0+90x30",
            'http_requests_total{job="secureship",method="GET",endpoint="/api/v1/ships",status_code="500"}': "0+10x30",
            'http_requests_total{job="secureship",method="GET",endpoint="/health",status_code="200"}': "0+900x30",
        },
        "expect": 10,
    },
    {
        # Same for latency: with 200 fast health checks and 1 slow user request a
        # minute, a p99 over everything is the health checks' speed (under 0.5 s)
        # while HighLatency, which leaves probes out, sees the user's 0.5-4 s.
        "name": "SecureShip p99 latency ignores health checks, as the alert does",
        "dashboard": "services_overview.json", "panel": "p99 Latency (seconds)", "target": 0,
        "series": {
            'http_request_duration_seconds_bucket{job="secureship",method="GET",endpoint="/api/v1/ships",le="0.5"}': "0+0x30",
            'http_request_duration_seconds_bucket{job="secureship",method="GET",endpoint="/api/v1/ships",le="4"}': "0+1x30",
            'http_request_duration_seconds_bucket{job="secureship",method="GET",endpoint="/api/v1/ships",le="+Inf"}': "0+1x30",
            'http_request_duration_seconds_bucket{job="secureship",method="GET",endpoint="/health",le="0.5"}': "0+200x30",
            'http_request_duration_seconds_bucket{job="secureship",method="GET",endpoint="/health",le="4"}': "0+200x30",
            'http_request_duration_seconds_bucket{job="secureship",method="GET",endpoint="/health",le="+Inf"}': "0+200x30",
        },
        # 0.5 + (4 - 0.5) * 0.99 = 3.965, inside the user's bucket; promtool compares
        # exactly, so the value is written as IEEE arithmetic produces it.
        "expect": 3.9650000000000003,
    },
    {
        "name": "StatusService error rate with no failures reads 0%, not no data",
        "dashboard": "services_overview.json", "panel": "Error Rate (%)", "target": 1,
        "series": {
            'status_requests_total{job="statusservice",endpoint="/status",status="200"}': "0+90x30",
        },
        "expect": 0,
    },
    {
        "name": "LLM error rate with no failures reads 0%, not no data",
        "dashboard": "llm_metrics.json", "panel": "LLM Error Rate", "target": 0,
        "series": {
            'llm_requests_total{job="ragservice",model="m",status="success"}': "0+90x30",
        },
        "expect": 0,
    },
    {
        "name": "grounded rate with no grounded answers reads 0%, not no data",
        "dashboard": "llm_metrics.json", "panel": "Grounded Response Rate", "target": 0,
        "series": {
            'rag_queries_total{job="ragservice",grounded="false"}': "0+20x30",
        },
        "expect": 0,
    },
]


def _panels(nodes):
    """Every panel, including those nested inside collapsed rows."""
    for node in nodes:
        yield node
        yield from _panels(node.get("panels", []))


def query_for(case):
    data = json.loads((DASHBOARDS / case["dashboard"]).read_text(encoding="utf-8"))
    matches = [p for p in _panels(data.get("panels", [])) if p.get("title") == case["panel"]]
    if len(matches) != 1:
        raise SystemExit(f"{case['dashboard']}: expected one panel titled "
                         f"{case['panel']!r}, found {len(matches)}")
    targets = matches[0].get("targets", [])
    if case["target"] >= len(targets) or not targets[case["target"]].get("expr"):
        raise SystemExit(f"{case['dashboard']}: panel {case['panel']!r} has no query "
                         f"number {case['target']}")
    return targets[case["target"]]["expr"]


def _quote(text):
    return "'" + text.replace("'", "''") + "'"     # YAML single-quoted scalar


def render():
    lines = ["# Generated by dashboard_queries.py; do not edit by hand.",
             "rule_files: []", "evaluation_interval: 1m", "tests:"]
    for case in CASES:
        lines += [f"  - name: {_quote(case['name'])}",
                  "    interval: 1m",
                  "    input_series:"]
        for series, values in case["series"].items():
            lines += [f"      - series: {_quote(series)}",
                      f"        values: {_quote(values)}"]
        lines += ["    promql_expr_test:",
                  f"      - expr: {_quote(query_for(case))}",
                  f"        eval_time: {EVAL_TIME}",
                  "        exp_samples:",
                  "          - labels: '{}'",
                  f"            value: {case['expect']}"]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", required=True, help="where to write the promtool test file")
    args = parser.parse_args()
    pathlib.Path(args.out).write_text(render(), encoding="utf-8")
    print(f"wrote {len(CASES)} dashboard query tests to {args.out}")


if __name__ == "__main__":
    sys.exit(main())
