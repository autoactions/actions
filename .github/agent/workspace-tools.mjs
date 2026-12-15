import { createReadStream } from "node:fs";
import { access, readdir, realpath, stat, readFile } from "node:fs/promises";
import path from "node:path";

async function resolveInside(workspace, candidate) {
  const resolved = await realpath(candidate);
  const relative = path.relative(workspace, resolved);
  if (relative === ".." || relative.startsWith(`..${path.sep}`) || path.isAbsolute(relative)) {
    throw new Error("agent_path_outside_workspace");
  }
  return resolved;
}

export async function createWorkspaceTools(pi, workspace) {
  const root = await realpath(workspace);
  const inside = (candidate) => resolveInside(root, candidate);
  const read = pi.createReadToolDefinition(root, {
    operations: {
      access: async (candidate) => access(await inside(candidate)),
      readFile: async (candidate) => readFile(await inside(candidate)),
      createReadStream: async function* (candidate, options) {
        const stream = createReadStream(await inside(candidate), options);
        for await (const chunk of stream) yield chunk;
      },
      detectImageMimeType: async () => undefined
    }
  });
  const grep = pi.createGrepToolDefinition(root, {
    operations: {
      isDirectory: async (candidate) => (await stat(await inside(candidate))).isDirectory()
    }
  });
  const ls = pi.createLsToolDefinition(root, {
    operations: {
      exists: async (candidate) => {
        try { await inside(candidate); return true; } catch { return false; }
      },
      stat: async (candidate) => stat(await inside(candidate)),
      readdir: async (candidate) => readdir(await inside(candidate))
    }
  });
  return [read, grep, ls];
}
