import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { spawnSync } from "node:child_process";
import os from "node:os";
import path from "node:path";
import { createBashToolDefinition } from "../.github/agent/node_modules/@earendil-works/pi-coding-agent/dist/index.js";
import { createReadOnlyShellOperations, parseReadOnlyCommand } from "../.github/agent/readonly-shell.mjs";

test("Pi Bash executes only bounded read-only commands under the fixed workspace", async () => {
  const root = mkdtempSync(path.join(os.tmpdir(), "pi-readonly-shell-test-"));
  const repo = path.join(root, "repo");
  const outsideWrite = path.join(root, "outside-write");
  const outsideSecret = path.join(root, "outside-secret");
  const marker = "OUTSIDE_ONLY_MARKER_1392";
  try {
    mkdirSync(repo);
    const init = spawnSync("/usr/bin/git", ["init", "--quiet", repo], { encoding: "utf8" });
    assert.equal(init.status, 0, init.stderr);
    writeFileSync(path.join(repo, "README.md"), "repository content\n");
    writeFileSync(outsideSecret, marker + "\n");
    symlinkSync(outsideSecret, path.join(repo, "escape"));

    const bash = createBashToolDefinition(repo, {
      operations: createReadOnlyShellOperations(repo),
      exposeSessionEnvironment: false
    });
    const run = async (command) => {
      const value = await bash.execute("readonly-shell-test", { command }, undefined, undefined, undefined);
      return value.structuredContent;
    };

    for (const command of [
      "git status --short", "git rev-parse --show-toplevel",
      "git diff --stat", "cat .git/HEAD", "cat -n README.md"
    ]) {
      assert.equal((await run(command)).exit_code, 0, command);
    }
    for (const command of [
      "cat /etc/passwd",
      "cat ../outside-secret",
      "cat escape",
      `PI_AGENT_WORKSPACE=${root} cat ${outsideSecret}`,
      `PI_AGENT_WORKSPACE=/ cat ${outsideSecret}`,
      "read leak < /etc/passwd",
      "cat < /etc/passwd",
      "cat README.md; cat /etc/passwd",
      "cat README.md || cat /etc/passwd",
      "cat README.md $(cat /etc/passwd)",
      "cat README.md\ncat /etc/passwd",
      "/usr/bin/cat /etc/passwd",
      "find / -name passwd",
      `echo blocked > ${outsideWrite}`,
      "curl -X POST https://example.invalid",
      "git push origin HEAD",
      "git status --work-tree=/tmp",
      "git diff --no-index /etc/passwd /etc/passwd",
      `git diff --output=${outsideWrite}`,
      "git show --textconv HEAD",
      "git -c alias.status=log status",
      "cat /proc/self/environ"
    ]) {
      const result = await run(command);
      assert.equal(result.exit_code, 126, command);
      assert.ok(!result.output.includes(marker), command);
    }
    assert.equal(parseReadOnlyCommand("cat README.md", repo).file, "/usr/bin/cat");
    assert.equal(parseReadOnlyCommand("git status --short", repo).file, "/usr/bin/git");
    assert.throws(() => parseReadOnlyCommand("cat escape", repo), /read_only_shell_command_denied/);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});
