# Repository instructions

## Ownership

- `.github/workflows/` and `.github/scripts/` own GitHub-hosted Task and Session behavior.
- `apps/actions-worker/` owns the Cloudflare Provider's native Action declarations, handlers, and Worker configuration. Read its `CONTEXT.md` and the applicable ADR before changing Provider behavior.
- Workflow MCP owns the public Action Contract, discovery, validation, authorization, invocation admission, and orchestration. Do not duplicate its public contract or grant policy here.
- Preserve real platform differences. Share implementation only when an existing responsibility and consumer justify it.

## Verification and release

- Run `python3 -m unittest discover -s tests -p 'test_*.py'` for GitHub Task/Session changes and the applicable CI workflow for broader checks.
- Run `pnpm install --frozen-lockfile` and `pnpm run check` for Cloudflare Provider or release-guard changes.
- `.github/workflows/ci.yml` and `.github/workflows/provider-ci.yml` retain separate platform checks. Changes to either workflow must keep its existing safety and release behavior.
- `.github/workflows/release-actions.yml` is the Cloudflare Provider production release and recovery entry point. Source changes, CI, merge, or a repository rename do not authorize or perform production release.
- The Cloudflare Worker service name remains `cloudflare-actions`. Its manifest `source_repository` fields describe the currently deployed Provider identity and must not be inferred from the Git remote. Change that identity only as part of a separately authorized, coordinated migration with Workflow MCP and actual production readback.

## Historical and current contracts

- Keep historical ADRs and Issue links as evidence; update current app context and README when active behavior changes.
- Do not remove an Action, credential, binding, or compatibility behavior merely because source moved. Verify actual consumers and preserve the established release and recovery boundaries.
- Never turn an unknown external effect into success or retry it automatically.
