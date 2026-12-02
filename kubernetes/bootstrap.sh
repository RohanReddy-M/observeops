#!/usr/bin/env bash
# ─── K8s Bootstrap ────────────────────────────────────────────────────────────
# Run this ONCE before ArgoCD deploys anything.
# Creates secrets that cannot be stored in git (they contain real API keys).
#
# Order matters:
#   1. Namespace  — everything else lives inside it
#   2. Secrets    — pods reference these; must exist before pods start
#   3. ArgoCD app — now safe to deploy (secrets already in place)
#
# Usage:
#   kubectl config use-context <your-eks-context>
#   bash kubernetes/bootstrap.sh

set -e

NAMESPACE=observeops
GROQ_KEY="${GROQ_API_KEY:-}"

if [ -z "$GROQ_KEY" ]; then
  echo "ERROR: Set GROQ_API_KEY before running this script."
  echo "  export GROQ_API_KEY=gsk_..."
  exit 1
fi

echo "==> Creating namespace..."
kubectl apply -f kubernetes/namespace.yaml

# SecureShip refuses to start without an API key once a DynamoDB table is
# configured, and its manifest set the table but never a key: every pod
# crash-looped. The key now comes from this Secret (SECURESHIP_API_KEY); supply
# one, or a random one is generated. It is printed once, like the Grafana password.
SECURESHIP_KEY="${SECURESHIP_API_KEY:-}"
if [ -z "$SECURESHIP_KEY" ]; then
  SECURESHIP_KEY=$(openssl rand -hex 20)
  echo "  SECURESHIP_API_KEY not set — generated one (send it as the X-API-Key header):"
  echo "  ${SECURESHIP_KEY}"
fi

echo "==> Creating observeops-secrets (GROQ_API_KEY, SECURESHIP_API_KEY)..."
kubectl create secret generic observeops-secrets \
  --from-literal=GROQ_API_KEY="$GROQ_KEY" \
  --from-literal=SECURESHIP_API_KEY="$SECURESHIP_KEY" \
  --namespace "$NAMESPACE" \
  --dry-run=client -o yaml | kubectl apply -f -

# All three Deployments run as this ServiceAccount, which only the eksctl config
# created, so on any other cluster no pod could start. Creating it here is
# harmless on EKS: applying a manifest without annotations leaves the IRSA role
# annotation eksctl put on it alone.
echo "==> Creating ServiceAccount observeops-sa..."
kubectl create serviceaccount observeops-sa --namespace "$NAMESPACE" \
  --dry-run=client -o yaml | kubectl apply -f -

# Previously a real password ("change-me-in-production") was committed directly
# in kubernetes/monitoring/grafana/deployment.yaml as a Secret object — creating
# it here instead means nothing sensitive is ever in git, same as GROQ_API_KEY
# above. If GRAFANA_ADMIN_PASSWORD isn't supplied, generate a strong random one
# rather than fall back to any hardcoded default.
echo "==> Creating grafana-secret (admin password)..."
GRAFANA_PASS="${GRAFANA_ADMIN_PASSWORD:-}"
if [ -z "$GRAFANA_PASS" ]; then
  GRAFANA_PASS=$(openssl rand -base64 24)
  echo "  GRAFANA_ADMIN_PASSWORD not set — generated a random password:"
  echo "  ${GRAFANA_PASS}"
  echo "  Save this now — it is not stored anywhere else."
fi
kubectl create secret generic grafana-secret \
  --from-literal=admin-password="$GRAFANA_PASS" \
  --namespace "$NAMESPACE" \
  --dry-run=client -o yaml | kubectl apply -f -

echo "==> Creating observeops-config (OTel endpoint)..."
OBS_IP=$(aws ssm get-parameter \
  --name "/observeops/production/obs_server_ip" \
  --query "Parameter.Value" --output text 2>/dev/null || \
  cd terraform && terraform output -raw obs_server_private_ip 2>/dev/null || echo "")
if [ -z "$OBS_IP" ]; then
  echo "  WARNING: Could not resolve obs server IP. OTel traces will not reach the collector."
  echo "  Set OBS_SERVER_IP manually: kubectl create configmap observeops-config --from-literal=OBS_SERVER_OTLP_ENDPOINT=http://<obs-ip>:4317 -n $NAMESPACE"
else
  kubectl create configmap observeops-config \
    --from-literal=OBS_SERVER_OTLP_ENDPOINT="http://${OBS_IP}:4317" \
    --namespace "$NAMESPACE" \
    --dry-run=client -o yaml | kubectl apply -f -
  echo "  OTel endpoint: http://${OBS_IP}:4317"
fi

echo "==> Installing ArgoCD..."
kubectl create namespace argocd --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -n argocd \
  -f https://raw.githubusercontent.com/argoproj/argo-cd/stable/manifests/install.yaml

echo "==> Waiting for ArgoCD to be ready..."
kubectl wait --for=condition=available deployment/argocd-server \
  -n argocd --timeout=120s

echo "==> Injecting ACM certificate ARN into ingress..."
ACM_CERT_ARN=$(cd terraform && terraform output -raw acm_certificate_arn 2>/dev/null || echo "")
if [ -n "$ACM_CERT_ARN" ]; then
  sed -i "s|__ACM_CERT_ARN__|${ACM_CERT_ARN}|g" kubernetes/ingress/ingress.yaml
  echo "  Cert ARN injected: ${ACM_CERT_ARN}"
else
  echo "  WARNING: Could not get cert ARN from Terraform. Ingress TLS will not work."
  echo "  Run: terraform -chdir=terraform output -raw acm_certificate_arn"
fi

echo "==> Bootstrapping App of Apps (sync waves will enforce deploy order)..."
kubectl apply -f kubernetes/argocd/project.yaml
kubectl apply -f kubernetes/argocd/app-of-apps.yaml

echo ""
echo "Done. ArgoCD will now sync in wave order:"
echo "  Wave 0: monitoring  (PVCs bind, Prometheus starts)"
echo "  Wave 1: secureship, statusservice  (stateless APIs)"
echo "  Wave 2: ragservice  (needs observeops-secrets)"
echo ""
echo "Watch progress:"
echo "  kubectl get applications -n argocd"
echo "  kubectl get pods -n observeops -w"
