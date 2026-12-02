# Rohan Reddy M

B.Tech CSE (AI & ML), 2025 · looking for a first DevOps / Cloud / SRE role · Bengaluru

<!-- A copy of the ObserveOps part of the GitHub profile README. The live file is
     README.md in the RohanReddy-M repository. Corrected 2 Dec 2026: the earlier
     text claimed "production-grade", detection "in <30 seconds" by AlertManager,
     an LLM that "finds the root cause" and a "fix command ... no human involved",
     4 dashboards and running Kubernetes. None of that was true. -->

---

## ObserveOps

**[github.com/RohanReddy-M/observeops](https://github.com/RohanReddy-M/observeops)** · [run it locally](https://github.com/RohanReddy-M/observeops#run-it-locally) · deployed to AWS once to verify it (Oct 2026), torn down afterwards

A learning project about how a system fails and how it gets watched: four Python services behind nginx, monitoring on a separate server, AWS built with Terraform, and a GitHub Actions pipeline with OIDC, health checks and automatic rollback. When a service fails:

1. Prometheus marks its alert firing after about 74 seconds (measured once on AWS; a one-minute `for:` window on purpose, so a blip that heals itself does not page)
2. AlertManager routes it to Slack and to an alert assistant
3. The assistant reads the service's recent error logs from Loki and asks a hosted model for a hypothesis and one read-only next check, posted to Slack labelled unverified, for a person to act on

**Cloud infrastructure:** Terraform (VPC, private subnets, EC2, ALB, DynamoDB, Lambda, EventBridge, SSM, CloudWatch alarms) · IMDSv2 · one IAM role per server · OIDC for CI/CD (no stored AWS keys)

**Delivery:** GitHub Actions · Docker · nginx · tests for the services, the alert rules, the dashboard queries and the deploy and teardown scripts

**Observability:** Prometheus · Grafana (5 dashboards) · Loki · AlertManager · Tempo · OpenTelemetry · SLOs with burn-rate alerts

**AI layer:** LangGraph/FAISS retrieval over the project's runbooks · Groq · CloudTrail security alerts through EventBridge and Lambda

**Written, not yet run on a real cluster:** Kubernetes manifests and an Argo CD layout

---

## Stack

`AWS` `Terraform` `Docker` `GitHub Actions` `Python` `FastAPI` `Flask`
`Prometheus` `Grafana` `Loki` `AlertManager` `OpenTelemetry` `LangGraph` `FAISS` `nginx`

---

machireddy23@gmail.com
