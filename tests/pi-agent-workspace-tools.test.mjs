import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, readFileSync, symlinkSync, writeFileSync, rmSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import * as pi from "../.github/agent/node_modules/@earendil-works/pi-coding-agent/dist/index.js";
import { createWorkspaceTools } from "../.github/agent/workspace-tools.mjs";

test("Pi read, grep and ls reject absolute paths and symlinks outside the workspace", async () => {
  const root = mkdtempSync(path.join(os.tmpdir(), "pi-workspace-tools-test-"));
  const workspace = path.join(root, "repo");
  const outside = path.join(root, "secret.txt");
  mkdirSync(workspace);
  writeFileSync(path.join(workspace, "inside.txt"), "inside marker\n");
  writeFileSync(outside, "outside marker\n");
  symlinkSync(outside, path.join(workspace, "escape.txt"));
  try {
    const [read, grep, ls] = await createWorkspaceTools(pi, workspace);
    const execute = (tool, input) => tool.execute("workspace-test", input, undefined, undefined, { cwd: workspace });
    assert.match((await execute(read, { path: "inside.txt" })).content[0].text, /inside marker/);
    assert.match((await execute(grep, { pattern: "inside marker", path: ".", literal: true })).content[0].text, /inside marker/);
    assert.match((await execute(ls, { path: "." })).content[0].text, /inside\.txt/);
    await assert.rejects(execute(read, { path: outside }), /agent_path_outside_workspace/);
    await assert.rejects(execute(read, { path: "escape.txt" }), /agent_path_outside_workspace/);
    await assert.rejects(execute(grep, { pattern: "outside marker", path: root }), /Path not found/);
    await assert.rejects(execute(ls, { path: root }), /Path not found/);
    assert.equal(readFileSync(outside, "utf8"), "outside marker\n");
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});
