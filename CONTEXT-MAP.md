# Context map

| Area | Source of truth | Read when changing |
| --- | --- | --- |
| GitHub Tasks and Sessions | `.github/workflows/`, `.github/scripts/` | The affected workflow, script, tests, and this repository's CI contract |
| Reusable media, document, and artifact helpers | `.github/scripts/media_download.py`, `feishu_export/`, `markdown_package.py`, `artifact_upload.py` | Media Download Spec #274; document packaging/upload context from #200; R2 primitives in `file_handoff.py`. Only media-download is a public Task in this group |
| Cloudflare Actions Provider | `apps/actions-worker/` | `apps/actions-worker/CONTEXT.md`, its tests, Wrangler config, and relevant ADRs |
| Provider maintenance and recovery | `scripts/actions-*.mjs`, `.github/workflows/release-actions.yml` | Release guard, release workflow, and the Provider compatibility ADR |
| Public Action Contract, catalog, grants, and orchestration | `lirtual/mcp-workers`, Workflow MCP | Its current action parser/compiler, tests, and applicable task authority |

The Provider's native declaration is the source for its current input and output
schemas. Workflow MCP owns public Action behavior and independently constrains
which effects may be authorized. A schema discovered from the Provider does not
grant permission to execute that effect.

The Cloudflare service name and currently published Provider source identity are
runtime contracts. A code repository merge or rename does not change the live
Worker identity by itself.
