# Cloudflare Actions — context

A single Cloudflare Worker exposes a build-time Action catalog through the private `ACTIONS` Service Binding. The authoritative action names, manifests, schemas and handlers are in the worker source. There is no dynamic provider registry or public general-purpose action endpoint.

Workflow MCP owns orchestration, Published Plans, approvals, D1 reservations, admission and cancellation. This Provider executes the reviewed effect only for a matching Action identity and contract, binding the actual Provider deployment identity to the invocation. The current catalog includes only `bark.send` and `email.send`. The former `bark.send_notification` identity is not an alias and cannot start new execution; prior Plans, Runs and Invocation evidence remain immutable. Dub, EnvShare, Diagnostic, Weixin and Litterbox are retired from new execution.

Changing authorization-relevant behavior, side effects or output semantics requires a new reviewed contract/grant, even if the JSON schema is unchanged. A compatible deployment may change the Worker Version, but must not bypass the runtime identity check. Reserved, Unknown or otherwise indeterminate external effects must never be replayed automatically.

Bark remains a fixed-destination encrypted notification Action. Its private RPC accepts the flat Manifest fields alongside Invocation metadata. The historical `notification` envelope is accepted only for deployed Consumer compatibility; both forms use the same validation, canonical input digest, encryption and receipt handling. Mixed forms are rejected. Publish the compatible Provider before a Consumer that sends flat inputs; roll back the Consumer first if reverting to a Provider that only accepts the envelope. Email uses the native EMAIL binding with the deployment-generated sender and account-verified recipients; accepted means provider acceptance, not inbox delivery. The exact success message ID and reviewed rejection/uncertainty code support correlation with Email Activity Log. The JSON input cap is 24 KiB for Email; other Actions and output limits are unchanged. No email body preview, sender override, raw MIME, attachment or retry is part of this contract. See Spec #88 for release ordering and real-delivery acceptance; source capability does not establish deployed state. Historical Weixin D1 receipts are retained as evidence, not as dispatch permission. Do not restore retired Weixin credentials, endpoints or executable versions; do not delete historical data as part of source maintenance.

The existing manually dispatched protected release workflow owns production upgrade/recovery. Explicit Owner authorization, compatibility checks, in-flight/Unknown safety and independent live readback still apply. A merged change or passing CI is not proof of production state. See the current source and the remaining [compatibility decision](../../docs/adr/0003-compatible-action-contracts.md); dated evidence is retained in GitHub Issues and Git history.

## Email deployment configuration

Set the non-secret Repository Variable EMAIL_DOMAIN in lirtual/actions to the approved receiving domain. The protected release generates both EMAIL_SENDER and the native EMAIL binding restriction as actions@notify.<domain>; no Worker variable or Secret needs manual duplication. The notify subdomain must have Email Sending enabled first. Missing or invalid configuration blocks new production deployments before upload. The checked-in Wrangler config is a template, not a direct production deployment entry. Exact rollback checks the retained reviewed target's own bindings rather than today's Repository Variable; the existing compatibility and freeze/drain approvals remain required. Offline checks use a non-real test domain.

## Diagnosing an Action failure

Use existing receipts and logs; do not initiate a second external effect as a diagnostic probe.

1. Inspect the **published** Workflow Run with `workflow_status` / `workflow_result`. Record its Run ID, Published Version, business Step status and independent Bark Step status. `notify_bark=skipped` after a failed business step is expected, not evidence of a Bark failure.
2. Query the existing Workflow D1 database **read-only** for the same Run ID (never change records to force recovery):
   ```sql
   SELECT step_id, status, error_code FROM run_steps WHERE run_id = ? ORDER BY step_id;
   SELECT step_id, invocation_id, created_at, contract_digest, deployment_id
     FROM cloudflare_action_invocations WHERE run_id = ? ORDER BY step_id;
   ```
   If no Provider invocation exists, investigate admission, plan/grants and input checks before blaming the provider. An invocation reservation proves admission, **not** upstream acceptance; unexpected multiple reservations require stopping for investigation.
3. In Cloudflare Workers Observability, narrow the time window around `created_at`, then match `cloudflare-actions` logs by **exact `invocation_id`**. If an event is absent or sampled away, classify the root cause **Unknown**, not as no request.
4. Preserve the separation between **business outcome**, **Bark acceptance** and **device delivery**. A failed or indeterminate external effect must not be replayed or converted to success. Do not expose credentials, payloads, response bodies or secrets in diagnostics. A code change requires CI and the separate protected, Owner-approved production release and live readback; merge alone is not deployment.

Record the Run ID, Invocation ID, safely classified failure, relevant Worker/Provider versions, decision, and outstanding evidence in the owning issue. Reuse this path for other Provider Actions, following their existing safe log event names; do not add parallel status stores or monitoring solely for troubleshooting.
