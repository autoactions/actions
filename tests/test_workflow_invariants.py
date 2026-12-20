"""Regression checks for immutable Session execution. Actionlint validates YAML separately."""
import ast
from pathlib import Path
import textwrap
import re
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ("ubuntu", "windows", "chrome", "code-server", "openlist")

class SessionWorkflowInvariants(unittest.TestCase):
    def test_provider_coordination_uses_current_repository_context(self):
        source = (ROOT / ".github/workflows/provider-ci.yml").read_text()
        self.assertIn("CURRENT_REPOSITORY: ${{ github.repository }}", source)
        self.assertIn('"$HEAD_REPOSITORY" == "$CURRENT_REPOSITORY"', source)
        self.assertNotIn('"$HEAD_REPOSITORY" == lirtual/actions', source)

    def test_verify_action_inline_python_is_syntactically_valid(self):
        # Actionlint checks YAML, but not Python embedded in bash heredocs.
        source = (ROOT / ".github/workflows/verify-action.yml").read_text()
        blocks = re.findall(r"(?ms)^          python3 - <<'PY'\n(.*?)^          PY$", source)
        self.assertEqual(len(blocks), 2)
        for index, body in enumerate(blocks, start=1):
            with self.subTest(inline_python=index):
                ast.parse(textwrap.dedent(body), filename=f"verify-action-step-{index}")

    def test_public_session_action_names_are_lowercase_and_match_paths(self):
        self.assertFalse((ROOT / ".github/workflows/linux.yml").exists())
        self.assertFalse((ROOT / ".github/scripts/linux-ssh.sh").exists())
        for name in WORKFLOWS:
            with self.subTest(workflow=name):
                text = (ROOT / ".github/workflows" / (name + ".yml")).read_text()
                self.assertEqual(text.splitlines()[0], "name: " + name)

    def test_every_session_checks_out_exact_run_sha(self):
        for name in WORKFLOWS:
            with self.subTest(workflow=name):
                yml = (ROOT / ".github/workflows" / (name + ".yml")).read_text()
                self.assertIn("ref: ${{ github.sha }}", yml)
                self.assertIn("persist-credentials: false", yml)
                if name in ("ubuntu", "windows"):
                    self.assertIn("hostname: ${{ env.SESSION_TAILSCALE_HOSTNAME }}", yml)
                    self.assertIn("session_mode:", yml)
                    self.assertIn("type: choice", yml)
                    self.assertIn("- temporary", yml)
                    self.assertIn("- fixed", yml)
                    self.assertIn("default: fixed", yml)
                    self.assertIn(f"runs-on: {name}-latest", yml)
                    self.assertIn("verify-tailnet-name.py", yml)
                    self.assertIn("SESSION_TAILSCALE_HOSTNAME:", yml)
                else:
                    self.assertNotIn("tailscale/github-action@", yml)
                self.assertIn("timeout-minutes: 360", yml)
                self.assertIn("Capture job lifetime before checkout", yml)
                self.assertLess(yml.index("Capture job lifetime before checkout"),
                                yml.index("Checkout pinned dispatched revision"))
                if name in ("ubuntu", "windows"):
                    self.assertIn("oauth-client-id: ${{ vars.TS_OAUTH_CLIENT_ID }}", yml)
                    self.assertIn("audience: ${{ format('api.tailscale.com/{0}', vars.TS_OAUTH_CLIENT_ID) }}", yml)
                self.assertNotIn("secrets.TS_OAUTH_CLIENT_ID", yml)
                self.assertNotIn("vars.TS_AUDIENCE", yml)

                self.assertIn("WORKFLOW_ACTION_TYPE: session", yml)
                self.assertIn("github_action.py claim", yml)
                self.assertIn("session_action.py ready", yml)
                self.assertIn("session_action.py hold", yml)
                self.assertEqual(len(re.findall(r"(?m)^  session:$", yml)), 1)

    def test_shared_claim_url_uses_repository_variable(self):
        # Session Claim and Ready share the job environment; Tasks use
        # step-local bindings, including the verifier's signed result.
        value = "${{ vars.WORKFLOW_ACTION_CLAIM_URL }}"
        for name in WORKFLOWS:
            with self.subTest(workflow=name):
                source = (ROOT / ".github/workflows" / (name + ".yml")).read_text()
                job_env = source.split("    steps:\n", 1)[0]
                self.assertIn("      WORKFLOW_ACTION_CLAIM_URL: " + value,
                              job_env.splitlines())

        for name, step_name, key in (
            ("cloud-download", "Claim approved physical GitHub Task before any privileged action",
             "WORKFLOW_ACTION_CLAIM_URL"),
            ("verify-action", "Claim approved physical Run before any task work", "CLAIM_URL"),
            ("verify-action", "Submit small signed Task result after successful work", "CLAIM_URL"),
        ):
            with self.subTest(workflow=name, step=step_name):
                source = (ROOT / ".github/workflows" / (name + ".yml")).read_text()
                step = next(part for part in source.split("      - name: ")
                            if part.startswith(step_name + "\n"))
                self.assertIn("          " + key + ": " + value, step.splitlines())

    def test_duration_mode_opt_in_and_hard_bounded_default(self):
        for name in WORKFLOWS:
            with self.subTest(name=name):
                yml = (ROOT / ".github/workflows" / (name + ".yml")).read_text()
                self.assertIn("      duration_mode:", yml)
                self.assertIn("          - repository", yml)
                self.assertIn("        default: explicit", yml)
                self.assertIn("        default: 300", yml)
                self.assertIn("vars.SESSION_DURATION_MINUTES || '300'", yml)
                self.assertIn("inputs.duration_mode == 'repository'", yml)
                self.assertIn("timeout-minutes: 360", yml)

    def test_rust_session_candidate_is_explicit_opt_in_and_release_default(self):
        ubuntu = (ROOT / ".github/workflows/ubuntu.yml").read_text()
        self.assertIn("      session_agent:", ubuntu)
        self.assertIn("          - release\n          - rust-candidate", ubuntu)
        self.assertIn("        default: release", ubuntu)
        self.assertIn("        description: Session RCA implementation (candidate is for authorized acceptance only)", ubuntu)
        self.assertIn("timeout-minutes: 5", ubuntu[ubuntu.index("Start optional reviewed Session RCA"):])
        self.assertIn("SESSION_RCA_AGENT: ${{ inputs.session_agent || 'release' }}", ubuntu)
        self.assertIn("CANDIDATE_COMMIT = \"f968f1788d4d512407559dc1a046bcd748d16640\"",
                      (ROOT / ".github/scripts/session_rca.py").read_text())
        windows = (ROOT / ".github/workflows/windows.yml").read_text()
        self.assertIn("      session_agent:", windows)
        self.assertIn("          - release\n          - rust-candidate", windows)
        self.assertIn("        default: release", windows)
        self.assertIn("SESSION_RCA_AGENT: ${{ inputs.session_agent || 'release' }}", windows)
        self.assertIn("continue-on-error: ${{ inputs.session_agent != 'rust-candidate' }}", windows)
        self.assertIn("inputs.session_agent == 'rust-candidate' && 12 || 2", windows)

    def test_ubuntu_browser_reader_fonts_before_ready(self):
        ubuntu = (ROOT / ".github/workflows/ubuntu.yml").read_text()
        start = ubuntu.index("      - name: Prepare Chinese fonts for opted-in Ubuntu browser")
        end = ubuntu.index("      - name: Signed Ready", start)
        step = ubuntu[start:end]
        self.assertLess(ubuntu.index("github_action.py claim"), start)
        self.assertLess(end, ubuntu.index("Start optional reviewed Session RCA"))
        self.assertIn("inputs.session_mode == 'fixed' || inputs.profile_directory != ''", step)
        self.assertIn("continue-on-error: true", step)
        self.assertIn("timeout-minutes: 2", step)
        self.assertIn("fc-list :lang=zh family", step)
        self.assertIn("fonts-noto-cjk", step)
        self.assertNotIn("secrets.", step)
        for name in WORKFLOWS[1:]:
            self.assertNotIn("fonts-noto-cjk", (ROOT / ".github/workflows" / (name + ".yml")).read_text())

    @unittest.skipUnless(sys.platform == 'linux', 'Ubuntu Runner Bash and POSIX modes')
    def test_fixed_ubuntu_installs_only_the_normal_stop_helper(self):
        import os
        import stat
        import subprocess
        import tempfile
        import textwrap

        ubuntu = (ROOT / ".github/workflows/ubuntu.yml").read_text()
        step = ubuntu.split("      - name: Stage fixed Ubuntu normal-stop helper\n", 1)[1]
        step = step.split("      - name: ", 1)[0]
        self.assertIn("inputs.session_mode == 'fixed'", step)
        commands = textwrap.dedent(step.split("        run: |\n", 1)[1])
        with tempfile.TemporaryDirectory(prefix="stop helper ") as run:
            subprocess.run(["bash", "-c", commands], cwd=ROOT,
                           env={**os.environ, "RUNNER_TEMP": run}, check=True)
            identity = Path(run) / "session-rca"
            normal_stop = identity / "normal-stop"
            self.assertEqual({p.name for p in identity.iterdir()}, {"normal-stop"})
            self.assertEqual(stat.S_IMODE(normal_stop.stat().st_mode), 0o700)
            self.assertEqual({p.name for p in normal_stop.iterdir()}, {"session_idle.py", "github_action.py"})
            for helper in normal_stop.iterdir():
                self.assertEqual(stat.S_IMODE(helper.stat().st_mode), 0o600)
                self.assertEqual(helper.read_bytes(), (ROOT / ".github/scripts" / helper.name).read_bytes())

    def test_release_token_is_scoped_to_rca_bootstrap(self):
        for name in ("ubuntu", "windows"):
            with self.subTest(workflow=name):
                yml = (ROOT / ".github/workflows" / (name + ".yml")).read_text()
                step = next(part for part in yml.split("      - name: ")
                            if "run: python" in part and ".github/scripts/session_rca.py" in part)
                self.assertIn("SESSION_RCA_RELEASE_TOKEN: ${{ inputs.session_agent != 'rust-candidate' && github.token || '' }}", step)
                self.assertEqual(yml.count("SESSION_RCA_RELEASE_TOKEN:"), 1)
                self.assertIn("  contents: read", yml)
                self.assertNotIn("contents: write", yml)

    def test_only_ubuntu_and_chrome_read_repository_idle_minutes(self):
        for name in ("ubuntu", "chrome", "windows", "code-server", "openlist"):
            with self.subTest(name=name):
                workflow = (ROOT / ".github/workflows" / (name + ".yml")).read_text()
                self.assertEqual("SESSION_IDLE_MINUTES" in workflow, name in ("ubuntu", "chrome"))

    def test_session_claim_precedes_tailnet_and_protected_resources(self):
        """A manual GitHub dispatch can run without a D1 Attempt; it must not
        reach Tailnet enrollment, SSH, service credentials or Ready."""
        pinned_tailnet = (
            "uses: tailscale/github-action@"
            "99a8333667fff04fdd6cffb46dfd409f8329a7bf"
        )
        for name in WORKFLOWS:
            with self.subTest(workflow=name):
                text = (ROOT / ".github/workflows" / (name + ".yml")).read_text()
                claim = text.index("github_action.py claim")
                join = text.index(pinned_tailnet) if name in ("ubuntu", "windows") else text.index("Start loopback-only" if name in ("chrome", "code-server") else "Start password-protected")
                ready = text.index("session_action.py ready")
                hold = text.index("session_action.py hold")
                self.assertTrue(claim < join < ready < hold)
                if name in ("ubuntu", "windows"):
                    verify = text.index("verify-tailnet-name.py")
                    self.assertTrue(join < verify < ready)
                    self.assertIn("hostname: ${{ env.SESSION_TAILSCALE_HOSTNAME }}", text)
                self.assertIn("id-token: write", text[:claim])
                self.assertIn("WORKFLOW_ACTION_TYPE: session", text[:claim])
                self.assertNotIn("tailscale set", text[:join])
                if name not in ("ubuntu", "windows"):
                    self.assertNotIn(pinned_tailnet, text)
                    self.assertNotIn("sudo tailscale set", text)
                self.assertNotIn("${{ secrets.", text[:claim])
                self.assertNotIn("TS_OAUTH_CLIENT_ID", text[:claim])
                self.assertNotIn("TS_AUDIENCE", text[:claim])
                self.assertIn("if: always()", text[hold:])
                if name in ("chrome", "code-server", "openlist"):
                    if name == "openlist":
                        self.assertIn("secrets.SESSION_SERVICE_PASSWORD", text[join:ready])
                    else:
                        self.assertNotIn("SESSION_SERVICE_PASSWORD", text)
                        if name == "code-server":
                            self.assertEqual(text[join:ready].count("${{ secrets."), 1)
                            self.assertIn("${{ secrets.RCLONE_CONFIG }}", text[join:ready])
                        else:
                            self.assertNotIn("${{ secrets.", text[join:ready])
                    self.assertIn("start-tunnel.sh", text[join:ready])
                    if name in ("openlist", "code-server", "chrome"):
                        self.assertNotIn("vars.OWNER_EMAIL", text[join:ready])
                    else:
                        self.assertIn("vars.OWNER_EMAIL", text[join:ready])
                    self.assertNotIn("actions/upload-artifact@", text)
                    self.assertNotIn("sudo tailscale set --ssh\\n", text[join:ready])
                    self.assertNotIn("secrets.OPENLIST_ADMIN_PASSWORD", text)
                    self.assertLess(text.index("start-tunnel.sh"), ready)
                if name in ("ubuntu", "windows"):
                    self.assertIn("secrets.SESSION_SYSTEM_PASSWORD",
                                  text[join:ready])
                    self.assertNotIn("SESSION_SSH_PUBLIC_KEY", text)
                    self.assertNotIn("WINDOWS_ADMIN_PASSWORD", text)
                    self.assertNotIn("Remove-LocalUser", text)
                    self.assertEqual(text.count("secrets.SESSION_SYSTEM_PASSWORD"), 1)
                if name == "openlist":
                    self.assertIn("secrets.OPENLIST_DATABASE_URI", text[join:ready])
                    self.assertNotIn("secrets.OPENLIST_DATABASE_CA", text[join:ready])
                    self.assertIn("openlist-db-config.py", (ROOT / ".github/scripts/start-openlist.sh").read_text())
                    self.assertNotIn("secrets.OPENLIST_DATABASE }}", text)
                if name == "windows":
                    self.assertNotIn("SESSION_RDP_PASSWORD", text)
                    self.assertIn("windows-rdp.ps1", text[join:ready])
                    self.assertIn("SessionActionsTailscaleRDP", text[hold:])

    def test_windows_hides_tailscale_onboarding_before_install(self):
        windows = (ROOT / ".github/workflows/windows.yml").read_text()
        claim = windows.index("github_action.py claim")
        policy = windows.index("Suppress Tailscale first-run onboarding")
        tailnet = windows.index("uses: tailscale/github-action@")
        rdp = windows.index("windows-rdp.ps1")
        self.assertTrue(claim < policy < tailnet < rdp)
        self.assertIn(r"HKLM:\SOFTWARE\Policies\Tailscale", windows)
        self.assertIn("New-ItemProperty -Path $Policy -Name OnboardingFlow -PropertyType String -Value hide -Force", windows)
        self.assertNotIn("Stop-Service Tailscale", windows)
        self.assertNotIn("Stop-Process -Name tailscaled", windows)

    def test_windows_hides_only_pre_job_terminal_before_ready(self):
        workflow = (ROOT / ".github/workflows/windows.yml").read_text()
        claim = workflow.index("github_action.py claim")
        hide = workflow.index("Hide pre-existing Windows Terminal window")
        ready = workflow.index("session_action.py ready")
        self.assertTrue(claim < hide < ready)
        snippet = workflow[hide:ready]
        self.assertIn("session-action-start", snippet)
        self.assertIn("Get-Process -Name WindowsTerminal", snippet)
        self.assertIn("$_.SessionId -eq $SessionId", snippet)
        self.assertIn("$_.StartTime.ToUniversalTime() -lt $StartedAt", snippet)
        self.assertIn("[SessionWindow]::ShowWindow($_.MainWindowHandle, 0)", snippet)
        self.assertIn("[SessionWindow]::IsWindowVisible($_.MainWindowHandle)", snippet)
        self.assertNotIn("Stop-Process", snippet)
        self.assertNotIn("taskkill", snippet)

    def test_web_service_tunnels_preserve_native_and_owner_auth_boundaries(self):
        chrome = (ROOT / ".github/scripts/start-chrome.sh").read_text()
        code = (ROOT / ".github/scripts/start-code-server.sh").read_text()
        openlist = (ROOT / ".github/scripts/start-openlist.sh").read_text()
        tunnel = (ROOT / ".github/scripts/start-tunnel.sh").read_text()
        self.assertIn("lscr.io/linuxserver/chrome@sha256:49a019a04b8d38422609d3c586636293417f61886704d516b7d5233cb4bd0b12", chrome)
        self.assertNotIn("CUSTOM_USER=", chrome)
        self.assertNotIn("FILE__PASSWORD=", chrome)
        self.assertNotIn("session-service-password", chrome)
        self.assertIn('if [[ "$status" == 200 ]]', chrome)
        self.assertNotIn("--remote-debugging-port", chrome)
        self.assertNotIn("/shared-profile", chrome)
        self.assertNotIn("9222:9222", chrome)
        self.assertIn("--env 'RESTART_APP=false'", chrome)
        self.assertIn("target=/opt/google/chrome,readonly", chrome)
        self.assertIn("--auth none", code)
        self.assertNotIn("--auth password", code)
        self.assertNotIn("SESSION_SERVICE_PASSWORD", code)
        self.assertIn('if [[ "$status" == 200 ]]', code)
        self.assertIn('OPENLIST_ADMIN_PASSWORD="$SESSION_SERVICE_PASSWORD"', openlist)
        self.assertIn('/api/auth/login', openlist)
        self.assertIn("2026.10.3", tunnel)
        self.assertIn("053b80b0a23031a038fdbf3c073f59f82b8f1f152aa67971d7383ffafc0dbab0", tunnel)
        self.assertNotIn("trycloudflare", tunnel)
        self.assertIn("session-tunnel-url", tunnel)
        self.assertIn("GITHUB_STEP_SUMMARY", tunnel)
        self.assertIn("Cloudflare Tunnel exited before Ready", tunnel)
        self.assertNotIn('OWNER_EMAIL', tunnel)
        self.assertNotIn("--allowed-mail", tunnel)
        self.assertIn('run --token-file "$credentials/token"', tunnel)

        self.assertIn('chrome|code-server|openlist)', tunnel)
        self.assertIn('web_session_gate.py', tunnel)
        self.assertIn('check-public', tunnel)
        self.assertIn('if [[ "$service" == openlist ]]', tunnel)
        self.assertIn('check-openlist "$candidate"', tunnel)
        self.assertIn('session_probe=', (ROOT / ".github/scripts/session_tunnel.py").read_text())
        self.assertIn("OpenList handles user login and guest permissions", tunnel)
        ci = (ROOT / ".github/workflows/ci.yml").read_text()
        self.assertIn("SESSION_SERVICE: ${{ matrix.service }}", ci)
        self.assertNotIn("vars.OWNER_EMAIL", ci)
        self.assertNotIn("Complete the email one-time PIN gate", tunnel)
        self.assertNotIn('secrets.SESSION_SERVICE_PASSWORD', tunnel)

    def test_ubuntu_restores_only_and_chrome_verifies_its_saved_generation(self):
        ubuntu = (ROOT / ".github/workflows/ubuntu.yml").read_text()
        chrome = (ROOT / ".github/workflows/chrome.yml").read_text()
        self.assertIn("actions/cache/restore@", ubuntu)
        self.assertNotIn("actions/cache/save@", ubuntu)
        self.assertNotIn("session_action.py tunnel", ubuntu)
        self.assertNotIn("ubuntu_browser_gui", ubuntu)
        self.assertIn("request-stop", (ROOT / ".github/scripts/session_idle.py").read_text())
        self.assertLess(chrome.index("session_action.py hold"), chrome.index("actions/cache/save@"))
        self.assertLess(chrome.index("actions/cache/save@"), chrome.index("lookup-only: true"))
        self.assertIn("steps.browser_cache_verify.outputs.cache-hit", chrome)

    def test_windows_rdp_uses_existing_account_and_private_firewall(self):
        rdp = (ROOT / ".github/scripts/windows-rdp.ps1").read_text()
        self.assertNotIn("Set-LocalUser", rdp)
        self.assertNotIn("SESSION_RDP_PASSWORD", rdp)
        self.assertIn("SESSION_SYSTEM_PASSWORD", rdp)
        self.assertIn("Get-LocalUser -Name ([Environment]::UserName)", rdp)
        self.assertNotIn("New-LocalUser", rdp)
        self.assertIn("UserAuthentication -Value 1", rdp)
        self.assertIn("fDenyTSConnections -Value 0", rdp)
        self.assertIn("-LocalPort 3389 -LocalAddress $TailnetAddress", rdp)
        self.assertIn("Start-Service TermService", rdp)
        windows = (ROOT / ".github/workflows/windows.yml").read_text()
        self.assertNotIn("secrets.SESSION_RDP_PASSWORD", windows)
        self.assertIn("Remove-NetFirewallRule -Name SessionActionsTailscaleRDP", windows)
        self.assertIn("fDenyTSConnections -Value 1", windows)

    def test_windows_ssh_fast_path_keeps_missing_capability_fallback(self):
        ssh = (ROOT / ".github/scripts/windows-ssh.ps1").read_text()
        self.assertIn("Test-Path -LiteralPath $Sshd -PathType Leaf", ssh)
        self.assertIn("Get-Service sshd -ErrorAction SilentlyContinue", ssh)
        self.assertIn("Get-WindowsCapability -Online -Name 'OpenSSH.Server~~~~0.0.1.0'", ssh)
        self.assertIn("Add-WindowsCapability -Online -Name 'OpenSSH.Server~~~~0.0.1.0'", ssh)
        self.assertIn("OpenSSH Server installation incomplete", ssh)
        self.assertLess(
            ssh.index("Get-Service sshd -ErrorAction SilentlyContinue"),
            ssh.index("Get-WindowsCapability -Online -Name 'OpenSSH.Server~~~~0.0.1.0'"),
        )
        self.assertLess(ssh.index("$Sshd -t"), ssh.index("$Sshd -T"))
        self.assertIn("passwordauthentication yes", ssh)
        self.assertIn("listenaddress ", ssh)
        self.assertIn("New-NetFirewallRule -Name 'SessionActionsTailscaleSSH'", ssh)
        self.assertIn("Start-Service sshd -ErrorAction Stop", ssh)

    def test_windows_ssh_startup_profiler_does_not_disclose_secrets(self):
        ssh = (ROOT / ".github/scripts/windows-ssh.ps1").read_text()
        self.assertIn("Windows SSH local password policy:", ssh)
        self.assertIn("Windows SSH capability availability:", ssh)
        self.assertIn("Windows SSH configuration, service and listener validation:", ssh)
        self.assertIn("Windows SSH total local setup:", ssh)
        self.assertIn("Diagnostics.Stopwatch", ssh)
        self.assertIn("Get-WindowsCapability", ssh)
        self.assertIn("secedit.exe /configure", ssh)
        self.assertIn("Set-LocalUser -Name $Username -Password $SecurePassword", ssh)
        self.assertNotIn("Write-Output $Password", ssh)
        self.assertIn("SESSION_SYSTEM_PASSWORD", ssh)

    def test_windows_rdp_disconnect_returns_only_runner_session_to_console(self):
        rdp = (ROOT / ".github/scripts/windows-rdp.ps1").read_text()
        handoff = (ROOT / ".github/scripts/windows-rdp-handoff.ps1").read_text()
        workflow = (ROOT / ".github/workflows/windows.yml").read_text()
        self.assertIn("'windows-rdp-handoff.ps1') -Install", rdp)
        self.assertIn("RUNNER_ENVIRONMENT: ${{ runner.environment }}", workflow)
        self.assertIn("SessionActionsRdpConsoleHandoff", workflow)
        self.assertIn("Unregister-ScheduledTask", workflow)
        self.assertIn("$env:RUNNER_ENVIRONMENT -ne 'github-hosted'", handoff)
        self.assertIn("<StateChange>RemoteDisconnect</StateChange>", handoff)
        self.assertIn("<LogonType>InteractiveToken</LogonType>", handoff)
        self.assertIn("<RunLevel>HighestAvailable</RunLevel>", handoff)
        self.assertIn("MultipleInstancesPolicy>IgnoreNew", handoff)
        self.assertIn("quser.exe", handoff)
        self.assertIn("CandidateIds.Count -ne 1", handoff)
        self.assertIn("'/dest:console'", handoff)
        self.assertNotIn("LockWorkStation", handoff)
        self.assertNotIn("Set-ItemProperty", handoff)
        self.assertNotIn("$env:SESSIONNAME", handoff)

    def test_ci_stages_keep_full_local_smoke_on_each_main_without_public_tunnel(self):
        ci = (ROOT / ".github/workflows/ci.yml").read_text()
        for job in ("smoke-linux-services", "smoke-openlist-postgres",
                    "smoke-download-network-isolation", "smoke-windows-prerequisites"):
            self.assertIn(f"  {job}:\n    if: github.event_name == 'push' && github.ref == 'refs/heads/main'\n", ci)
        self.assertIn("  push:\n    branches: [main]", ci)
        self.assertIn("  actionlint:\n    runs-on:", ci)
        self.assertNotIn("select-tunnel-smoke", ci)
        self.assertNotIn("smoke-quick-tunnel", ci)
        self.assertNotIn("tunnel_modes", ci)
        self.assertNotIn("bash .github/scripts/start-tunnel.sh\n", ci)
        self.assertIn("bash .github/scripts/start-tunnel.sh prepare", ci)
        self.assertIn("Verify protected service local Clerk gate fails closed", ci)
        self.assertIn("cancel-in-progress: ${{ github.event_name == 'pull_request' }}", ci)

    def test_windows_session_does_not_admit_uu_producer_or_capture(self):
        workflow = (ROOT / ".github/workflows/windows.yml").read_text()
        producer = (ROOT / ".github/scripts/session_action.py").read_text()
        ci = (ROOT / ".github/workflows/ci.yml").read_text()
        self.assertNotIn("windows-uu.ps1", workflow)
        self.assertNotIn("GameViewerLite", workflow)
        self.assertNotIn("report_uu_observation", producer)
        self.assertNotIn("/session-data", producer)
        self.assertNotIn("windows-uu.ps1", ci)
        self.assertIn("session_action.py ready", workflow)
        self.assertIn("session_action.py hold", workflow)
        self.assertIn("windows-ssh.ps1", workflow)
        self.assertIn("windows-rdp.ps1", workflow)

    def test_first_round_service_startup_optimizations_preserve_security(self):
        chrome = (ROOT / ".github/scripts/start-chrome.sh").read_text()
        self.assertIn('docker image inspect "$image"', chrome)
        self.assertIn('docker pull "$image"', chrome)
        self.assertIn("Chrome pinned image acquisition:", chrome)
        self.assertIn("Chrome GUI and local HTTP readiness:", chrome)
        self.assertIn("Chrome total local startup:", chrome)
        self.assertIn('127.0.0.1:3000:3000', chrome)
        self.assertIn('if [[ "$status" == 200 ]]', chrome)
    def test_ubuntu_uses_existing_runner_user_and_real_password_ssh(self):
        workflow = (ROOT / ".github/workflows/ubuntu.yml").read_text()
        script = (ROOT / ".github/scripts/ubuntu-ssh.sh").read_text()
        self.assertIn('account="$(id -un)"', script)
        self.assertIn('printf \'%s:%s\\n\' "$account" "$SESSION_SYSTEM_PASSWORD" | sudo chpasswd', script)
        self.assertIn('sudo tailscale set --ssh=false', script)
        self.assertNotIn('sudo tailscale set --ssh\n', workflow)
        self.assertNotIn('useradd', script)
        self.assertNotIn('adduser', script)
        self.assertNotIn('New-LocalUser', script)
        self.assertIn('PasswordAuthentication yes', script)
        self.assertIn('PubkeyAuthentication no', script)
        self.assertIn('AuthenticationMethods password', script)
        self.assertIn('ListenAddress $tailnet_ip', script)
        self.assertIn('sudo /usr/sbin/sshd -t', script)
        self.assertIn('sudo systemctl restart ssh', script)
        self.assertIn('sudo ss -H -ltn', script)
        self.assertIn('"$ssh_listeners" != "$tailnet_ip:22"', script)
        self.assertIn('sudo systemctl stop ssh', workflow)
        self.assertIn('SESSION_SYSTEM_PASSWORD: ${{ secrets.SESSION_SYSTEM_PASSWORD }}', workflow)
        self.assertNotIn('16 characters', script)
        self.assertNotIn('Length -lt 16', script)

    def test_windows_ssh_uses_default_runner_account_not_a_new_user(self):
        text = (ROOT / ".github/scripts/windows-ssh.ps1").read_text()
        self.assertIn("$Username = [Environment]::UserName", text)
        self.assertIn("Get-LocalUser -Name $Username", text)
        self.assertIn("$Account.SID.Value -ne $Identity.User.Value", text)
        self.assertIn("[Security.Principal.WindowsBuiltInRole]::Administrator", text)
        self.assertIn("Set-LocalUser -Name $Username -Password $SecurePassword", text)
        self.assertNotIn("New-LocalUser", text)
        self.assertNotIn("Remove-LocalUser", text)
        self.assertNotIn("sessionuser", text)

    def test_windows_password_is_secret_and_fails_closed(self):
        text = (ROOT / ".github/scripts/windows-ssh.ps1").read_text()
        workflow = (ROOT / ".github/workflows/windows.yml").read_text()
        self.assertIn("$env:SESSION_SYSTEM_PASSWORD", text)
        self.assertIn("[string]::IsNullOrEmpty($Password)", text)
        self.assertNotIn("$Password.Length -lt 16", text)
        self.assertIn("$Password.Length -lt 8", text)
        self.assertIn("MinimumPasswordLength = 8", text)
        self.assertIn("PasswordComplexity = 0", text)
        self.assertIn("$env:RUNNER_ENVIRONMENT -ne 'github-hosted'", text)
        self.assertIn("runner.environment", workflow)
        self.assertIn("if ($LASTEXITCODE -ne 0)", text)
        self.assertIn("$env:SESSION_SYSTEM_PASSWORD = $null", text)
        self.assertIn("secrets.SESSION_SYSTEM_PASSWORD", workflow)
        self.assertNotIn("vars.SESSION_SYSTEM_PASSWORD", workflow)
        self.assertNotIn("SESSION_SSH_PUBLIC_KEY", workflow + text)
        self.assertNotIn("Write-Output $Password", text)
        self.assertNotIn("Write-Host $Password", text)
        self.assertNotIn("LogLevel DEBUG3", text)
        self.assertNotIn("SyslogFacility LOCAL0", text)

    def test_windows_tailnet_firewall_and_listener_are_scoped(self):
        text = (ROOT / ".github/scripts/windows-ssh.ps1").read_text()
        self.assertIn("New-NetFirewallRule -Name 'SessionActionsTailscaleSSH' -DisplayName", text)
        self.assertIn("-LocalAddress $TailnetAddress -RemoteAddress '100.64.0.0/10' -InterfaceAlias", text)
        self.assertIn("('ListenAddress ' + $TailnetAddress)", text)
        self.assertIn("Get-NetTCPConnection -State Listen -LocalPort 22", text)
        self.assertIn("$Listeners.Count -ne 1", text)
        self.assertIn("$Listeners[0].LocalAddress -ne $TailnetAddress", text)
        self.assertIn("Disable-NetFirewallRule", text)

    def test_windows_sshd_reloads_password_only_policy(self):
        text = (ROOT / ".github/scripts/windows-ssh.ps1").read_text()
        config = text.index("& $Sshd -t")
        effective = text.index("$EffectiveConfig = & $Sshd -T")
        stop = text.index("Stop-Service sshd -ErrorAction Stop")
        start = text.index("Start-Service sshd -ErrorAction Stop")
        self.assertLess(config, effective)
        self.assertLess(effective, stop)
        self.assertLess(stop, start)
        self.assertIn("'PasswordAuthentication yes'", text)
        self.assertIn("'PubkeyAuthentication no'", text)
        self.assertIn("'AuthenticationMethods password'", text)
        self.assertIn("('AllowUsers ' + $Username.ToLowerInvariant())", text)
        self.assertIn("('listenaddress ' + $TailnetAddress + ':22')", text)
        self.assertNotIn("AuthorizedKeysFile", text)
        self.assertNotIn("'AllowUsers sessionuser'", text)

    def test_openlist_postgres_uri_modes_and_validation(self):
        import runpy
        from urllib.parse import parse_qs, unquote, urlsplit
        parse = runpy.run_path(str(ROOT / ".github/scripts/openlist-db-config.py"))["parse_postgres_uri"]
        base = "postgresql://appuser:p%40ss%3A%2F%3F%25@db.example.invalid:5432/tenantdb?sslmode=require&channel_binding=require"
        config = parse(base)
        self.assertEqual(config["type"], "postgres")
        self.assertEqual(config["host"], "db.example.invalid")
        self.assertEqual(config["port"], 5432)
        self.assertEqual(config["name"], "tenantdb")
        self.assertEqual(config["password"], "p@ss:/?%")
        self.assertEqual(config["table_prefix"], "x_")
        dsn = urlsplit(config["dsn"])
        self.assertEqual(unquote(dsn.password), config["password"])
        self.assertEqual(parse_qs(dsn.query), {"sslmode": ["verify-full"], "sslrootcert": ["system"],
                         "channel_binding": ["require"], "connect_timeout": ["8"], "search_path": ["public"]})
        self.assertEqual(parse(base.replace("sslmode=require", "sslmode=verify-full"))["dsn"], config["dsn"])
        self.assertEqual(parse(base.split("?")[0])["dsn"], config["dsn"])
        for invalid in [
            base.replace("sslmode=require", "sslmode=disable"),
            base.replace("channel_binding=require", "channel_binding=disable"),
            base + "&search_path=other",
            base + "&sslmode=require",
            base + "&sslrootcert=/tmp/other",
            base.replace("postgresql://", "mysql://"),
            base.replace("/tenantdb?", "/?"),
            base.replace("appuser", "user@injected"),
            base.replace("p%40ss%3A%2F%3F%25", ""),
            base.replace("p%40ss%3A%2F%3F%25", "p%0Ass"),
            base.replace("db.example.invalid", "bad host"),
            base.replace("db.example.invalid", "db-pooler.example.invalid"),
            base.replace(":5432/", ":0/"),
        ]:
            with self.subTest(uri=invalid):
                with self.assertRaises(ValueError):
                    parse(invalid)

    def test_openlist_postgres_uri_config_is_private_and_has_no_sqlite_fallback(self):
        import json
        import os
        import stat
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "openlist-data"
            target.mkdir()
            config_path = target / "config.json"
            env = dict(os.environ)
            env["RUNNER_TEMP"] = temp
            env["OPENLIST_DATABASE_URI"] = "postgresql://openlist:s3cret@db.example.invalid:5432/testdb?sslmode=require"
            script = ROOT / ".github/scripts/openlist-db-config.py"
            command = ["python", str(script), str(config_path)]
            result = subprocess.run(command, env=env, text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("s3cret", result.stdout + result.stderr)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(config_path.stat().st_mode), 0o600)
            data = json.loads(config_path.read_text())
            self.assertEqual(data["database"]["name"], "testdb")
            self.assertEqual(data["database"]["ssl_mode"], "verify-full")
            self.assertEqual(data["database"]["password"], "s3cret")
            self.assertFalse((target / "database-ca.pem").exists())
            self.assertNotEqual(data["jwt_secret"], "")
            result = subprocess.run(command, env=env, text=True, capture_output=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("s3cret", result.stdout + result.stderr)
            config_path.unlink()
            env["OPENLIST_DATABASE_URI"] += "&sslmode=disable"
            rejected = subprocess.run(command, env=env, text=True, capture_output=True, timeout=10)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertNotIn("s3cret", rejected.stdout + rejected.stderr)
            self.assertFalse(config_path.exists())
        start = (ROOT / ".github/scripts/start-openlist.sh").read_text()
        self.assertIn("OPENLIST_DATABASE_URI", start)
        self.assertIn("openlist-db-config.py", start)
        self.assertIn("openlist admin set", start)
        self.assertIn('PGSSLROOTCERT="system"', start)
        self.assertIn("unset OPENLIST_DATABASE_URI", start)
        self.assertIn("OpenList admin password reset failed", start)
        self.assertNotIn("sqlite3", start)
        workflow = (ROOT / ".github/workflows/openlist.yml").read_text()
        self.assertIn("OPENLIST_DATABASE_URI: ${{ secrets.OPENLIST_DATABASE_URI }}", workflow)
        self.assertNotIn("OPENLIST_DATABASE_CA", workflow)
        self.assertIn("bash .github/scripts/stop-openlist.sh", workflow)

    def test_openlist_ready_requires_admin_authentication(self):
        # The real Ubuntu service smoke runs this script with an isolated,
        # non-production password; Ready cannot rely on homepage HTTP 200.
        startup = (ROOT / ".github/scripts/start-openlist.sh").read_text()
        self.assertIn('OPENLIST_ADMIN_PASSWORD', startup)
        self.assertIn('/api/auth/login', startup)
        self.assertIn('result.get("code") == 200', startup)
        self.assertIn('get("token")', startup)
        self.assertIn('OpenList admin login verification failed', startup)
        # The upstream admin set command bootstraps the DB itself; avoid a redundant
        # full OpenList initialization while preserving login verification.
        self.assertEqual(startup.count('./openlist admin set'), 1)
        self.assertNotIn('./openlist admin >/dev/null', startup)
        self.assertIn('OpenList total local startup:', startup)
        self.assertIn('OpenList config and PostgreSQL preflight:', startup)
        self.assertIn('OpenList pinned image acquisition:', startup)
        self.assertIn('docker image inspect "$image"', startup)
        self.assertIn('docker pull --quiet "$image"', startup)
        self.assertIn('OpenList one-time admin password reset:', startup)
        self.assertIn('OpenList service and admin login:', startup)

    def test_openlist_task_runtime_reuses_login_and_disables_only_task_recovery(self):
        startup = (ROOT / ".github/scripts/start-openlist.sh").read_text()
        session = (ROOT / ".github/workflows/openlist.yml").read_text()
        transfer = (ROOT / ".github/workflows/cloud-download.yml").read_text()
        self.assertIn("--task-runtime", startup)
        self.assertIn("config_args+=(--task-runtime)", startup)
        self.assertNotIn("TASKS_DOWNLOAD_MAX_RETRY", startup)
        self.assertNotIn("TASKS_COPY_MAX_RETRY", startup)
        self.assertIn("OPENLIST_TASK_TOKEN_FILE", startup)
        self.assertIn("O_EXCL", startup)
        self.assertEqual(startup.count("/api/auth/login"), 1)
        self.assertNotIn("--task-runtime", session)
        self.assertIn("bash .github/scripts/start-openlist.sh --cloud-download", transfer)
        self.assertIn("group: openlist-persistent-database\n      cancel-in-progress: false\n      queue: max", transfer)
        self.assertIn("cancel-in-progress: false", transfer)
        self.assertNotIn('print(password)', startup)
        self.assertNotIn('print(result)', startup)
        self.assertNotIn('print(payload)', startup)

    def test_cloud_download_claim_and_runtime_lifecycle(self):
        source = (ROOT / ".github/workflows/cloud-download.yml").read_text()
        claim = source.index("python3 .github/scripts/github_action.py claim")
        start = source.index("bash .github/scripts/start-openlist.sh --cloud-download")
        execute = source.index("python3 .github/scripts/cloud_download.py")
        result = source.index("python3 .github/scripts/github_action.py result")
        stop = source.index("bash .github/scripts/stop-openlist.sh")
        self.assertTrue(claim < start < execute < result < stop)
        self.assertNotIn("${{ secrets.", source[:claim])
        self.assertIn("group: openlist-persistent-database\n      cancel-in-progress: false\n      queue: max", source)
        self.assertIn("cancel-in-progress: false", source)
        self.assertNotIn("start-tunnel", source)
        self.assertIn("if: always()", source[result:])
        self.assertIn("default: aria2", source)
        self.assertNotIn("115 Cloud", source)
        self.assertIn("          - 115 Open\n", source)
        self.assertNotIn("delete_source:", source)
        self.assertNotIn("source_path:", source)
        self.assertNotIn("destination_path:", source)
        self.assertNotIn("CLOUD_URLS:", source)
        self.assertNotIn("CLOUD_PATH:", source)

    def test_cloud_transfer_contract_and_runtime_lifecycle(self):
        source = (ROOT / ".github/workflows/cloud-transfer.yml").read_text()
        steps = ["github_action.py claim", "start-openlist.sh --task-runtime",
                 "cloud_transfer.py", "github_action.py result", "stop-openlist.sh"]
        positions = [source.index(step) for step in steps]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn("${{ secrets.", source[:positions[0]])
        self.assertIn("group: openlist-persistent-database\n      cancel-in-progress: false\n      queue: max", source)
        self.assertIn("cancel-in-progress: false", source)
        self.assertIn("default: copy", source)
        self.assertIn("          - move", source)
        self.assertIn("description: Source", source)
        self.assertIn("description: Destination", source)
        import json
        rules_line = next(line for line in source.splitlines()
                          if line.startswith("  WORKFLOW_ACTION_INPUT_RULES: "))
        self.assertEqual(json.loads(rules_line.split(": ", 1)[1].strip("'")), {
            "source": {"minLength": 2, "pattern": "^/", "examples": ["/Storage/Folder/File.txt"]},
            "path": {"minLength": 2, "pattern": "^/", "examples": ["/Storage/Folder"]},
        })
        self.assertNotIn("CLOUD_PATH:", source)
        self.assertNotIn("CLOUD_SOURCE:", source)

    def test_session_duration_rules_use_native_number_transport(self):
        import json
        for name in ("ubuntu", "windows", "chrome", "code-server", "openlist"):
            with self.subTest(action=name):
                source = (ROOT / f".github/workflows/{name}.yml").read_text()
                line = next(line for line in source.splitlines()
                            if line.startswith("  WORKFLOW_ACTION_INPUT_RULES: "))
                rules = json.loads(line.split(": ", 1)[1].strip("'"))
                self.assertEqual(rules.pop("duration_minutes"),
                                 {"type": "integer", "minimum": 1, "maximum": 300})
                if name == "ubuntu":
                    import re
                    selector = rules.pop("profile_directory")
                    self.assertEqual(selector["maxLength"], 17)
                    for value in ("Default", "Profile 1", "Profile 123456789"):
                        self.assertIsNotNone(re.search(selector["pattern"], value))
                    for value in ("Profile 00", "Profile 1\n", "../Default"):
                        self.assertIsNone(re.search(selector["pattern"], value))
                self.assertEqual(rules, {})
                self.assertIn("      duration_minutes:\n        description: Session lifetime (minutes)\n        type: number\n        default: 300\n        required: false", source)
                self.assertIn("timeout-minutes: 360", source)

    def test_cloud_download_public_input_contract_uses_native_string_transport(self):
        import json
        source = (ROOT / ".github/workflows/cloud-download.yml").read_text()
        rules_line = next(line for line in source.splitlines()
                          if line.startswith("  WORKFLOW_ACTION_INPUT_RULES: "))
        rules = json.loads(rules_line.split(": ", 1)[1].strip("'"))
        self.assertEqual(rules, {
            "urls": {"type": "array", "items": {"type": "string", "minLength": 1},
                     "minItems": 1},
            "path": {"minLength": 2, "pattern": "^/", "examples": ["/Storage/Folder"]},
        })
        self.assertIn("      urls:\n        description: Download links\n        type: string", source)
        self.assertIn("default: aria2", source)
        self.assertNotIn('"tool"', rules_line)

    def test_openlist_password_reset_requires_explicit_manual_recovery(self):
        startup = (ROOT / ".github/scripts/start-openlist.sh").read_text()
        session = (ROOT / ".github/workflows/openlist.yml").read_text()
        reset = (ROOT / ".github/workflows/openlist-admin-reset.yml").read_text()
        self.assertIn("reset_admin=false", startup)
        self.assertIn("--reset-admin)", startup)
        self.assertIn('if [[ "$reset_admin" == true ]]; then', startup)
        self.assertNotIn("--initialize-empty", startup)
        self.assertNotIn("OPENLIST_INIT_EXPECTED_HOST", startup)
        self.assertNotIn("initialization_requires_empty_schema", startup)
        self.assertEqual(startup.count("./openlist admin set"), 1)
        self.assertLess(startup.index('if [[ "$reset_admin" == true ]]'),
                        startup.index("./openlist admin set"))
        self.assertIn("OpenList admin login verification failed", startup)
        self.assertIn("group: openlist-persistent-database\n      cancel-in-progress: false\n      queue: max", session)
        self.assertIn("group: openlist-persistent-database\n      cancel-in-progress: false\n      queue: max", reset)
        self.assertIn('cancel-in-progress: false', session)
        self.assertIn('cancel-in-progress: false', reset)
        self.assertIn("  workflow_dispatch:", reset)
        self.assertNotIn("  push:", reset)
        self.assertNotIn("  schedule:", reset)
        self.assertIn("CONFIRM: ${{ inputs.confirm }}", reset)
        self.assertIn("refs/heads/main", reset)
        self.assertIn("'RESET_OPENLIST_ADMIN'", reset)
        self.assertLess(reset.index("Confirm explicit main-branch"),
                        reset.index("Reset persistent OpenList"))
        self.assertIn("secrets.SESSION_SERVICE_PASSWORD", reset)
        self.assertIn("secrets.OPENLIST_DATABASE_URI", reset)
        self.assertNotIn("secrets.OPENLIST_DATABASE_CA", reset)
        self.assertIn("bash .github/scripts/start-openlist.sh --reset-admin", reset)
        self.assertNotIn("INITIALIZE_OPENLIST_POSTGRES", reset)
        self.assertNotIn("OPENLIST_INIT_EXPECTED_HOST", reset)
        self.assertNotIn("--initialize-empty", reset)
        self.assertIn("if: always()", reset)
        self.assertNotIn("id-token: write", reset)
        self.assertNotIn("start-tunnel.sh", reset)

    def test_task_cannot_execute_before_a_signed_claim(self):
        text = (ROOT / ".github/workflows/verify-action.yml").read_text()
        self.assertIn("id-token: write", text)
        claim = text.index("Claim approved physical Run before any task work")
        execute = text.index("Execute bounded verification Task")
        self.assertLess(claim, execute)
        self.assertNotIn("${{ secrets.", text[:execute])
        self.assertNotIn("actions/checkout", text[:execute])

    def test_verify_task_preserves_signed_result_without_artifact(self):
        source = (ROOT / ".github/workflows/verify-action.yml").read_text()
        claim = source.index("Claim approved physical Run before any task work")
        execute = source.index("Execute bounded verification Task")
        result = source.index("Submit small signed Task result after successful work")
        self.assertTrue(claim < execute < result)
        self.assertIn("id-token: write", source[:claim])
        self.assertIn("if: success()", source[result:])
        self.assertIn("ACTIONS_ID_TOKEN_REQUEST_URL", source[result:])
        self.assertIn('"/result"', source[result:])
        self.assertNotIn("emit_artifact", source)
        self.assertNotIn("workflow-verified", source)
        self.assertNotIn("actions/upload-artifact@", source)

    def test_verify_task_post_claim_hold_is_strictly_bounded(self):
        import os
        import subprocess
        import textwrap

        if os.name == "nt":
            self.skipTest("The verification Task and bounded hold run on ubuntu-latest")

        source = (ROOT / ".github/workflows/verify-action.yml").read_text()
        claim = source.index("Claim approved physical Run before any task work")
        hold = source.index("Hold bounded Task after signed Claim")
        execute = source.index("Execute bounded verification Task")
        self.assertLess(claim, hold)
        self.assertLess(hold, execute)
        self.assertIn("      hold_seconds:", source[:claim])
        self.assertIn("        default: 0", source[:claim])
        start = source.index("        run: |\n", hold) + len("        run: |\n")
        script = textwrap.dedent(source[start:source.index("\n      - name: Execute", start)])
        fake_sleep = 'sleep() { printf "SLEEP=%s\n" "$1"; }\n'
        for value in ("0", "1", "120", "119"):
            with self.subTest(accepted=value):
                result = subprocess.run(
                    ["bash", "-c", fake_sleep + script],
                    env={**os.environ, "HOLD_SECONDS": value},
                    capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual("SLEEP=" in result.stdout, value != "0")
        for value in ("", "-1", "121", "1000", "1.5", "00", "1e2", "$(id)", " 1"):
            with self.subTest(rejected=value):
                result = subprocess.run(
                    ["bash", "-c", fake_sleep + script],
                    env={**os.environ, "HOLD_SECONDS": value},
                    capture_output=True, text=True, timeout=5)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("SLEEP=", result.stdout)

    def test_external_packages_are_immutable(self):
        code = (ROOT / ".github/scripts/start-code-server.sh").read_text()
        self.assertIn("864c5d01c808ade57e4d12c708717be7a187219fded60428f263b9e2da9f6b48", code)
        self.assertIn("sha256sum -c -", code)
        image = (ROOT / ".github/scripts/start-openlist.sh").read_text()
        self.assertIn("openlistteam/openlist@sha256:3d6df7eac92fd35909672fb2acab1db17e8d66bcb13abfdc12ad479de2928b41", image)
        self.assertNotIn("openlistteam/openlist:v4.2.6", image)


    def test_task_signed_claim_transport_recovery_and_403_denial(self):
        # Execute the actual embedded Task script, not a copy of its logic.
        import contextlib
        import http.client
        import io
        import json
        import os
        import textwrap
        import urllib.error
        from unittest import mock

        source = (ROOT / ".github/workflows/verify-action.yml").read_text()
        code = textwrap.dedent(source.split("python3 - <<'PY'\n", 1)[1]
                               .split("\n          PY", 1)[0])
        environment = {
            "ATTEMPT_ID": "11111111-1111-4111-8111-111111111111",
            "DISPATCH_ID": "22222222-2222-4222-8222-222222222222",
            "CAPABILITY_ID": "github.action",
            "CLAIM_URL": "https://claim.example/github/action/claim",
            "ACTIONS_ID_TOKEN_REQUEST_URL": "https://oidc.example/token",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "DO-NOT-PRINT-THIS-SECRET",
        }

        class Reply:
            status = 200
            def __init__(self, value):
                self.data = io.BytesIO(json.dumps(value).encode())
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self, size=-1):
                return self.data.read(size)

        for statuses, expected_calls, should_succeed in [
            ([503, "already_claimed"], 2, True),
            ([503, "claimed"], 2, True),
            ([ConnectionResetError("lost HTTP 200"), "already_claimed"], 2, True),
            ([http.client.IncompleteRead(b'{"result":', 9), "already_claimed"], 2, True),
            ([ConnectionResetError("lost HTTP 200"), 403], 2, False),
            ([302], 1, False),
            ([403], 1, False),
        ]:
            with self.subTest(statuses=statuses):
                responses = list(statuses)
                observed_tokens = []
                claim_tokens = []

                def respond(request, timeout=0):
                    if request.full_url == "https://claim.example/github/action/config":
                        return Reply({"audience":"workflow-github-action"})
                    if request.full_url.startswith("https://oidc.example/"):
                        token = "jwt-" + str(len(observed_tokens) + 1)
                        observed_tokens.append(token)
                        return Reply({"value": token})
                    claim_tokens.append(request.get_header("Authorization"))
                    result = responses.pop(0)
                    if isinstance(result, BaseException):
                        raise result
                    if isinstance(result, int):
                        raise urllib.error.HTTPError(request.full_url, result,
                                                     "temporary or denied", {}, None)
                    return Reply({"result": result})

                stdout = io.StringIO()
                stderr = io.StringIO()
                with mock.patch.dict(os.environ, environment, clear=True):
                    with mock.patch("urllib.request.build_opener") as build_opener:
                        build_opener.return_value.open.side_effect = respond
                        with mock.patch("time.sleep") as sleep:
                            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                                if should_succeed:
                                    exec(compile(code, "Task Claim", "exec"), {})
                                else:
                                    with self.assertRaises(SystemExit) as captured:
                                        exec(compile(code, "Task Claim", "exec"), {})
                            self.assertEqual(sleep.call_count, 1 if expected_calls == 2 else 0)
                self.assertEqual(len(observed_tokens), expected_calls)
                self.assertEqual(claim_tokens,
                                 ["Bearer " + value for value in observed_tokens])
                self.assertNotIn(environment["ACTIONS_ID_TOKEN_REQUEST_TOKEN"],
                                 stdout.getvalue() + stderr.getvalue())
                self.assertNotIn("jwt-", stderr.getvalue())
                if not should_succeed:
                    self.assertIn("GitHub Action Claim claim_request HTTP",
                                  str(captured.exception.code))
                    self.assertNotIn(environment["ACTIONS_ID_TOKEN_REQUEST_TOKEN"],
                                     str(captured.exception.code))

        # A failed GitHub token mint is distinguished from a worker Claim 403.
        # The exception message may contain a token-bearing URL: never echo it.
        stderr = io.StringIO()
        claim_calls = []
        def oidc_denied(request, timeout=0):
            if request.full_url == "https://claim.example/github/action/config":
                return Reply({"audience":"workflow-github-action"})
            if "oidc.example" not in request.full_url:
                claim_calls.append(request.full_url)
            raise urllib.error.HTTPError(request.full_url, 401,
                                         "sensitive URL and bearer must not print",
                                         {}, None)
        with mock.patch.dict(os.environ, environment, clear=True):
            with mock.patch("urllib.request.build_opener") as build_opener:
                build_opener.return_value.open.side_effect = oidc_denied
                with contextlib.redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as captured_oidc:
                        exec(compile(code, "Task Claim OIDC rejection", "exec"), {})
        self.assertEqual(claim_calls, [])
        self.assertIn("GitHub Action Claim oidc_request HTTP 401",
                      str(captured_oidc.exception.code))
        self.assertNotIn("oidc.example", str(captured_oidc.exception.code))
        self.assertNotIn("DO-NOT-PRINT-THIS-SECRET", str(captured_oidc.exception.code))


if __name__ == "__main__":
    unittest.main()
