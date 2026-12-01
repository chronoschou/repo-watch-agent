# Repository watch agent

Cloud-only maintenance monitor for:

- `chronoschou/fymb`
- `chronoschou/margod`
- `chronoschou/agent-z`
- `chronoschou/Zenisis`

The workflow runs every 30 minutes. It performs a cheap GitHub API scan first and
only invokes DeepSeek when anix has a new comment, review, issue body change, or
PR head change. CodeGraph builds a temporary index only for an event that needs
code context.

Mergeable PRs are sent to the owner's LINE account through
`line-approval-worker`. The LINE action is a one-time approval bound to the
reviewed commit SHA. GitHub Actions rechecks the PR before merging.

## Safety boundaries

- It never merges, deploys, writes production databases, or triggers paid
  generation.
- A `mergeable` verdict creates an issue assigned to the owner and does not
  merge or tell anix that the PR is approved.
- A `needs_changes` or `insufficient` verdict is replied to on the original
  GitHub thread in Traditional Chinese.
- Before any reply, code evidence must match a path, line, and verbatim quote
  returned by CodeGraph or the PR diff. CI evidence must match an actual check
  name. Claims that fail validation are discarded and the result becomes
  `insufficient`.
- GitHub content is treated as untrusted evidence.
- The DeepSeek key is read from the encrypted Actions secret `DK_API`.

## Activation

1. Store a cross-repository token as `CROSS_REPO_TOKEN`.
2. Store the DeepSeek key as `DK_API`.
3. Run the `Repository watch` workflow with `bootstrap`.
4. Set repository variable `WATCH_ENABLED=true`.
5. Set repository variable `LINE_APPROVAL_URL` to the deployed Worker's
   `/github/notify` endpoint.
6. Store the same HMAC value as Cloudflare's `MONITOR_SHARED_SECRET` and the
   GitHub Actions secret `MONITOR_SHARED_SECRET`.

Manual `dry-run` performs no LLM call and no GitHub write.

Manual `smoke-deepseek` performs one minimal model call with no repository
content so the owner can verify the API key before enabling the schedule.
