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

### Document packaging and cloud delivery

The document packaging and upload helpers are used independently of Media
Download. Their callers keep their own source and authorization boundaries.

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

### Media Download (Spec #274)

Supply public HTTPS links, select the products, and choose a relative cloud
directory. The public Task accepts only:

| Input | Value |
| --- | --- |
| `urls` | One public media URL per line in the Portal (a nonempty string array). Ordinary query parameters are preserved. Do not submit signed/private links, credentials, cookies or tokens. |
| `media` | Any nonempty selection of **Video**, **Audio**, **Subtitles**; defaults to Video. On the wire use `["video","audio","subtitles"]` or a subset. |
| `path` | A directory relative to the Owner-approved `DOWNLOAD_REMOTE_PATH`; for example, `Downloads/Media`. This is an example, not a default or additional grant. |

Video keeps an available sound track; silent videos are valid. Audio keeps
the best available audio or is remuxed without re-encoding. There is no fixed
container, bitrate, channel count or output language. Subtitles alone do not
request audio/video. A URL denotes one item, not a playlist or channel.
Access restrictions are not bypassed. Query values and ordinary parameter
names are passed unchanged; only familiar credential forms and ambiguous
ASCII-escaped parameter names are rejected at admission. This does not
detect arbitrary secrets. The download environment lacks both
cloud credentials and a browser Profile; the separate uploader verifies
delivered content and does not overwrite conflicting files.

Check the signed Task output, not just the physical GitHub Run. Complete
delivery includes already-present identical files. Requested products that
could not be delivered are reported; confirmed outputs are retained when
another source or product fails. A known mixed result is `partial`; an
uncertain external write is `unknown`. Check the affected destination before
any retry. Bounded evidence does not list every file in a large batch.
Historical Plans and the separately pinned archive consumer are not migrated
by modifying this declaration. No production Plan or storage root is
created during implementation.

### Retired Tasks (Spec #265)

The six retired GitHub Task definitions no longer accept new runs from this
catalog: `web-screenshot`, `web-screenshot-file`, `feishu-export`,
`feishu-export-file`, `notion-backup` and `file-archive`. Historical runs and
already stored Notion backups are not removed by source retirement. Shared offline document conversion is retained. The independently maintained
Yitang Archive remains on its own pinned Actions revision; current Media
Download does not provide its former specialized audio conversion API.

Existing Notion archives remain recoverable without the retired Task. To
recover, use `gpg --output notion.tar --decrypt ARCHIVE.tar.gpg`, enter the
original password through GPG's prompt, then extract the TAR and read the
enclosed manifest and offline instructions. Keep the corresponding password
as long as the archive must remain recoverable. The
[pre-retirement documentation](https://github.com/lirtual/actions/blob/4ca1a3978277a8e1edd68bf879df6020fd7b4f44/README.md#notion-native-backup-spec-231)
records the former workflow and archive format; it is not a supported way to
start a new backup.

### Cloudflare Action Provider

The existing `cloudflare-actions` Worker exposes the reviewed `bark.send` and
`email.send` Actions through its private `ACTIONS` Service Binding. Its manifests, handlers,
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

### Chrome Profile ownership (Spec #1460)

After the coordinated rollout, Chrome Session is the only writer of the
existing encrypted Chrome Profile Cache. Manage profiles and log in using
Chrome's own UI. Choose Chrome's **Exit** when finished. A normal disconnected
idle return or lifetime expiry also closes Chrome before saving. Portal
cancellation is forced termination, not a save. Wait for the physical GitHub
Run's **Chrome Profile saved and verified** result before opening a new
consumer. A failed or unconfirmed save does not trigger automatic retry or
deletion of the previous cache.

Fixed Ubuntu restores the latest successful Profile at startup and works
with its own local writable copy; it never publishes that copy. Chrome still
starts on demand through the official Chrome DevTools MCP. Omit
`profile_directory` for Chrome's default choice or use `Default` / `Profile N`
to select a known native directory; Chrome's `chrome://version` page shows the
directory name in Profile Path. Existing Ubuntu Sessions keep their original
copy. If a fixed Ubuntu Session is still busy, an explicitly selected
Profile in a temporary Ubuntu Session opens another independent read-only
consumer, using an ordinary free Session slot and a unique Tailnet name.
Without a Profile selection, temporary Ubuntu behavior is unchanged.

Chrome and Ubuntu use the same Runner-installed Chrome version and existing
encrypted cache namespace and format; the independent Chrome container mounts
that browser read-only. No key or Cache Runtime Token is passed to a browser,
RCA Shell or Remote Control client. The repository Secret `SESSION_CACHE_KEY`
retains its existing purpose and is separate from Worker configuration.
A confirmed cache miss permits an empty Profile. A download, authentication or
version failure does not publish a replacement archive; ordinary Ubuntu
Shell work remains available. GitHub cache eviction can require a fresh login.

Before cutover, verify that the compatible RCA Worker normal-stop adapter is
live before synchronizing this execution workflow, that the previous Ubuntu
writers are physically finished, and that the encrypted cache is restorable.
Verify both Actions' actual dispatch pins before reopening admission. If
reverting the RCA Worker to its old helper path, first restore the prior
execution revision and drain Runners started with the new path. Source merges
do not synchronize or publish production.

### Ubuntu Session idle return (Spec #187)

The fixed Ubuntu Runner preserves the existing 30-minute idle threshold and
300-minute hard limit. Successful authenticated SSH commands refresh the idle
window even when a short command starts and ends between Hold samples. Hold
checks only the current boot's bounded SSH/PAM journal records when an automatic
idle stop is due; current SSH connections remain protected by the existing
process check. If the journal cannot be read, that idle-stop candidate is
deferred and retried on the existing check cycle.

### Ubuntu Session normal stop (Spec #155)

The Owner page keeps the existing normal Stop. On an execution revision that
stages the new helper, an authorized operator can also submit one short RCA
Shell command using a unique non-secret request ID (reuse that ID if the
command outcome is uncertain):

```sh
python3 "$RUNNER_TEMP/session-rca/normal-stop/session_idle.py" request-stop finish-work
```

The command returns immediately; `pending` is only request admission.
Hold may wait up to 30 seconds for the submitting Shell to finish. It will
then freeze and drain using the existing normal-stop path without waiting for
the 30-minute idle threshold. Busy SSH, unknown state, an expired request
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
and dedicated Neon hostname have been retired. OpenList Sessions and Cloud Download/Transfer Tasks never initialize an
empty database or reset the administrator password. They share the existing
database concurrency lock. A read-only
PostgreSQL guard with verified TLS checks expected relations, column types,
the administrator and nonempty settings.
Logs report fixed preflight reason codes and available PostgreSQL SQLSTATE
without printing connection details. Startup logs
separate database preflight, image acquisition,
container launch, local HTTP readiness and admin login verification. Local
HTTP readiness is not sufficient for signed Ready: the existing administrator
login and public Tunnel API checks remain required. No production database or
container log payload is printed.

If the persistent administrator password no longer matches
`SESSION_SERVICE_PASSWORD`, recover it explicitly using the native OpenList
CLI rather than changing the database directly. Obtain production recovery
authorization, ensure no OpenList Session or Cloud Download/Transfer Task is
active or queued, prevent concurrent starts during recovery, and verify the
existing database identity and schema first. In an isolated authorized shell,
provide the existing `OPENLIST_DATABASE_URI` and approved
`SESSION_SERVICE_PASSWORD` through the secure input mechanism, create a
private temporary directory as `RUNNER_TEMP` with an `openlist-data`
subdirectory, and generate its config with
`python3 .github/scripts/openlist-db-config.py "$RUNNER_TEMP/openlist-data/config.json"`.
Use the exact digest-pinned image in `.github/scripts/start-openlist.sh`
with that directory mounted at `/opt/openlist/data`, passing the password to
the container as `OPENLIST_ADMIN_PASSWORD`. Run the container's native
`./openlist admin set "$OPENLIST_ADMIN_PASSWORD"` command (suppress its
output; do not print or place credentials in command history). Remove the
temporary config and credentials when finished, then verify normal Session
startup and administrator login. This is a manual recovery procedure, not a
normal startup mode.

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

The reusable R2 helpers in `.github/scripts/file_handoff.py` keep single-file
exchange available for future approved Tasks without an independent archive
Action. The reference is `file_key`, `size_bytes` and `sha256`, not a
credential or signed URL. Conditional upload prevents replacement; downloads
check size and hash. The 512 MiB per-file boundary, private Standard bucket
and native lifecycle are unchanged. Upload and read identities remain
separate; no production resource is provisioned or retired by source changes.
