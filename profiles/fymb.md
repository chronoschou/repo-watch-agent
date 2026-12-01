# FYM

- Product: FYM, a product-video workflow.
- Current production runtime: Cloudflare Workers.
- Production health endpoint: `https://zenisis.ai/fymb/api/health`.
- Do not assume the retired GCP Cloud Run topology.
- Do not trigger paid media generation, billing, production database writes, merges, or deployments during review.
- Use the repository's documented test, lint, typecheck, and build commands.
