import { spawn } from "node:child_process";
import { realpathSync } from "node:fs";
import path from "node:path";

const MAX_OUTPUT = 256 * 1024;
const TOKEN = /^[A-Za-z0-9_./=~-]+$/;
const COMMIT = /^(?:HEAD(?:~[0-9]{1,2})?|[a-fA-F0-9]{7,40})$/;

function inside(workspace, candidate) {
  const resolved = realpathSync(path.resolve(workspace, candidate));
  const relative = path.relative(workspace, resolved);
  if (relative === ".." || relative.startsWith(".." + path.sep) || path.isAbsolute(relative)) {
    throw new Error("read_only_shell_command_denied");
  }
  return resolved;
}

export function parseReadOnlyCommand(command, workspace) {
  if (typeof command !== "string" || command.length > 4096 ||
      !/^[\x20-\x7e]+$/.test(command)) {
    throw new Error("read_only_shell_command_denied");
  }
  const words = command.trim().split(/ +/);
  if (!words.every((word) => TOKEN.test(word))) {
    throw new Error("read_only_shell_command_denied");
  }
  const [tool, ...args] = words;
  if (tool === "cat") {
    if (!args.length || args.length > 16) throw new Error("read_only_shell_command_denied");
    const options = [];
    const paths = [];
    for (const arg of args) {
      if (["-n", "-b"].includes(arg)) options.push(arg);
      else if (arg.startsWith("-")) throw new Error("read_only_shell_command_denied");
      else paths.push(inside(workspace, arg));
    }
    if (!paths.length) throw new Error("read_only_shell_command_denied");
    return { file: "/usr/bin/cat", args: [...options, "--", ...paths] };
  }
  if (tool !== "git") throw new Error("read_only_shell_command_denied");
  const [subcommand, ...rest] = args;
  const allowed = (
    (subcommand === "status" && (rest.length === 0 ||
      (rest.length === 1 && ["--short", "--porcelain=v1"].includes(rest[0])))) ||
    (subcommand === "diff" && rest.every((arg) =>
      ["--stat", "--name-only"].includes(arg) || COMMIT.test(arg))) ||
    (subcommand === "log" && rest.every((arg) =>
      ["--oneline", "--stat"].includes(arg) ||
      /^-[1-9][0-9]?$/.test(arg) || /^--max-count=[1-9][0-9]?$/.test(arg) || COMMIT.test(arg))) ||
    (subcommand === "show" && rest.every((arg) => arg === "--stat" || COMMIT.test(arg))) ||
    (subcommand === "rev-parse" && rest.length === 1 &&
      ["HEAD", "--show-toplevel"].includes(rest[0]))
  );
  if (!allowed || rest.length > 8) throw new Error("read_only_shell_command_denied");
  return {
    file: "/usr/bin/git",
    args: [
      "--no-pager", "-c", `safe.directory=${workspace}`, "-c", "core.pager=cat", "-c", "core.fsmonitor=false",
      "-c", "diff.external=", "-c", "diff.trustExitCode=false",
      subcommand, ...(subcommand === "diff" || subcommand === "show" ? ["--no-textconv"] : []),
      ...rest
    ]
  };
}

export function createReadOnlyShellOperations(workspace) {
  // This trusted closure is fixed by the Agent parent, never by the model's command.
  const root = realpathSync(workspace);
  return {
    async exec(command, _cwd, { onData, signal, timeout }) {
      let selected;
      try {
        selected = parseReadOnlyCommand(command, root);
      } catch {
        onData(Buffer.from("read_only_shell_command_denied\n"));
        return { exitCode: 126 };
      }
      if (signal?.aborted) throw new Error("aborted");
      const child = spawn(selected.file, selected.args, {
        cwd: root,
        stdio: ["ignore", "pipe", "pipe"],
        env: {
          PATH: "/usr/bin:/bin",
          HOME: process.env.HOME || "/tmp/pi-agent-home",
          LC_ALL: "C",
          GIT_CONFIG_NOSYSTEM: "1",
          GIT_CONFIG_GLOBAL: "/dev/null",
          GIT_CONFIG_SYSTEM: "/dev/null",
          GIT_OPTIONAL_LOCKS: "0",
          GIT_TERMINAL_PROMPT: "0",
          GIT_PAGER: "cat"
        }
      });
      let bytes = 0;
      let timedOut = false;
      const send = (data) => {
        if (bytes >= MAX_OUTPUT) return;
        const chunk = data.subarray(0, MAX_OUTPUT - bytes);
        bytes += chunk.length;
        onData(chunk);
        if (bytes >= MAX_OUTPUT) child.kill("SIGKILL");
      };
      child.stdout.on("data", send);
      child.stderr.on("data", send);
      const abort = () => child.kill("SIGKILL");
      signal?.addEventListener("abort", abort, { once: true });
      const seconds = Number.isFinite(timeout) && timeout > 0 ? Math.min(timeout, 60) : 30;
      const deadline = setTimeout(() => { timedOut = true; child.kill("SIGKILL"); }, seconds * 1000);
      try {
        const exitCode = await new Promise((resolve, reject) => {
          child.on("error", reject);
          child.on("close", (code) => resolve(code ?? 126));
        });
        if (signal?.aborted) throw new Error("aborted");
        if (timedOut) throw new Error("timeout:" + seconds);
        return { exitCode };
      } finally {
        clearTimeout(deadline);
        signal?.removeEventListener("abort", abort);
      }
    }
  };
}
