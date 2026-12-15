import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github" / "scripts" / "pi_agent_task.py"
AUTH_MODULE = ROOT / ".github" / "agent" / "auth-cache.mjs"
SPEC = importlib.util.spec_from_file_location("pi_agent_task", SCRIPT)
TASK = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(TASK)


@unittest.skipUnless(os.name == "posix", "Pi Agent Task tests require Linux/POSIX UID semantics")
class PiAgentTaskTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.result_file = self.root / "pi-agent-task-result.json"
        self.output_file = self.root / "github-output"
        self.output_file.write_text("", encoding="utf-8")
        self.cache_dir = self.root / "auth"
        self.cache_dir.mkdir(mode=0o750)
        os.chmod(self.cache_dir, 0o750)
        self.output_dir = self.root / "agent-output"
        self.output_dir.mkdir(mode=0o770)
        os.chmod(self.output_dir, 0o770)
        self.key = "42" * 32
        self.generation = "123456-2"
        self.base_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "RUNNER_TEMP": str(self.root),
            "TASK_RESULT_FILE": str(self.result_file),
            "GITHUB_OUTPUT": str(self.output_file),
            "PI_AGENT_AUTH_CACHE_FILE": str(self.cache_dir / "auth.enc"),
            "PI_AGENT_OUTPUT_DIR": str(self.output_dir),
            "PI_AGENT_UID": str(os.getuid()),
            "PI_AGENT_SANDBOX_OUTCOME": "success",
            "PI_AGENT_CACHE_KEY": self.key,
            "PI_AGENT_CACHE_KEY_LEGACY": self.key,
            "PI_AGENT_CACHE_GENERATION": self.generation,
            "PI_AGENT_STEP_OUTCOME": "success",
            "GITHUB_RUN_ID": "123456",
            "GITHUB_RUN_ATTEMPT": "2",
            "PI_AGENT_TASK": "分析当前 GitHub Task 执行机制",
        }

    def tearDown(self):
        self.temp.cleanup()

    def read_result(self):
        return json.loads(self.result_file.read_text(encoding="utf-8"))

    def prepare(self, **extra):
        with patch.dict(os.environ, {**self.base_env, **extra}, clear=True):
            TASK.prepare()

    def collect(self, **extra):
        with patch.dict(os.environ, {**self.base_env, **extra}, clear=True):
            TASK.collect()

    def stage_result(self, status="succeeded"):
        file = self.output_dir / "agent-result.json"
        file.write_text(json.dumps({
            "status": status,
            "stage": "complete" if status == "succeeded" else "analyze",
            "summary": "只读分析完成" if status == "succeeded" else "Agent 未完成",
            "reason": "",
            "resume_condition": "",
        }, ensure_ascii=False), encoding="utf-8")
        os.chmod(file, 0o640)

    def stage_valid_cache(self):
        target = self.output_dir / "auth-next.enc"
        script = (
            'import {writeFileSync} from "node:fs"; '
            'import {pathToFileURL} from "node:url"; '
            'const mod=await import(pathToFileURL(process.env.PI_AGENT_AUTH_MODULE).href); '
            'const key=Buffer.from(process.env.PI_AGENT_CACHE_KEY,"hex"); '
            'const credential={type:"oauth",access:"access-token",refresh:"refresh-token",expires:1900000000000,accountId:"test-account"}; '
            'writeFileSync(process.env.PI_AGENT_STAGED_CACHE_FILE, '
            'mod.sealAuthCache(credential,key,process.env.PI_AGENT_CACHE_GENERATION), '
            '{flag:"wx",mode:0o640});'
        )
        env = {
            **os.environ,
            "PI_AGENT_AUTH_MODULE": str(AUTH_MODULE),
            "PI_AGENT_CACHE_KEY": self.key,
            "PI_AGENT_CACHE_GENERATION": self.generation,
            "PI_AGENT_STAGED_CACHE_FILE": str(target),
        }
        subprocess.run(["node", "--input-type=module", "-e", script], env=env, check=True)
        os.chmod(target, 0o640)

    def test_signed_result_payload_stays_within_protocol_byte_limit(self):
        with patch.dict(os.environ, self.base_env, clear=True):
            TASK.write_result(TASK.result("succeeded", "complete", "分析" * 3000))
        value = self.read_result()
        payload = json.dumps({
            "attemptId": "00000000-0000-4000-8000-000000000000",
            "result": value,
        }, separators=(",", ":")).encode("utf-8")
        self.assertLessEqual(len(payload), 4096)
        self.assertLess(len(value["summary"]), 3000)

    def test_prepare_derives_cache_identity_without_exposing_key(self):
        self.prepare()
        output = self.output_file.read_text(encoding="utf-8")
        key_id = hashlib.sha256(bytes.fromhex(self.key)).hexdigest()[:32]
        self.assertIn("cache_ready=true", output)
        self.assertIn("cache_prefix=pi-codex-auth-v1-" + key_id + "-", output)
        self.assertIn("cache_key=pi-codex-auth-v1-" + key_id + "-123456-2", output)
        self.assertNotIn(self.key, output)
        self.assertEqual(self.read_result()["status"], "unknown")

    def test_prepare_fails_closed_without_encryption_key(self):
        self.prepare(PI_AGENT_CACHE_KEY="")
        self.assertIn("cache_ready=false", self.output_file.read_text(encoding="utf-8"))
        self.assertEqual(self.read_result()["status"], "failed")
        self.assertEqual(self.read_result()["reason"], "auth_cache_key_unavailable")

    def test_prepare_rejects_mismatched_legacy_encryption_key(self):
        self.prepare(PI_AGENT_CACHE_KEY_LEGACY="11" * 32)
        self.assertEqual(self.read_result()["status"], "failed")
        self.assertEqual(self.read_result()["reason"], "auth_cache_key_mismatch")

    def test_prepare_fails_when_isolated_user_setup_failed(self):
        self.prepare(PI_AGENT_SANDBOX_OUTCOME="failure")
        self.assertEqual(self.read_result()["status"], "failed")
        self.assertEqual(self.read_result()["reason"], "agent_sandbox_unavailable")

    def test_collect_verifies_and_promotes_current_run_encrypted_cache(self):
        self.stage_result()
        self.stage_valid_cache()
        self.collect()
        self.assertIn("auth_cache_ready=true", self.output_file.read_text(encoding="utf-8"))
        self.assertTrue((self.cache_dir / "auth.enc").is_file())
        self.assertEqual(self.read_result()["status"], "succeeded")

    def test_collect_downgrades_success_when_cache_is_unavailable(self):
        self.stage_result()
        self.collect()
        self.assertIn("auth_cache_ready=false", self.output_file.read_text(encoding="utf-8"))
        self.assertEqual(self.read_result()["status"], "unknown")
        self.assertEqual(self.read_result()["reason"], "auth_cache_stage_unavailable")

    def test_collect_ignores_result_staged_by_failed_agent(self):
        self.stage_result()
        self.collect(PI_AGENT_STEP_OUTCOME="failure")
        self.assertEqual(self.read_result()["status"], "unknown")
        self.assertEqual(self.read_result()["reason"], "agent_result_missing")

    def finalize(self, **extra):
        env = {
            **self.base_env,
            "PI_AGENT_PREPARE_OUTCOME": "success",
            "PI_AGENT_SANDBOX_OUTCOME": "success",
            "AUTH_CACHE_RESTORE_OUTCOME": "success",
            "PI_AGENT_CACHE_PERMISSIONS_OUTCOME": "success",
            "PI_AGENT_NODE_SETUP_OUTCOME": "success",
            "PI_AGENT_INSTALL_OUTCOME": "success",
            "PI_AGENT_STEP_OUTCOME": "success",
            "PI_AGENT_COLLECT_OUTCOME": "success",
            "PI_AGENT_CACHE_READY": "true",
            "AUTH_CACHE_SAVE_OUTCOME": "success",
            **extra,
        }
        with patch.dict(os.environ, env, clear=True):
            TASK.finalize()
        return self.read_result()

    def test_unconfirmed_cache_save_downgrades_success_to_unknown(self):
        self.result_file.write_text(json.dumps({
            "status": "succeeded", "stage": "complete", "summary": "只读分析完成",
            "reason": "", "resume_condition": "",
        }, ensure_ascii=False), encoding="utf-8")
        result = self.finalize(AUTH_CACHE_SAVE_OUTCOME="failure")
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["stage"], "persist")
        self.assertEqual(result["reason"], "auth_cache_save_unconfirmed")

    def test_cache_save_failure_preserves_a_known_agent_failure(self):
        self.result_file.write_text(json.dumps({
            "status": "failed", "stage": "analyze", "summary": "模型请求失败",
            "reason": "model_request_failed", "resume_condition": "检查模型服务后重试",
        }, ensure_ascii=False), encoding="utf-8")
        result = self.finalize(AUTH_CACHE_SAVE_OUTCOME="failure")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["reason"], "model_request_failed")
        self.assertIn("登录状态保存未确认", result["summary"])

    def test_success_is_preserved_after_cache_save(self):
        self.result_file.write_text(json.dumps({
            "status": "succeeded", "stage": "complete", "summary": "只读分析完成",
            "reason": "", "resume_condition": "",
        }, ensure_ascii=False), encoding="utf-8")
        result = self.finalize()
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["summary"], "只读分析完成")

    def test_prepare_failure_is_reported_as_structured_task_failure(self):
        self.result_file.write_text(json.dumps({
            "status": "unknown", "stage": "analyze", "summary": "未执行",
            "reason": "agent_result_missing", "resume_condition": "",
        }), encoding="utf-8")
        result = self.finalize(PI_AGENT_PREPARE_OUTCOME="failure")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["reason"], "agent_task_prepare_failed")

    def test_cache_restore_failure_is_a_task_failure(self):
        self.result_file.write_text(json.dumps({
            "status": "unknown", "stage": "analyze", "summary": "未执行",
            "reason": "agent_result_missing", "resume_condition": "",
        }), encoding="utf-8")
        result = self.finalize(AUTH_CACHE_RESTORE_OUTCOME="failure", PI_AGENT_CACHE_READY="false")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["reason"], "auth_cache_restore_unavailable")

    def test_cache_permission_failure_is_reported_before_agent_start(self):
        self.result_file.write_text(json.dumps({
            "status": "unknown", "stage": "analyze", "summary": "未执行",
            "reason": "agent_result_missing", "resume_condition": "",
        }), encoding="utf-8")
        result = self.finalize(PI_AGENT_CACHE_PERMISSIONS_OUTCOME="failure", PI_AGENT_CACHE_READY="false")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["reason"], "auth_cache_permissions_failed")

    def test_node_setup_failure_is_reported_before_dependency_install(self):
        self.result_file.write_text(json.dumps({
            "status": "unknown", "stage": "analyze", "summary": "未执行",
            "reason": "agent_result_missing", "resume_condition": "",
        }), encoding="utf-8")
        result = self.finalize(PI_AGENT_NODE_SETUP_OUTCOME="failure", PI_AGENT_INSTALL_OUTCOME="skipped")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["reason"], "pi_runtime_setup_failed")

    def test_install_failure_is_reported_without_agent_success(self):
        self.result_file.write_text(json.dumps({
            "status": "unknown", "stage": "analyze", "summary": "未执行",
            "reason": "agent_result_missing", "resume_condition": "",
        }), encoding="utf-8")
        result = self.finalize(PI_AGENT_INSTALL_OUTCOME="failure", PI_AGENT_CACHE_READY="false")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["reason"], "pi_sdk_install_failed")


class PiAgentWorkflowContractTests(unittest.TestCase):
    def test_task_is_read_only_and_uses_existing_claim_result_protocol(self):
        workflow = (ROOT / ".github" / "workflows" / "agent.yml").read_text(encoding="utf-8")
        agent = (ROOT / ".github" / "agent" / "agent.mjs").read_text(encoding="utf-8")
        self.assertIn('WORKFLOW_ACTION_PUBLIC: "true"', workflow)
        self.assertIn("WORKFLOW_ACTION_TYPE: task", workflow)
        self.assertIn("github_action.py claim", workflow)
        self.assertIn("github_action.py result", workflow)
        self.assertIn("contents: read", workflow)
        self.assertIn("id-token: write", workflow)
        self.assertIn("queue: max", workflow)
        self.assertIn("PI_AGENT_CACHE_KEY_LEGACY", workflow)
        self.assertIn("PI_AGENT_BOOTSTRAP_AUTH", workflow)
        self.assertIn("PI_AUTH_JSON", workflow)
        self.assertIn('PI_MODEL: ${{ vars.PI_MODEL }}', workflow)
        self.assertIn('PI_THINKING: ${{ vars.PI_THINKING }}', workflow)
        self.assertIn('PI_MODEL="$PI_MODEL"', workflow)
        self.assertIn('PI_THINKING="$PI_THINKING"', workflow)
        self.assertIn("parseModelConfiguration(process.env)", agent)
        self.assertIn("id: finalize", workflow)
        self.assertIn("PI_AGENT_NODE_SETUP_OUTCOME", workflow)
        self.assertIn("steps.finalize.outcome == 'success'", workflow)
        result_step = workflow[workflow.index("name: Submit signed structured Task result"):]
        self.assertNotIn("continue-on-error", result_step)
        agent_step = workflow[workflow.index("id: agent"):workflow.index("id: collect_agent")]
        self.assertIn("continue-on-error: true", agent_step)
        self.assertIn("actions/setup-node@49933ea5288caeca8642d1e84afbd3f7d6820020", workflow)
        self.assertIn("npm ci --prefix .github/agent --ignore-scripts", workflow)
        self.assertNotIn("contents: write", workflow)
        self.assertNotIn("actions: write", workflow)
        self.assertNotIn("GITHUB_TOKEN:", workflow)
        self.assertIn("sudo -n -u pi-agent", workflow)
        self.assertIn("operations: createReadOnlyShellOperations(config.workspace)", agent)
        self.assertIn('import { createReadOnlyShellOperations }', agent)
        self.assertNotIn('shellPath: "/bin/rbash"', agent)
        self.assertNotIn("spawnHook:", agent)
        self.assertNotIn("PI_AGENT_WORKSPACE", agent)
        self.assertNotIn("readonly-shell.mjs /opt/pi-agent-readonly", workflow)




        self.assertIn("env -u PI_AGENT_CACHE_KEY -u PI_AGENT_BOOTSTRAP_AUTH sudo -n -u pi-agent env", workflow)
        self.assertIn("printf '%s" + chr(92) + "0%s'", workflow)
        self.assertNotIn('PI_AGENT_CACHE_KEY="$PI_AGENT_CACHE_KEY" \\', workflow)
        self.assertNotIn('PI_AGENT_BOOTSTRAP_AUTH="$PI_AGENT_BOOTSTRAP_AUTH" \\', workflow)
        self.assertIn("chmod -R a-w", workflow)
        self.assertIn("await runtime.refresh({ allowNetwork: false })", agent)
        self.assertIn("accessSync(config.workspace, constants.W_OK)", agent)
        self.assertIn('tools: ["read", "grep", "ls", "bash"]', agent)
        self.assertIn("createWorkspaceTools(pi, config.workspace)", agent)

        self.assertNotIn('"edit"', agent)
        self.assertNotIn('"write"', agent)
        self.assertIn("runtime.settleCredentialWrites()", agent)
        self.assertIn("sealAuthCache", agent)
        self.assertIn("isRejectedOAuthCredential", agent)
        self.assertIn("parseBootstrapCredential", agent)
        self.assertNotIn("OPENAI_CODEX_DEVICE_LOGIN_REQUIRED", agent)
        self.assertNotIn("device_code", agent)


if __name__ == "__main__":
    unittest.main()
