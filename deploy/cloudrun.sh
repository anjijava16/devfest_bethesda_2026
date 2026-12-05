#!/usr/bin/env bash
# Cloud Run sketch for the full diagram. Read before running.
#   Edge:     Cloud Armor policy (WAF + DDoS) on an external HTTPS load balancer in front of `shop-api`
#             (or API Gateway / Apigee if you need API products and quotas)
#   Identity: your identity provider (OIDC) instead of /api/login; Identity-Aware Proxy for the reviewer UI
#   Data:     Cloud SQL Postgres (pgvector enabled) as session store + system of record, Memorystore Redis
#   RAG:      RAG_BACKEND=pgvector on Cloud SQL, or a Qdrant cluster (QDRANT_URL)
#   Models:   GPT-4.1 (OpenAI or Azure OpenAI) or Claude via LiteLLM; keys from Secret Manager.
#             Create one secret: openai-api-key (or anthropic-api-key and swap it below).
set -euo pipefail
PROJECT=${PROJECT:?set PROJECT}; REGION=${REGION:-us-east4}
IMAGE=$REGION-docker.pkg.dev/$PROJECT/agents/shop:$(git rev-parse --short HEAD 2>/dev/null || echo dev)
gcloud builds submit --tag "$IMAGE" .

SQL=$PROJECT:$REGION:shop-pg
REDIS_HOST=$(gcloud redis instances describe shop-redis --region=$REGION --format='value(host)')
COMMON=(--image "$IMAGE" --region $REGION --network default --subnet default --vpc-egress private-ranges-only
  --add-cloudsql-instances "$SQL" --set-secrets SIGNING_KEY=shop-signing-key:latest,SERVICE_TOKEN=shop-service-token:latest,DB_PASSWORD=shop-db-password:latest,OPENAI_API_KEY=openai-api-key:latest
  --set-env-vars "DATABASE_URL=postgresql+asyncpg://shop:\${DB_PASSWORD}@/shop?host=/cloudsql/$SQL,REDIS_URL=redis://$REDIS_HOST:6379/0,RAG_BACKEND=pgvector,MODEL=gpt-4.1")

declare -A PORTS=([billing-mcp]=8101 [orders-mcp]=8102 [service-mcp]=8103 [knowledge-mcp]=8104
                  [billing-agent]=8201 [orders-agent]=8202 [service-agent]=8203 [knowledge-agent]=8204)
URLS=""
for svc in billing-mcp orders-mcp service-mcp knowledge-mcp; do      # MCP servers first
  gcloud run deploy "shop-$svc" "${COMMON[@]}" --no-allow-unauthenticated --port "${PORTS[$svc]}" \
    --command python --args=-m,app.serve,"$svc"
  VAR=$(echo "$svc" | tr 'a-z-' 'A-Z_')_URL
  URLS+="$VAR=$(gcloud run services describe shop-$svc --region $REGION --format='value(status.url)'),"
done
for svc in billing-agent orders-agent service-agent knowledge-agent; do
  gcloud run deploy "shop-$svc" "${COMMON[@]}" --no-allow-unauthenticated --port "${PORTS[$svc]}" \
    --command python --args=-m,app.serve,"$svc" --update-env-vars "${URLS%,}"
  VAR=$(echo "$svc" | tr 'a-z-' 'A-Z_')_URL; URLS+="$VAR=$(gcloud run services describe shop-$svc --region $REGION --format='value(status.url)'),"
done
# Ingestion: Cloud Run disks are throwaway, so the uploads folder is a Cloud Storage bucket mount.
gcloud run deploy shop-ingest "${COMMON[@]}" --no-allow-unauthenticated --port 8300 \
  --command python --args=-m,app.serve,ingest --update-env-vars UPLOAD_DIR=/uploads \
  --add-volume name=uploads,type=cloud-storage,bucket="$PROJECT-shop-uploads" --add-volume-mount volume=uploads,mount-path=/uploads
URLS+="INGEST_URL=$(gcloud run services describe shop-ingest --region $REGION --format='value(status.url)'),"
gcloud run deploy shop-api "${COMMON[@]}" --ingress internal-and-cloud-load-balancing --update-env-vars "${URLS%,}" \
  --min-instances 1
# Next: put the HTTPS load balancer + Cloud Armor in front of shop-api, and swap SERVICE_TOKEN for
# Cloud Run IAM (roles/run.invoker + ID tokens) between services.
