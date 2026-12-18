# Actions

Source-maintained GitHub Actions and Cloudflare Actions for Workflow MCP.

The repository contains the GitHub-hosted Tasks and temporary Sessions in
`.github/`, and the Cloudflare Action Provider in `apps/actions-worker/`.
Workflow MCP remains the authority for the public Action Contract, discovery,
validation, authorization and orchestration. The Provider owns its native
declarations and execution behavior.

The Cloudflare Worker keeps its existing runtime service name,
`cloudflare-actions`. Provider manifests identify this repository as
`lirtual/actions`; the production identity changes only through the coordinated
Provider/Consumer release. Renaming the source repository does not itself deploy the Worker.

Runtime behavior is defined by the workflows and tests. Production execution and authorization are managed separately.

### GitHub Agent Task (Spec #1392)

The public Workflow Action github.agent runs a read-only Pi Coding Agent task
on a disposable GitHub-hosted Ubuntu Runner. Invoke it through the existing
reviewed action.run path with a task description. It uses the pinned
@earendil-works/pi-coding-agent package, the openai-codex ChatGPT
subscription provider and the model/reasoning level selected by the execution
repository variables `PI_MODEL` and `PI_THINKING`. To use GPT-6 Luna
with high reasoning, configure `PI_MODEL=gpt-6-luna` and `PI_THINKING=high`
on the actual executor repository `autoactions/actions`. Both are required: if the
model is unavailable or the requested thinking level is not applied, the Task
fails explicitly without switching models or lowering reasoning. The provider
and billing path stay fixed; there is no API-key fallback.

The initial Codex OAuth credential is supplied once through the
repository Secret `PI_AUTH_JSON`. Use only the `openai-codex` object from
Pi's local `~/.pi/agent/auth.json` (for example,
`jq -c '."openai-codex"' ~/.pi/agent/auth.json`) and submit it through Secure
Input; never paste it into chat, a commit or a workflow log. The workflow uses
this bootstrap secret on first login, or after an explicit rejection of an old
cached refresh token when the Secret contains a different token. It
does not print a device code to the public Actions log.

Later runs restore the latest encrypted OAuth state, including rotated refresh
tokens. The Agent runs under a separate unprivileged account and the checked-out
workspace is read-only. Credentials stay in memory while the Agent runs; only
workspace-bound `read`, `grep` and `ls` tools plus a constrained Bash
interface are enabled. The Bash interface executes only single `cat` reads
of resolved workspace paths and selected `git status/diff/log/show/rev-parse`
queries directly, without invoking a shell interpreter. Environment
assignments, redirects, pipelines, unlisted executables and external network
tools are rejected. The Agent's model
context and Shell subprocesses receive no GitHub token, OIDC token, bootstrap
credential or cache key. The isolated runtime receives the cache key and
bootstrap credential through a one-time stdin pipe, then clears the input
buffers and keeps only the in-memory credential needed for the request.

The Agent has no repository write permission, Skills or MCP connectors.
OAuth state is encrypted with AES-256-GCM and HKDF-SHA256 using the existing
SESSION_CACHE_KEY. Only ciphertext is stored
in GitHub Actions Cache; no plaintext auth file or Artifact is created.
The workflow token uses only `contents: read` and `id-token: write`; it has no
repository or Actions write permission. Each Run that verifies the current
OAuth credential saves a new immutable cache entry, even if the requested
analysis itself fails. The Task is serialized to avoid concurrent
use of a rotating refresh token. GitHub removes inactive Actions caches after
seven days, so after a longer idle period a stale bootstrap token may need to
be renewed once through Secure Input. If cache persistence cannot be confirmed,
the signed Task result is reported as unknown rather than success.

The Task returns a bounded structured result with succeeded, failed or unknown
status, stage, summary and recovery condition. This does not replace or alter
the physical GitHub Run status. It does not publish a Workflow Plan or grant
repository write access.

### Reusable media and artifact helpers (Spec #200)

The Actions repository now contains local Session helpers for media download,
anonymous web screenshots, compact Markdown packaging, and Koofr upload with
content verification. `media_download.py prepare` and
`web_screenshot.py prepare` install their pinned tool only when explicitly requested; ordinary
Session startup does not install them. The media command accepts a source URL
from stdin (`-`) so signed query strings need not appear in shell history or
process arguments. Its receipt records only a source identity hash and verified
file hashes.

`markdown_package.py` packages an already-exported Markdown document and only
its referenced local images as deterministic `archive.zip`, with
`structure/meta.json` containing the source URL and title. The generic
`feishu_export.exporter.export_document(page, source_url, output_dir)` consumes
an already-managed Playwright page for native Feishu document/Wiki sources,
converts supported blocks to Markdown, and saves referenced images, boards,
and diagrams locally before packaging. It does not start a browser or manage
login. It emits no HTML/PDF, attachments, or Sheet exports. Signed `fs-doc`
payloads can be passed to `exporter.export_signed_payload` with already-fetched
image and board bytes; that data-only path converts and packages them without
login or network access. The private Skill still owns signed-source fetching,
authentication, and media retrieval. Query strings are omitted from archive
source metadata. Native Feishu export rejects incomplete pagination or a
missing referenced body block as `DOCUMENT_INCOMPLETE` without creating a ZIP.
A timeout while fetching the document structure is reported separately as
`DOCUMENT_STRUCTURE_TIMEOUT`; navigation and access errors are unchanged.
`artifact_upload.py` uses the existing Session
rclone configuration; identical remote content is skipped, different content
is a conflict, and every new upload is read back and checked. For Koofr, the
shared helper uses the native create-only endpoint (no overwrite or autorename)
to prevent competing creators from replacing the winner. Existing rclone
configuration, directory creation, listing and readback are reused. The
on-demand uploader needs cryptography for rclone password de-obscuring (already
a private archive dependency). Unsupported remote backends are rejected.

Feishu raster asset verification uses Pillow (already a private archive dependency); install it only when exporting documents.

The public Tasks `media-download`, `feishu-export` and
`web-screenshot` reuse these helpers after signed Claim. They accept public
HTTPS sources without query strings or credentials and a relative destination
directory under the existing Owner-approved `DOWNLOAD_REMOTE_PATH`. Media
selects video or normalized Opus audio and optional subtitles; screenshots
select full-page or viewport. Feishu accepts anonymous native documents/Wikis.
The source container uses the shared artifact Task network isolation, no personal
Profile or cloud credentials; the separate uploader verifies its output with
the existing rclone store. No GitHub Artifact contains source content.
Keep destination directories separate from legacy or external clients that may
overwrite files; native create-only protection applies to these three Tasks and
the shared Session helper, not to arbitrary external writers. These Tasks require actual
execution-repository acceptance before production exposure.


The three Tasks return a signed structured business report separately from
the physical GitHub Run status, following the existing Cloud Transfer report
semantics. Status is `succeeded`, `failed` or `unknown`; outcome is `uploaded`,
`partial`, `failed` or `unknown`. The report records new uploads,
identical existing files, a bounded
list of verified filenames, the failed or uncertain file, a safe reason code
and the recovery condition. Upload stops at the first failure or unknown
result; reconcile an unknown destination before retrying. Workflow exposes
this report only when a Published Plan explicitly selects the Task output.
Changing the declared output schema changes the reviewed Action contract. The report does not replace the physical Run
status or authorize downstream Workflow steps; both are evaluated separately.

### Notion native backup (Spec #231)

`notion-backup` is an Owner-configured GitHub Task, not a browser Session or
a GitHub schedule. It claims the approved physical Run before restoring the
fixed Ubuntu Chrome Cache. It restores the exact existing authenticated Cache
into its own private, disposable Profile and never saves or overwrites Cache
entries. The fixed Ubuntu Session remains the login and Cache-save authority.
The independent Chrome Session contract is unchanged. A missing, incompatible
or unauthenticated Profile fails the backup; use the normal fixed Ubuntu
browser login and verified normal close to repair it.

The Task has no public destination, URL, credential or Profile parameters.
After the coordinated #1431 cutover, configure `VAR_NOTION_BACKUP_CONFIG` as a Variable on the Workflow Worker:
```json
{
  "roots": {
    "Wiki": "https://app.notion.com/p/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "Records": "https://app.notion.com/p/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb?v=cccccccccccccccccccccccccccccccc"
  },
  "destination": "Storage:Backups/Notion"
}
```
Use a stable archive name for each Notion page or complete database view link.
The Task derives page and view identities from the links; do not configure
view names or nested database IDs. The first real export is independently
compared with its online source. Routine backups check the configured root,
exported database rows, internal references and attachments; they cannot
guarantee detection of a silently omitted, unreferenced nested database.
The current owner-specific configuration is not part of this repository.
The supported native export UI currently uses
Chinese labels. Unknown menu or export settings fail rather than exporting
a different format or view. No private Notion export endpoint or API token
is used.

Set `SECRET_NOTION_BACKUP_PASSWORD` as a Secret on the Workflow Worker to a strong independently
retained recovery password. Reuse `SESSION_BROWSER_CACHE_KEY` and the existing Repository Secret `RCLONE_CONFIG` (shared by other consumers, retained in GitHub). The Task reads its reviewed configuration once after Claim, uses a private temporary file, and cleans it up after execution. The Action declaration changes its reviewed digest: the compatible Worker and valid configuration must be ready before coordinating Actions main and republishing the approved Plan. Retain the existing production configuration until the cutover is verified and retirement authorized. The browser receives neither the
backup password nor rclone credentials. After Chrome closes, the original
native ZIPs, manifest and offline reading instructions are packaged as a
standard TAR and encrypted using GPG symmetric AES256. Decrypt and compare
the TAR SHA-256 before upload. The manifest preserves database columns,
page IDs, counts and archive hashes, not the complete native Schema,
views or editing history. Independently recover by running
`gpg --output notion.tar --decrypt ARCHIVE.tar.gpg` and extracting the TAR;
enter the password through GPG's prompt. Retain old passwords until the
corresponding backups are retired.

The Task verifies ZIP structure and local references, uses the existing
create-only Koofr upload and downloads the ciphertext to compare SHA-256.
Automatic archive names contain the UTC creation time, Run identity and
ciphertext MD5; remote content must match the fingerprint before it counts
toward retention. After confirming the new archive and the newest two valid
automatic archives, remove only older valid automatic archives. Never prune
manual archives or unmatched objects. Uncertain upload or deletion is
reconciled against actual remote state; do not blindly rerun an uncertain
effect. The signed result distinguishes verified backup bytes from incomplete
retention. A historical automatic archive with a mismatched checksum is kept,
excluded from the valid count and reported as a retention failure even when
the new backup is verified. Do not rerun the backup merely for that warning.
No external verification marker is needed.

Before enabling the weekly Workflow schedule, verify the newly saved Profile
on an independent Runner, complete a real export and compare its scope to the
online source, decrypt an uploaded archive using the Owner's independently
held password, and verify that the fixed Session login remains usable.
Do not treat source CI as that acceptance. If the cache or authentication
expires, repair through the existing normal Session login and save path.

### Cloudflare Action Provider

The existing `cloudflare-actions` Worker exposes the reviewed Bark and Email
Actions through its private `ACTIONS` Service Binding. Its manifests, handlers,
Wrangler configuration and compatibility notes live under `apps/actions-worker/`.

Run the Provider's offline checks from the repository root:

```sh
pnpm install --frozen-lockfile
pnpm run check
```

The Provider's protected manual release remains in
`.github/workflows/release-actions.yml`; merging source or passing CI does not
publish it.

Repository map and ownership boundaries are in [CONTEXT-MAP.md](CONTEXT-MAP.md).

Ubuntu and Windows Sessions use the immutable Release Agent by default. The
explicit `session_agent=rust-candidate` choice is for authorized acceptance,
builds the platform-specific Rust Candidate from a reviewed commit pin, and
starts it as the sole Session Agent. Candidate mode requires its exact GitHub
Action contract to be approved in the published Workflow before it can run.

The immutable Latest metadata lookup uses the job-scoped read-only GitHub
token; the token is not passed to the downloaded Agent or asset download.

Signed Ready confirms private SSH (and Windows RDP), not RCA connectivity.
If the optional RCA bootstrap fails, the Session remains available over SSH/RDP;
inspect the bootstrap step's `phase` and safe `reason` code (including HTTP
status/rate limit and Release validation failures). It does not print raw
exceptions, URLs, response bodies or credentials.

### Ubuntu Browser Profile (Spec #1119)

Fixed Ubuntu alone restores and saves the existing encrypted Chrome Profile.
Ordinary development does not start a browser or download the GUI image.
The official Chrome DevTools MCP starts headless host Chrome on demand.
For human interaction, RCA closes the host browser normally before starting
a temporary Chrome container using the same Profile and host Chrome version.
Its GUI uses the shared Clerk-protected temporary link. RCA blocks new browser
calls until ingress and container cleanup and a clean Profile close are confirmed.
Manual ingress bounds cloudflared request drain to 2s within RCA's dedicated
5s normal stop grace; other Session tunnels retain their existing behavior.
Afterward rediscover MCP; the old browser instance and page IDs are not retained.
Normal stop freezes GUI, RCA and SSH admissions and confirms the browser's
clean close before saving encrypted Cache. Forced termination, invalid restore
or failed save preserves the previous successful snapshot.
Independent Chrome Session always uses a disposable /config, never the Ubuntu
Profile. It can coexist with Ubuntu and occupies one of the existing four slots.

The fixed Ubuntu Profile Cache and Pi Agent encrypted OAuth cache use the repository
Secret `SESSION_CACHE_KEY` as their encryption master key. Ubuntu, Notion Backup and
Pi Agent receive this same Runner-level key under their existing runtime variable
names. It is separate from each Worker’s Cloudflare runtime configuration.
The encrypted Profile format derives a browser-specific AES-256-GCM key with
HKDF-SHA256. New `aead2` entries are restored first, with `aead1` entries as a
read-and-migrate fallback after a verified normal close. Missing or invalid
key inputs disable only the Cache, and the Session can still start.

### Ubuntu Session idle return (Spec #187)

The fixed Ubuntu Runner preserves the existing 30-minute idle threshold and
300-minute hard limit. Successful authenticated SSH commands refresh the idle
window even when a short command starts and ends between Hold samples. Hold
checks only the current boot's bounded SSH/PAM journal records when an automatic
idle stop is due; current SSH connections remain protected by the existing
process check. If the journal cannot be read, that idle-stop candidate is
deferred and retried on the existing check cycle.

### Ubuntu Session normal stop (Spec #155)

When authorized to end a fixed Ubuntu Session, submit one short RCA Shell
command using a unique non-secret request ID (reuse that ID if the command
outcome is uncertain):

```sh
python3 "$RUNNER_TEMP/session-rca/browser-gui-tools/session_idle.py" request-stop finish-work
```

The command returns immediately; `pending` is only request admission.
Hold may wait up to 30 seconds for the submitting Shell to finish. It will
then reuse the normal freeze, drain and Cache-save path without waiting for
the 30-minute idle threshold. Busy SSH/GUI, unknown state, an expired request
or unconfirmed freeze blocks normal stop; no delayed retry is scheduled.
A new explicit request needs a new ID. During a still-running Session,
`stop-status finish-work` reads the same local receipt; avoid repeatedly
starting Shells while the stop is settling. Use the GitHub Hold/Cache steps
and Workflow physical terminal state to confirm actual completion.
`stopping` confirms the normal-stop fence, not a saved Cache or released slot.
An unconfirmed local receipt write is reported in Hold's log.
The hard lifetime and existing explicit cancellation path are unchanged.

### Chrome startup

After the signed Claim, Chrome downloads its pinned Docker image and verified
cloudflared binary concurrently. The GUI
waits for the image; the Clerk-gated Tunnel waits for the
binary and local GUI, then Ready still requires the HTTPS access check.
Startup logs report download, verification, observed connection registration
and HTTPS readiness timing
without printing the locator or email. Preparation failure prevents Ready;
there is no background prewarming between Sessions.

### code-server and independent Chrome web authentication (Spec #1172)

Code-server and independent Chrome now share a loopback Nginx authentication
gateway through the service-specific Named Tunnel. Both backends remain loopback-only.
The canonical Clerk Owner page and one-time server-side PKCE redemption bind
the browser session to the exact signed Ready origin, physical Attempt and
frozen duration. There is no new long-lived key or credential passed to the
browser or editor. Anonymous HTTP receives the login route; anonymous unsafe
requests and WebSocket upgrades are denied. The gate lifetime is bounded by
the original job deadline and the verified admission deadline. Startup or
authorization failure never falls back to public access. Signed Ready rechecks
the actual backend, local gate, owned Tunnel process and current-instance public HTTPS login
route after optional CLI preparation. A browser with an outstanding challenge
can retry without extending its expiry or allocating another slot; excess
new challenges receive a bounded retry hint. Cleanup confirms the owned Nginx
process group even after supervisor failure and retains an unconfirmed receipt.

Each Web Session receives its own connector credential and fixed origin from Workflow via the existing OIDC Claim. The connector uses a private token file, removed during Job cleanup; the account management credential never enters this repository. OpenList proves its current instance with a unique public read correlated to its native container access log (no login token). The Ubuntu GUI uses the parent-private credential; an unavailable GUI does not prevent SSH or RCA.

Compatible Workflow and RCA Workers are required before executor synchronization; source merge alone is not production authorization.
The fixed Ubuntu on-demand browser uses the same Clerk gate with a live RCA-owned GUI generation and the original parent Session deadline. The immutable stable Latest RCA Agent must contain the fixed-origin support before synchronizing the executor; verify its exact source and five-platform Release through the existing Agent publication workflow. The default Ubuntu Session still selects stable Latest. Deploy compatible Workflow and RCA Workers and configure the Named Tunnels before executor synchronization. Verify actual Open/Ready/Close/reopen, same origin with new GUI generation, Clerk authentication and independent SSH after the cutover. Existing staged OTP sessions are unchanged; retire the actual OWNER_EMAIL variable only after all consumers pass production acceptance.

### Ubuntu and Windows startup

Optional CLI installation runs on the same disposable Runner alongside independent
startup steps. Ubuntu overlaps Cache restore and Tailnet enrollment; Windows
overlaps Tailnet enrollment. Both wait for the bounded optional install before
loading any CLI Secret as required by Spec #93. Known optional failures do not
prevent authentication or Ready; an unknown installer state skips credential
activation, preserving SSH/RDP readiness. The installer receives no CLI credentials.
Local Session setup does not treat `GITHUB_REPOSITORY` as an authorization check;
the Workflow Worker validates the signed OIDC identity and physical Attempt before
granting Session access.
Ubuntu retains Chinese fonts and local Profile restore while its own managed
Chrome remains supported.

### Session and artifact Task rclone (Spec #162)

Ubuntu SSH, Windows SSH/RDP PowerShell and the code-server integrated Bash
terminal provide optional pinned rclone v1.75.2. No automatic mount or service
is started. Both the official platform archives and their extracted executables are
SHA-256 verified before installation in the Session-owned tool directory.
A matching executable can be reused without a download; activation and
terminal exposure require the pinned executable digest. Preparation overlaps other
startup work within the existing budgets; failure does not prevent Ready.
Only the authorized post-Claim activation/execution steps reference repository
Secret `RCLONE_CONFIG` (raw multiline content). The Owner provisions a valid
rclone config in the actual executor, retaining the configured artifact remote
name and destination compatibility. `DOWNLOAD_REMOTE_PATH` is a repository
Variable. The former Environment Secret `DOWNLOAD_RCLONE_CONFIG` was retired
by the Owner after the successful Download E2E; it is no longer consumed.
Interactive shells receive only a private config-file path; Session cleanup
removes the private config directory, including temporary files and token-refresh
backups.
Artifact Tasks retain their isolated uploader-only mount and remote/path controls.
Cloud permissions are enforced by the provider, not by a client-side directory
ACL; reusing the credential does not establish read-only access. Chrome and
OpenList are unchanged. Actual provider permission and Ready timing acceptance
require separate evidence and authorization.

### OpenList startup

The one-time new-database initialization has completed; its explicit init mode
and dedicated Neon hostname have been retired. Ordinary OpenList Sessions
and explicit `RESET_OPENLIST_ADMIN` recovery never initialize an empty
database. Both share the existing database concurrency lock. A read-only
PostgreSQL guard with verified TLS checks expected relations, column types,
the administrator and nonempty settings.
Logs report fixed preflight reason codes and available PostgreSQL SQLSTATE
without printing connection details. Startup logs
separate database preflight, image acquisition,
container launch, local HTTP readiness and admin login verification. Local
HTTP readiness is not sufficient for signed Ready: the existing administrator
login and public Tunnel API checks remain required. No production database or
container log payload is printed.

### Cloud Download and Cloud Transfer Tasks (Spec #227)

Cloud Download accepts required `urls` (one download link per line in the
Portal) and `path` (existing destination directory), and `tool`
(default aria2; choices aria2, PikPak and 115 Open). GitHub dispatch carries
the string array as JSON. Both Tasks declare virtual path examples in
`WORKFLOW_ACTION_INPUT_RULES` for empty-field placeholders only; these are
not defaults or real storage names. aria2 retains verified delivery and attempt-owned
staging cleanup. PikPak and 115 Open submit directly to a matching native
storage, return after bounded confirmation of remote acceptance, and
do not wait for completion, stage, copy, or remove provider files. A local
task ID, running state or progress alone is not acceptance. The fixed
OpenList 4.2.6 API exposes phase-specific 115 Open statuses but only
arbitrary PikPak messages, not the PikPak phase. Until reliable PikPak
acceptance evidence is available, an ambiguous in-progress task is
reported as unknown; the bounded execution ends and asks the user to
check the original task in the provider UI, rather than retrying or
waiting for an upstream change; a succeeded native task observed within the same
budget is positive evidence. Submission and confirmation share a
60-second budget; requests use the remaining time and undispatched links
are counted separately from uncertain submissions. No unconfirmed
submission is retried. A submitted result does not mean download completed. An unconfirmed or
failed operation retains its nonzero exit status. Both Tasks declare
closed structured outputs using their existing signed receipt, including
actual outcome, counts and a human-readable summary. Absent identifiers
are omitted rather than represented by null.

Cloud Transfer independently accepts an existing file or directory
(`source`), existing destination directory (`path`), and `operation`
(copy by default, or move). It retains the selected name, hierarchy and
empty directories. Identical files are reused; different same-name files
are not overwritten. Before any removal, Move verifies all selected
source and destination file contents and confirms the selected tree and
destination directories. It revalidates each file immediately before
removing it, using a fresh parent listing and comparable native digest
or a new content hash when no such digest exists. Equal sizes and
timestamps alone never authorize removal. Ambiguous deletion, changed
source or nonempty source directory
stops further removal. Move rejects overlapping paths, mount roots and
unresolved storage aliases. The supported cross-provider identity evidence
covers native PikPak/115 Open and Koofr's HTTPS WebDAV endpoint; it does
not infer account identity from a mount name. Other drivers are not
automatically assumed safe for deletion.

Both Tasks use the same pinned OpenList runtime, signed Claim/receipt,
database concurrency group and file delivery implementation. Only aria2
starts the integrated aria2 daemon. Private paths and URLs are read from
the GitHub dispatch event rather than echoed in step environments.
No production synchronization, Published Plan changes or real provider
verification is implied by source CI. Preserve historical Run evidence.

Windows additionally restores an exact, Node-version-scoped cf CLI cache into a
staging directory before the existing parallel installer. The installed file
content digest is pinned in source, independently reproduced on fresh Runners
([experiment](https://github.com/lirtual/actions/actions/runs/47027889109)).
Only a matching tree is moved into the CLI prefix, then its version is verified.
Cache misses, invalid content, dependency drift or unsupported hosts retain the
existing cold install. Only a matching npm prefix is saved, before credential
activation; no auth directory, HOME, or secrets enter the cache. When changing
cf, remeasure and update the digest from trusted clean installs if still useful.

Tunnel failure diagnostics use the same safe categories in production and CI.

### Shared GitHub Runner protocol

Task and Session workflows use `github_action.py` for signed Claim;
Tasks that publish a structured receipt also use it for Result.
Result submission retries only transient transport/5xx failures with the exact
same signed receipt. The Worker acknowledges identical Attempt replays and
rejects conflicts; exhausted retries remain unconfirmed and never replay the Task.
`session_action.py` owns Session start, Ready, Tunnel and bounded hold.
The shared module has no Session runtime dependency. The independent
`verify-action.yml` still tests the signed protocol without a checkout.
These changes preserve the existing Workflow MCP wire contract.

### CI validation stages (Specs #1152 and mcp-workers#1163)

PRs retain static, protocol and deterministic Tunnel behavior checks. Routine CI does not allocate or connect a public Tunnel; public reachability and authentication are verified through actual Session acceptance. The existing isolated loopback integration checks remain in place. Every main push in the maintenance and actual executor repositories runs the existing real Linux services, OpenList/PostgreSQL, download network isolation and Windows smoke checks. A maintenance-repository receipt cannot substitute for successful CI of the exact main SHA in the actual executor. Add targeted pre-merge verification when platform-specific risk warrants it. No CI run grants production dispatch or repository synchronization authority.

Session Ready reports the same immutable Runner hold deadline (epoch milliseconds) for Ubuntu, Windows, Chrome, Code Server and OpenList. This field is for Portal display only; idle/normal Stop and physical termination still govern the lifecycle. Deploy the compatible Workflow Worker before activating this callback change.


### Temporary file handoff (Spec #1401)

The existing `web-screenshot` and `feishu-export` Tasks retain their direct
Koofr delivery contracts and single-Runner execution. Use
`github.web-screenshot-file` or `github.feishu-export-file` when the produced
file must be consumed by a separate Task. Both reuse the existing isolated
source implementation; the trusted host uploads the single file to private
R2 after the source container exits. The signed result adds `file_key`,
`size_bytes` and `sha256`. No credentials or signed URLs are outputs.

`github.file-archive` maps those three fields from a successful dependency
Step and accepts a relative `destination_dir` under the existing approved
Koofr base. It retrieves the immutable object, checks length and SHA-256,
and reuses the existing create-only verified archive uploader. It does not
reproduce the upstream file when missing, expired or inaccessible. Example
consumer inputs (with the producer in `needs`):

```yaml
file_key: {ref: steps.produce.output.file_key}
size_bytes: {ref: steps.produce.output.size_bytes}
sha256: {ref: steps.produce.output.sha256}
destination_dir: reports
```

Initial implementation supports single files up to 512 MiB, using the
dedicated private Standard bucket `mcp-workers-workflow-files`. The reviewed
Workflow Worker provides native Variable `VAR_R2_ENDPOINT` and the corresponding Secrets `SECRET_R2_UPLOAD_ACCESS_KEY_ID` /
`SECRET_R2_UPLOAD_SECRET_ACCESS_KEY` or `SECRET_R2_READ_ACCESS_KEY_ID` /
`SECRET_R2_READ_SECRET_ACCESS_KEY`. Tasks declare only the corresponding logical names in the `variables` and `secrets` arrays of `WORKFLOW_ACTION_CONFIGURATION`. These are proposed bucket-scoped credentials,
not provisioned by source or CI. Producers need object read/write access;
the consumer needs only read. Existing Koofr credentials remain unchanged.
Configure native Lifecycle only after retention and recovery are verified.
Actual production provisioning, authorization, and end-to-end acceptance
remain separately controlled by #1401.
