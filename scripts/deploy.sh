#!/usr/bin/env bash
# =============================================================================
# Aperture — Cloud Run Deployment
#
# Run once (and on every code update):
#   chmod +x scripts/deploy.sh
#   ./scripts/deploy.sh
#
# Prerequisites:
#   - gcloud CLI installed and authenticated
#   - Docker running locally
#   - .env file populated (used to push secrets to Secret Manager)
# =============================================================================
set -euo pipefail

# ── Config ────────────────────────────────────────────────────────────────────
PROJECT_ID="aperture-prod-20260221"
REGION="us-central1"
SERVICE_NAME="aperture"
REPO_NAME="aperture-repo"
IMAGE="$REGION-docker.pkg.dev/$PROJECT_ID/$REPO_NAME/$SERVICE_NAME"

# --quick skips one-time setup (API enables, IAM grants, secret sync)
QUICK=false
SKIP_DASHBOARD=false
for arg in "$@"; do
  case "$arg" in
    --quick)           QUICK=true ;;
    --skip-dashboard)  SKIP_DASHBOARD=true ;;
  esac
done

DEPLOY_FLAGS=""
[ "$QUICK" = "true" ] && DEPLOY_FLAGS=" (quick mode)"
[ "$SKIP_DASHBOARD" = "true" ] && DEPLOY_FLAGS="$DEPLOY_FLAGS (no dashboard)"
echo "=== Aperture Deployment${DEPLOY_FLAGS} ==="
echo "Project : $PROJECT_ID"
echo "Region  : $REGION"
echo "Image   : $IMAGE"
echo ""

if [ "$QUICK" = false ]; then
  # ── Step 1: Enable APIs ─────────────────────────────────────────────────────
  echo "--- Enabling required APIs..."
  gcloud services enable \
    artifactregistry.googleapis.com \
    secretmanager.googleapis.com \
    cloudtasks.googleapis.com \
    --project="$PROJECT_ID"

  # ── Step 2: Create Artifact Registry repo (idempotent) ───────────────────────
  echo "--- Creating Artifact Registry repository (if not exists)..."
  gcloud artifacts repositories describe "$REPO_NAME" \
    --location="$REGION" --project="$PROJECT_ID" &>/dev/null || \
  gcloud artifacts repositories create "$REPO_NAME" \
    --repository-format=docker \
    --location="$REGION" \
    --project="$PROJECT_ID"
fi

# ── Step 3: Configure Docker auth ────────────────────────────────────────────
echo "--- Configuring Docker authentication..."
gcloud auth configure-docker "$REGION-docker.pkg.dev" --quiet

# ── Step 4: Build and push image (with registry cache) ───────────────────────
echo "--- Building Docker image..."
docker buildx build \
  --platform linux/amd64 \
  --cache-from "type=registry,ref=$IMAGE:latest" \
  --cache-to "type=inline" \
  -t "$IMAGE:latest" \
  --push \
  .

if [ "$QUICK" = false ]; then
  # ── Step 5: Push secrets to Secret Manager ───────────────────────────────────
  echo "--- Syncing secrets to Secret Manager..."

  push_secret() {
    local name="$1"
    local value="$2"
    if gcloud secrets describe "$name" --project="$PROJECT_ID" &>/dev/null; then
      printf '%s' "$value" | gcloud secrets versions add "$name" \
        --data-file=- --project="$PROJECT_ID"
    else
      printf '%s' "$value" | gcloud secrets create "$name" \
        --data-file=- --project="$PROJECT_ID" --replication-policy=automatic
    fi
  }

  cleanup_secret_versions() {
    local name="$1"
    gcloud secrets versions list "$name" \
      --project="$PROJECT_ID" \
      --filter="state:ENABLED OR state:DISABLED" \
      --sort-by="~createTime" \
      --format="value(name)" \
      | tail -n +2 \
      | while read -r ver; do
          gcloud secrets versions destroy "$ver" \
            --secret="$name" --project="$PROJECT_ID" --quiet 2>/dev/null || true
        done
  }

  # Load .env (skip comments and blank lines)
  if [ -f .env ]; then
    while IFS='=' read -r key value; do
      [[ "$key" =~ ^#.*$ || -z "$key" ]] && continue
      # Strip inline comments
      value="${value%%#*}"
      value="${value%"${value##*[![:space:]]}"}"  # rtrim
      case "$key" in
        TELEGRAM_BOT_TOKEN|TELEGRAM_CHAT_ID|GEMINI_API_KEY|INTERNAL_SECRET|TELEGRAM_WEBHOOK_SECRET|CLOUDFLARE_TUNNEL_TOKEN|MATTER_API_KEY|ADVISOR_BOT_TOKEN|ADVISOR_API_TOKEN)
          push_secret "aperture-$key" "$value"
          ;;
      esac
    done < .env
  else
    echo "WARNING: .env not found — skipping secret sync"
  fi

  echo "--- Cleaning up old secret versions..."
  for secret in TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID GEMINI_API_KEY INTERNAL_SECRET TELEGRAM_WEBHOOK_SECRET CLOUDFLARE_TUNNEL_TOKEN MATTER_API_KEY ADVISOR_BOT_TOKEN ADVISOR_API_TOKEN; do
    cleanup_secret_versions "aperture-$secret"
    echo "  ✓ aperture-$secret"
  done

  # ── Step 6: Grant Cloud Run SA access to secrets + Firestore ─────────────────
  echo "--- Granting service account permissions..."
  PROJECT_NUMBER=$(gcloud projects describe "$PROJECT_ID" --format="value(projectNumber)")
  SA="$PROJECT_NUMBER-compute@developer.gserviceaccount.com"

  gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member="serviceAccount:$SA" \
    --role="roles/datastore.user" --quiet

  gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member="serviceAccount:$SA" \
    --role="roles/run.developer" --quiet

  gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member="serviceAccount:$SA" \
    --role="roles/cloudtasks.enqueuer" --quiet

  echo "--- Creating Cloud Tasks queue (if not exists)..."
  gcloud tasks queues describe aperture-tasks \
    --location="$REGION" --project="$PROJECT_ID" &>/dev/null || \
  gcloud tasks queues create aperture-tasks \
    --location="$REGION" --project="$PROJECT_ID"

  for secret in TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID GEMINI_API_KEY INTERNAL_SECRET TELEGRAM_WEBHOOK_SECRET CLOUDFLARE_TUNNEL_TOKEN MATTER_API_KEY ADVISOR_BOT_TOKEN ADVISOR_API_TOKEN; do
    gcloud secrets add-iam-policy-binding "aperture-$secret" \
      --member="serviceAccount:$SA" \
      --role="roles/secretmanager.secretAccessor" \
      --project="$PROJECT_ID" --quiet
  done

  echo "--- Applying Firestore indexes..."
  while IFS= read -r index; do
    collection=$(echo "$index" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d['collectionGroup'])")
    fields=$(echo "$index" | python3 -c "
import sys, json
d = json.load(sys.stdin)
for f in d['fields']:
  order = f.get('order', 'ASCENDING').lower()
  print(f'--field-config=field-path={f[\"fieldPath\"]},order={order}')
" | tr '\n' ' ')
    # describe first; create only if missing (creation is async, errors on duplicate are safe to ignore)
    gcloud firestore indexes composite list \
      --project="$PROJECT_ID" --database="aperture-db" \
      --format="value(name)" 2>/dev/null \
      | grep -q "/$collection/" || \
    eval gcloud firestore indexes composite create \
      --project="$PROJECT_ID" --database="aperture-db" \
      --collection-group="$collection" \
      "$fields" --async --quiet 2>/dev/null && echo "  ✓ $collection" || true
  done < <(python3 -c "
import json, sys
data = json.load(open('firestore.indexes.json'))
for idx in data['indexes']:
    print(json.dumps(idx))
")
fi

# ── Step 6b: Sync prompts to Firestore (always runs) ─────────────────────────
echo "--- Syncing prompts to Firestore..."
.venv/bin/python scripts/sync_prompt.py

# ── Step 7: Deploy to Cloud Run ───────────────────────────────────────────────
DASHBOARD_VM_CONTROL_URL=$(grep '^DASHBOARD_VM_CONTROL_URL=' .env 2>/dev/null | cut -d'=' -f2- | sed 's/#.*//' | xargs || echo "")

echo "--- Deploying to Cloud Run..."
gcloud run deploy "$SERVICE_NAME" \
  --image="$IMAGE:latest" \
  --platform=managed \
  --region="$REGION" \
  --project="$PROJECT_ID" \
  --allow-unauthenticated \
  --min-instances=0 \
  --max-instances=2 \
  --memory=512Mi \
  --cpu=1 \
  --timeout=120 \
  `# Liveness probe: Cloud Run reports a container Ready as long as the process` \
  `# is up, so on 2026-09-25 a wedged event loop served 504s for two hours` \
  `# DECISIONS_GATE_ENABLED turns on the archive gate (triage/decisions_gate.py):` \
  `# a second opinion from gemini-decision-1 before mail is filed away unseen.` \
  `# It fails open, so an outage there degrades to the old behaviour. Switch it` \
  `# off without a redeploy by running gcloud run services update aperture with` \
  `# --region=us-central1 --update-env-vars=DECISIONS_GATE_ENABLED=false` \
  `# without being replaced. Probing /health kills a hung container in ~90s.` \
  --liveness-probe="httpGet.path=/health,initialDelaySeconds=30,periodSeconds=30,timeoutSeconds=5,failureThreshold=3" \
  --set-env-vars="GCP_PROJECT_ID=$PROJECT_ID,FIRESTORE_DATABASE=aperture-db,PUBSUB_TOPIC=aperture-gmail-push,PUBSUB_SUBSCRIPTION=aperture-gmail-push-sub,LLM_PROVIDER=gemini,GEMINI_MODEL=gemini-3.5-flash-lite,DECISIONS_GATE_ENABLED=true,TIMEZONE=America/Chicago,LOG_LEVEL=INFO,ENVIRONMENT=production,CLOUD_RUN_REGION=$REGION,DASHBOARD_VM_CONTROL_URL=$DASHBOARD_VM_CONTROL_URL" \
  --set-secrets="TELEGRAM_BOT_TOKEN=aperture-TELEGRAM_BOT_TOKEN:latest,TELEGRAM_CHAT_ID=aperture-TELEGRAM_CHAT_ID:latest,GEMINI_API_KEY=aperture-GEMINI_API_KEY:latest,INTERNAL_SECRET=aperture-INTERNAL_SECRET:latest,TELEGRAM_WEBHOOK_SECRET=aperture-TELEGRAM_WEBHOOK_SECRET:latest,MATTER_API_KEY=aperture-MATTER_API_KEY:latest,ADVISOR_BOT_TOKEN=aperture-ADVISOR_BOT_TOKEN:latest,ADVISOR_API_TOKEN=aperture-ADVISOR_API_TOKEN:latest"

# ── Step 8: Print the service URL ─────────────────────────────────────────────
SERVICE_URL=$(gcloud run services describe "$SERVICE_NAME" \
  --region="$REGION" --project="$PROJECT_ID" \
  --format="value(status.url)")

# ── Step 8b: Inject service URL into aperture env ────────────────────────────
echo "--- Injecting service URL into Cloud Run env..."
gcloud run services update "$SERVICE_NAME" \
  --region="$REGION" --project="$PROJECT_ID" \
  --update-env-vars="CLOUD_RUN_URL=$SERVICE_URL" \
  --quiet

# ── Step 9: Register Telegram webhook ────────────────────────────────────────
echo "--- Registering Telegram webhook..."
BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' .env | cut -d'=' -f2- | sed 's/#.*//' | xargs)
WEBHOOK_SECRET=$(grep '^TELEGRAM_WEBHOOK_SECRET=' .env | cut -d'=' -f2- | sed 's/#.*//' | xargs)

if [ -n "$BOT_TOKEN" ]; then
  WEBHOOK_URL="$SERVICE_URL/webhook/telegram"
  PAYLOAD="{\"url\": \"$WEBHOOK_URL\", \"allowed_updates\": [\"callback_query\", \"message\"]"
  if [ -n "$WEBHOOK_SECRET" ]; then
    PAYLOAD="$PAYLOAD, \"secret_token\": \"$WEBHOOK_SECRET\""
  fi
  PAYLOAD="$PAYLOAD}"

  RESPONSE=$(curl -s -X POST \
    "https://api.telegram.org/bot${BOT_TOKEN}/setWebhook" \
    -H "Content-Type: application/json" \
    -d "$PAYLOAD")

  if echo "$RESPONSE" | grep -q '"ok":true'; then
    echo "Telegram webhook registered: $WEBHOOK_URL"
  else
    echo "WARNING: Telegram webhook registration failed: $RESPONSE"
  fi
else
  echo "WARNING: TELEGRAM_BOT_TOKEN not found in .env — skipping webhook registration"
fi

# ── Step 9b: Register ADAM's webhook ─────────────────────────────────────────
# ADAM (notifications/advisor.py) is a separate bot, so a separate setWebhook. It
# reuses TELEGRAM_WEBHOOK_SECRET: both secrets only prove a request came from
# Telegram, and ADAM's webhook can do nothing but store a reply.
echo "--- Registering ADAM (advisor) webhook..."
ADVISOR_BOT_TOKEN=$(grep '^ADVISOR_BOT_TOKEN=' .env | cut -d'=' -f2- | sed 's/#.*//' | xargs)
if [ -n "$ADVISOR_BOT_TOKEN" ]; then
  ADV_URL="$SERVICE_URL/webhook/advisor"
  ADV_PAYLOAD="{\"url\": \"$ADV_URL\", \"allowed_updates\": [\"message\"]"
  if [ -n "$WEBHOOK_SECRET" ]; then
    ADV_PAYLOAD="$ADV_PAYLOAD, \"secret_token\": \"$WEBHOOK_SECRET\""
  fi
  ADV_PAYLOAD="$ADV_PAYLOAD}"
  ADV_RESPONSE=$(curl -s -X POST \
    "https://api.telegram.org/bot${ADVISOR_BOT_TOKEN}/setWebhook" \
    -H "Content-Type: application/json" \
    -d "$ADV_PAYLOAD")
  if echo "$ADV_RESPONSE" | grep -q '"ok":true'; then
    echo "ADAM webhook registered: $ADV_URL"
  else
    echo "WARNING: ADAM webhook registration failed: $ADV_RESPONSE"
  fi
else
  echo "WARNING: ADVISOR_BOT_TOKEN not found in .env — skipping ADAM webhook"
fi

# ── Step 10: Build and deploy dashboard ──────────────────────────────────────
if [ "$SKIP_DASHBOARD" = true ]; then
  echo "--- Skipping dashboard (--skip-dashboard)"
else
DASHBOARD_IMAGE="$REGION-docker.pkg.dev/$PROJECT_ID/$REPO_NAME/aperture-dashboard"

echo "--- Building dashboard image..."
docker buildx build \
  --platform linux/amd64 \
  --file Dockerfile.dashboard \
  --cache-from "type=registry,ref=$DASHBOARD_IMAGE:latest" \
  --cache-to "type=inline" \
  -t "$DASHBOARD_IMAGE:latest" \
  --push \
  .

echo "--- Deploying dashboard to Cloud Run..."
gcloud run deploy aperture-dashboard \
  --image="$DASHBOARD_IMAGE:latest" \
  --platform=managed \
  --region="$REGION" \
  --project="$PROJECT_ID" \
  --allow-unauthenticated \
  --min-instances=0 \
  --max-instances=1 \
  --memory=1Gi \
  --cpu=1 \
  --timeout=300 \
  --set-env-vars="GCP_PROJECT_ID=$PROJECT_ID,FIRESTORE_DATABASE=aperture-db,TIMEZONE=America/Chicago" \
  --set-secrets="TELEGRAM_BOT_TOKEN=aperture-TELEGRAM_BOT_TOKEN:latest,TELEGRAM_CHAT_ID=aperture-TELEGRAM_CHAT_ID:latest,GEMINI_API_KEY=aperture-GEMINI_API_KEY:latest,INTERNAL_SECRET=aperture-INTERNAL_SECRET:latest"

echo "--- Resetting dashboard Firestore state..."
GCP_PROJECT_ID="$PROJECT_ID" FIRESTORE_DATABASE="aperture-db" \
  .venv/bin/python -c "
import os
from google.cloud import firestore
db = firestore.Client(project=os.environ['GCP_PROJECT_ID'], database=os.environ['FIRESTORE_DATABASE'])
db.collection('aperture_config').document('dashboard_state').set({'active': False, 'expires_at': None, 'task_name': ''})
print('  dashboard_state reset to inactive')
"
fi  # end skip-dashboard check

if [ "$QUICK" = false ]; then
  # ── Step 11: Create/update Cloud Scheduler jobs ──────────────────────────────
  echo "--- Configuring Cloud Scheduler jobs..."
  SCHEDULER_SA="$PROJECT_NUMBER-compute@developer.gserviceaccount.com"

  upsert_scheduler_job() {
    local job_name="$1"
    local schedule="$2"
    local uri="$3"
    local description="$4"
    local secret
    secret=$(grep '^INTERNAL_SECRET=' .env | cut -d'=' -f2- | sed 's/#.*//' | xargs)
    if gcloud scheduler jobs describe "$job_name" --location="$REGION" --project="$PROJECT_ID" &>/dev/null; then
      gcloud scheduler jobs update http "$job_name" \
        --location="$REGION" --project="$PROJECT_ID" \
        --schedule="$schedule" --time-zone="America/Chicago" \
        --uri="$uri" --http-method=POST \
        --oidc-service-account-email="$SCHEDULER_SA" \
        --update-headers "X-Aperture-Secret=$secret" \
        --quiet
    else
      gcloud scheduler jobs create http "$job_name" \
        --location="$REGION" --project="$PROJECT_ID" \
        --description="$description" \
        --schedule="$schedule" --time-zone="America/Chicago" \
        --uri="$uri" --http-method=POST \
        --oidc-service-account-email="$SCHEDULER_SA" \
        --headers "X-Aperture-Secret=$secret" \
        --quiet
    fi
    echo "  ✓ $job_name ($schedule)"
  }

  # Cadence must stay in sync with _TICK_MINUTES in notifications/telegram_webhook.py,
  # which rounds the "rings at" confirmation up to the next run of this job.
  upsert_scheduler_job "aperture-process-snoozes" "*/5 * * * *" "$SERVICE_URL/internal/process-snoozes" "Re-fire expired snoozes"
  upsert_scheduler_job "aperture-digest-morning"  "30 7 * * *"  "$SERVICE_URL/internal/digest/morning"   "Morning archive digest"
  upsert_scheduler_job "aperture-digest-evening"  "30 17 * * *" "$SERVICE_URL/internal/digest/evening"   "Evening inbox digest"
  upsert_scheduler_job "aperture-matter-reminder" "0 20 * * *"  "$SERVICE_URL/internal/matter-reminder"  "Matter reading queue reminder"
fi

echo ""
echo "=== Deployment Complete ==="
echo "Service URL: $SERVICE_URL"
echo ""
