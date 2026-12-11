"""Workflow declaration and side-effect ordering for Spec #205."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github/workflows/openlist-transfer.yml").read_text()


class OpenListTransferWorkflowTests(unittest.TestCase):
    def test_public_task_inputs_and_bounded_runner(self):
        self.assertTrue(WORKFLOW.startswith("name: openlist-transfer\n"))
        self.assertIn("WORKFLOW_ACTION_PUBLIC: \"true\"", WORKFLOW)
        self.assertIn("WORKFLOW_ACTION_TYPE: task", WORKFLOW)
        self.assertIn("runs-on: ubuntu-latest", WORKFLOW)
        self.assertIn("timeout-minutes: 330", WORKFLOW)
        self.assertIn("cancel-in-progress: false", WORKFLOW)
        self.assertIn("group: openlist-persistent-database", WORKFLOW)
        for name in ("url", "source_path", "destination_path", "delete_source"):
            self.assertIn("      " + name + ":\n", WORKFLOW)
        self.assertIn("default: false", WORKFLOW)
        self.assertNotIn("start-tunnel.sh", WORKFLOW)
        self.assertNotIn("Tunnel", WORKFLOW)
        self.assertNotIn("rclone", WORKFLOW.lower())

    def test_claim_precedes_openlist_secrets_and_side_effects(self):
        claim = WORKFLOW.index("session_action.py claim")
        startup = WORKFLOW.index("bash .github/scripts/start-openlist.sh --task-runtime")
        execute = WORKFLOW.index("python3 .github/scripts/openlist_transfer.py")
        self.assertLess(claim, startup)
        self.assertLess(startup, execute)
        self.assertNotIn("${{ secrets.", WORKFLOW[:claim])
        self.assertIn("secrets.SESSION_SERVICE_PASSWORD", WORKFLOW[startup - 500:startup])
        self.assertIn("secrets.OPENLIST_DATABASE_URI", WORKFLOW[startup - 500:startup])
        self.assertIn("ref: ${{ github.sha }}", WORKFLOW)
        self.assertIn("persist-credentials: false", WORKFLOW)

    def test_only_success_or_failure_receipt_is_optional_and_runner_cleanup_is_final(self):
        result = WORKFLOW.index("Submit signed bounded Task receipt")
        cleanup = WORKFLOW.index("Remove this Runner's OpenList service")
        self.assertLess(result, cleanup)
        self.assertIn("if: always() && steps.transfer.outcome != 'skipped'", WORKFLOW[result:])
        self.assertIn("continue-on-error: true", WORKFLOW[result:cleanup])
        self.assertIn("session_action.py result", WORKFLOW[result:cleanup])
        for name in ("openlist", "openlist-admin-reset", "openlist-transfer"):
            source = (ROOT / ".github/workflows" / (name + ".yml")).read_text()
            self.assertEqual(source.count("bash .github/scripts/stop-openlist.sh"), 1)
            self.assertNotIn("docker rm --force session-openlist", source)
            self.assertNotIn('rm -rf "$RUNNER_TEMP/openlist-data"', source)
        cleanup_script = (ROOT / ".github/scripts/stop-openlist.sh").read_text()
        self.assertIn("docker rm --force session-openlist", cleanup_script)
        self.assertIn('rm -rf "${RUNNER_TEMP:?}/openlist-data"', cleanup_script)


if __name__ == "__main__":
    unittest.main()
