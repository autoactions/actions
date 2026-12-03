# GitHub Actions

Personal GitHub-hosted Tasks and temporary Sessions for Workflow MCP.

Runtime behavior is defined by the workflows and tests. Production execution and authorization are managed separately.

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

### Shared Browser Profile (Spec #1119)

Chrome Session defaults to an independent browser using its original pinned
image and disposable /config. It does not read or write the shared Cache
and may run concurrently with Ubuntu. Choose profile_mode=shared for
human-Agent collaboration. Currently Ubuntu (Agent) and shared Chrome
(human) alternate exclusive access to the encrypted Shared Browser Profile
using the existing Runner Chrome, Cache namespace and key. Ordinary Chrome and shared
Chrome can coexist: the latter uses the generic global shared Session
singleton, currently consumed only by Chrome. All Sessions still share the
same four physical slots.
A newer or unrecognized cached Profile is not opened by an older browser;
an unsuccessful restore must not replace the previous snapshot.

In shared Chrome's existing desktop menu, **Save and end Session** requests normal
completion. Closing and reopening a browser window does not end the Session.
Wait for the physical Run (including Cache save) to finish before starting
Ubuntu. The existing cancellation path is emergency termination, not a
guarantee of a new snapshot. Cache misses and failed saves do not guarantee
login persistence. No extra tunnel, persistent service or key is introduced.

### Chrome startup

After the signed Claim, Chrome downloads its pinned Docker image and verified
cloudflared binary concurrently with any encrypted Profile restore. The GUI
waits for the image and Profile; the existing protected Tunnel waits for the
binary and local GUI, then Ready still requires the HTTPS access check.
Startup logs report download, verification, locator, observed connection registration
and HTTPS readiness timing
without printing the locator or email. Preparation failure prevents Ready;
there is no background prewarming between Sessions.

### Ubuntu and Windows startup

Optional CLI installation runs on the same disposable Runner alongside independent
startup steps. Ubuntu overlaps Cache restore and Tailnet enrollment; Windows
overlaps Tailnet enrollment. Both wait for the bounded optional install before
loading any CLI Secret as required by Spec #93. Known optional failures do not
prevent authentication or Ready; an unknown installer state skips credential
activation, preserving SSH/RDP readiness. The installer receives no CLI credentials.
Ubuntu retains Chinese fonts and local Profile restore while its own managed
Chrome remains supported.

### OpenList startup

The read-only schema guard retains two separate verified TLS queries after a
production preflight failure. Logs distinguish fixed preflight reason codes and
MySQL numeric error codes without printing connection details. Startup logs
separate database preflight, image acquisition,
container launch, local HTTP readiness and admin login verification. Local
HTTP readiness is not sufficient for signed Ready: the existing administrator
login and public Tunnel API checks remain required. No production database or
container log payload is printed.

Windows additionally restores an exact, Node-version-scoped cf CLI cache into a
staging directory before the existing parallel installer. The installed file
content digest is pinned in source, independently reproduced on fresh Runners
([experiment](https://github.com/lirtual/github-actions/actions/runs/47027889109)).
Only a matching tree is moved into the CLI prefix, then its version is verified.
Cache misses, invalid content, dependency drift or unsupported hosts retain the
existing cold install. Only a matching npm prefix is saved, before credential
activation; no auth directory, HOME, or secrets enter the cache. When changing
cf, remeasure and update the digest from trusted clean installs if still useful.

Tunnel failure diagnostics use the same safe categories in production and CI.
