# Zenisis

- Product: Zenisis AI video production platform.
- Current production runtime: Cloudflare Workers.
- Production health endpoint: `https://zenisis.ai/api/health`.
- Do not assume the retired GCP Cloud Run topology.
- Do not trigger paid media generation, billing, production database writes, merges, or deployments during review.
- Failure diagnosis must distinguish browser evidence, request IDs, structured Worker errors, and unverified hypotheses.
