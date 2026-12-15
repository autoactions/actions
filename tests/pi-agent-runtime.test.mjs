import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import {
  createAgentSession,
  createBashToolDefinition,
  createReadToolDefinition,
  createGrepToolDefinition,
  createLsToolDefinition,
  createExtensionRuntime,
  ModelRuntime,
  SessionManager,
  SettingsManager
} from "../.github/agent/node_modules/@earendil-works/pi-coding-agent/dist/index.js";
import {
  getObservedSubscriptionAuth,
  getSubscriptionAuthWithRecovery,
  isRejectedOAuthCredential,
  isRejectedModelAuthError,
  modelFailureResult,
  MemoryCredentials,
  parseBootstrapCredential,
  parseModelConfiguration
} from "../.github/agent/agent.mjs";
import { openAuthCache, sealAuthCache } from "../.github/agent/auth-cache.mjs";
import { createWorkspaceTools } from "../.github/agent/workspace-tools.mjs";
import { createReadOnlyShellOperations } from "../.github/agent/readonly-shell.mjs";

test("requires explicit GitHub repository model and thinking configuration", () => {
  assert.deepEqual(
    parseModelConfiguration({ PI_MODEL: "gpt-6-luna", PI_THINKING: "high" }),
    { model: "gpt-6-luna", thinking: "high" }
  );
  for (const value of [
    {}, { PI_MODEL: "gpt-6-luna" }, { PI_THINKING: "high" },
    { PI_MODEL: "gpt-6-luna", PI_THINKING: "extreme" },
    { PI_MODEL: "invalid/model", PI_THINKING: "high" }
  ]) {
    assert.throws(() => parseModelConfiguration(value), (error) =>
      error.code === "agent_model_configuration_invalid" && error.stage === "validate");
  }
});

test("Pi loads subscription OAuth from the in-memory store and creates a high-reasoning read-only session", async () => {
  const provider = "openai-codex";
  const cwd = process.cwd();
  const home = mkdtempSync(path.join(os.tmpdir(), "pi-agent-runtime-test-"));
  const store = new MemoryCredentials({
    type: "oauth",
    access: "A",
    refresh: "R",
    expires: Date.now() + 86400000,
    accountId: "test-account"
  });
  const runtime = await ModelRuntime.create({
    credentials: store,
    modelsPath: null,
    refreshOnCreate: false
  });

  let session;
  try {
    await runtime.refresh({ allowNetwork: false });
    const model = runtime.getModel(provider, "gpt-6-luna");
    assert.ok(model);
    assert.equal(model.id, "gpt-6-luna");
    assert.equal(runtime.getModel(provider, "invalid-unlisted-model"), undefined);
    assert.equal(runtime.isUsingSubscription(provider), true);
    const observations = [];
    const auth = await getObservedSubscriptionAuth(runtime, model, store, line => observations.push(line));
    assert.equal(auth.auth.apiKey, "A");
    assert.deepEqual(observations, ["Codex OAuth refresh: not_observed; refresh_token_rotated=false"]);

    const resourceLoader = {
      getExtensions: () => ({ extensions: [], errors: [], runtime: createExtensionRuntime() }),
      getSkills: () => ({ skills: [], diagnostics: [] }),
      getPrompts: () => ({ prompts: [], diagnostics: [] }),
      getThemes: () => ({ themes: [], diagnostics: [] }),
      getAgentsFiles: () => ({ agentsFiles: [] }),
      getSystemPrompt: () => "Read-only repository analysis.",
      getSystemPromptSource: () => undefined,
      getAppendSystemPrompt: () => [],
      getAppendSystemPromptSources: () => [],
      extendResources: () => {},
      reload: async () => {}
    };
    const created = await createAgentSession({
      cwd,
      agentDir: path.join(home, ".pi", "agent"),
      model,
      thinkingLevel: "high",
      modelRuntime: runtime,
      resourceLoader,
      sessionManager: SessionManager.inMemory(cwd),
      settingsManager: SettingsManager.inMemory({
        enableAnalytics: false,
        enableSkillCommands: false,
        cacheWarming: "off",
        defaultProjectTrust: "never"
      }),
      tools: ["read", "grep", "ls", "bash"],
      customTools: [
        ...await createWorkspaceTools({
          createReadToolDefinition, createGrepToolDefinition, createLsToolDefinition
        }, cwd),
        createBashToolDefinition(cwd, {
          operations: createReadOnlyShellOperations(cwd),
          exposeSessionEnvironment: false
        })
      ]
    });
    session = created.session;
    assert.equal(session.thinkingLevel, "high");
    assert.deepEqual(session.getActiveToolNames().sort(), ["bash", "grep", "ls", "read"]);

    await runtime.logout(provider);
    await runtime.settleCredentialWrites();
    assert.equal(runtime.isUsingSubscription(provider), false);
    assert.equal(await store.read(provider), undefined);
  } finally {
    if (session) await session.dispose();
    await runtime.settleCredentialWrites();
    rmSync(home, { recursive: true, force: true });
  }
});

test("parses only a valid Codex OAuth bootstrap credential and clears its input buffer", () => {
  const key = Buffer.alloc(32, 0x42);
  const credential = {
    type: "oauth",
    access: "access-token",
    refresh: "refresh-token",
    expires: Date.now() + 3600000,
    accountId: "test-account"
  };
  const input = Buffer.from(JSON.stringify(credential));
  assert.deepEqual(parseBootstrapCredential(input, key, "123456789-2"), credential);
  assert.ok(input.every((byte) => byte === 0));
  assert.throws(
    () => parseBootstrapCredential(Buffer.from(JSON.stringify({ ...credential, accountId: "" })), key, "123456789-2"),
    /auth_bootstrap_invalid/
  );
  assert.throws(() => parseBootstrapCredential(Buffer.from("{"), key, "123456789-2"), /auth_bootstrap_invalid/);
  key.fill(0);
});

test("a provider refresh rejection does not become a credential-store write failure", async () => {
  const initial = {
    type: "oauth",
    access: "A1",
    refresh: "R1",
    expires: 1,
    accountId: "test-account"
  };
  const store = new MemoryCredentials(initial);
  await assert.rejects(store.modify("openai-codex", async () => {
    throw new Error("OAuth refresh rejected");
  }));
  assert.equal(store.writeFailed, false);
  assert.deepEqual(await store.read("openai-codex"), initial);
});

test("persists the rotated refresh token through Pi ModelRuntime before encrypting the cache", async () => {
  const provider = "openai-codex";
  const key = Buffer.alloc(32, 0x42);
  const generation = "123456789-3";
  const payload = Buffer.from(JSON.stringify({
    "https://api.openai.com/auth": { chatgpt_account_id: "test-account" }
  })).toString("base64");
  const refreshedAccess = "eyJhbGciOiJub25lIn0." + payload + ".signature";
  const store = new MemoryCredentials({
    type: "oauth",
    access: "old-access",
    refresh: "old-refresh",
    expires: 1,
    accountId: "test-account"
  });
  const originalFetch = globalThis.fetch;
  let refreshCalls = 0;
  globalThis.fetch = async (input, init = {}) => {
    assert.equal(String(input), "https://auth.openai.com/oauth/token");
    const body = new URLSearchParams(init.body);
    assert.equal(body.get("grant_type"), "refresh_token");
    assert.equal(body.get("refresh_token"), "old-refresh");
    refreshCalls += 1;
    return new Response(JSON.stringify({
      access_token: refreshedAccess,
      refresh_token: "rotated-refresh",
      expires_in: 3600
    }), {
      status: 200,
      headers: { "content-type": "application/json" }
    });
  };

  let runtime;
  try {
    runtime = await ModelRuntime.create({
      credentials: store,
      modelsPath: null,
      refreshOnCreate: false
    });
    await runtime.refresh({ allowNetwork: false });
    const model = runtime.getModel(provider, "gpt-6-luna");
    assert.ok(model);
    const observations = [];
    const auth = await getObservedSubscriptionAuth(runtime, model, store, line => observations.push(line));
    assert.equal(auth.auth.apiKey, refreshedAccess);
    assert.deepEqual(observations, ["Codex OAuth refresh: confirmed; refresh_token_rotated=true"]);
    await runtime.settleCredentialWrites();
    const saved = await store.read(provider);
    assert.equal(refreshCalls, 1);
    assert.equal(saved.refresh, "rotated-refresh");
    assert.equal(saved.accountId, "test-account");
    assert.equal(store.writeFailed, false);

    const encrypted = sealAuthCache(saved, key, generation);
    const restored = openAuthCache(encrypted, key, generation);
    assert.equal(restored.refresh, "rotated-refresh");
    encrypted.fill(0);
  } finally {
    try { if (runtime) await runtime.settleCredentialWrites(); }
    finally {
      globalThis.fetch = originalFetch;
      key.fill(0);
    }
  }
});

test("serializes credential refresh updates before encrypted cache persistence", async () => {
  const store = new MemoryCredentials({
    type: "oauth",
    access: "A1",
    refresh: "R1",
    expires: 1,
    accountId: "test-account"
  });
  const first = store.modify("openai-codex", async (current) => {
    await new Promise((resolve) => setTimeout(resolve, 20));
    return { ...current, access: "A2", refresh: "R2", expires: Date.now() + 3600000 };
  });
  const second = store.modify("openai-codex", async (current) => ({
    ...current,
    expires: current.expires + 1000
  }));
  await Promise.all([first, second]);
  const saved = await store.read("openai-codex");
  assert.equal(saved.access, "A2");
  assert.equal(saved.refresh, "R2");

  const { sealAuthCache, openAuthCache } = await import("../.github/agent/auth-cache.mjs");
  const masterKey = Buffer.alloc(32, 0x42);
  const encrypted = sealAuthCache(saved, masterKey, "123456789-3");
  assert.deepEqual(openAuthCache(encrypted, masterKey), saved);
});

test("detects an explicit authentication rejection returned by the model stream", () => {
  assert.equal(isRejectedModelAuthError("HTTP 401 Unauthorized"), true);
  assert.equal(isRejectedModelAuthError("invalid_grant: refresh token revoked"), true);
  assert.equal(isRejectedModelAuthError("HTTP 429 rate limit exceeded"), false);
  assert.equal(isRejectedModelAuthError("HTTP 403 model access denied"), false);
  assert.equal(isRejectedModelAuthError(undefined), false);
});

test("maps Codex quota exhaustion and rate limiting to actionable structured failures", () => {
  assert.deepEqual(
    modelFailureResult('HTTP 429: {"error":{"code":"insufficient_quota"}}'),
    {
      status: "failed",
      stage: "analyze",
      summary: "Codex 订阅额度不可用，Agent 未完成分析。",
      reason: "codex_quota_unavailable",
      resume_condition: "确认 Codex 订阅额度后重试"
    }
  );
  assert.deepEqual(
    modelFailureResult("HTTP 429 rate limit exceeded"),
    {
      status: "failed",
      stage: "analyze",
      summary: "Codex 请求受到速率限制，Agent 未完成分析。",
      reason: "codex_rate_limited",
      resume_condition: "等待速率限制窗口结束后重试"
    }
  );
  assert.equal(modelFailureResult("HTTP 403 model access denied").reason, "codex_model_unavailable");
  assert.equal(modelFailureResult("HTTP 403 forbidden").reason, "agent_execution_failed");
  assert.equal(modelFailureResult("network disconnected").reason, "agent_execution_failed");
});

test("detects explicit OAuth rejection through Pi's nested ModelsError cause", () => {
  assert.equal(isRejectedOAuthCredential(Object.assign(
    new Error("OAuth refresh failed for openai-codex"),
    { code: "oauth", cause: new Error("OpenAI Codex token refresh failed (401): invalid_grant") }
  )), true);
  assert.equal(isRejectedOAuthCredential(Object.assign(
    new Error("OAuth refresh failed for openai-codex"),
    { code: "oauth", cause: new Error("OpenAI Codex token refresh failed (403): unauthorized") }
  )), true);
  assert.equal(isRejectedOAuthCredential(Object.assign(
    new Error("OAuth refresh failed for openai-codex"),
    { code: "oauth", cause: new Error("OpenAI Codex token refresh error: fetch failed") }
  )), false);
  assert.equal(isRejectedOAuthCredential(Object.assign(
    new Error("Credential store read failed"),
    { code: "auth", cause: new Error("permission denied") }
  )), false);
});


test("replaces a service-rejected cached OAuth token once using a changed bootstrap Secret", async () => {
  const key = Buffer.alloc(32, 0x42);
  const old = { type: "oauth", access: "old", refresh: "rejected", expires: 1, accountId: "test-account" };
  const fresh = { ...old, access: "fresh", refresh: "replacement" };
  const store = new MemoryCredentials(old);
  const bytes = Buffer.from(JSON.stringify(fresh));
  const rejected = Object.assign(new Error("OAuth refresh failed"), {
    code: "oauth", cause: new Error("invalid_grant")
  });
  let calls = 0;
  const getAuth = async () => {
    calls++;
    if ((await store.read("openai-codex")).refresh === old.refresh) throw rejected;
    return { auth: { apiKey: "fresh" } };
  };
  const result = await getSubscriptionAuthWithRecovery(getAuth, store, bytes, key, "123456789-4");
  assert.equal(result.auth.apiKey, "fresh");
  assert.equal(calls, 2);
  assert.deepEqual(await store.read("openai-codex"), fresh);
  assert.ok(bytes.every((byte) => byte === 0));
  key.fill(0);
});

test("does not fall back to bootstrap on network uncertainty or unchanged rejected credentials", async () => {
  const key = Buffer.alloc(32, 0x42);
  const old = { type: "oauth", access: "old", refresh: "rejected", expires: 1, accountId: "test-account" };
  const store = new MemoryCredentials(old);
  const bytes = Buffer.from(JSON.stringify({ ...old, refresh: "replacement" }));
  let calls = 0;
  const network = new Error("fetch failed");
  await assert.rejects(getSubscriptionAuthWithRecovery(async () => {
    calls++;
    throw network;
  }, store, bytes, key, "123456789-5"), (error) => error === network);
  assert.equal(calls, 1);
  assert.deepEqual(await store.read("openai-codex"), old);
  assert.ok(bytes.some((byte) => byte !== 0));

  const rejected = Object.assign(new Error("invalid_grant"), { code: "oauth" });
  const same = Buffer.from(JSON.stringify(old));
  await assert.rejects(getSubscriptionAuthWithRecovery(async () => {
    calls++;
    throw rejected;
  }, store, same, key, "123456789-5"), (error) => error === rejected);
  assert.equal(calls, 2);
  assert.deepEqual(await store.read("openai-codex"), old);
  key.fill(0);
});

test("Pi ModelRuntime recovers from a real invalid_grant refresh path with a rotated bootstrap", async () => {
  const key = Buffer.alloc(32, 0x42);
  const old = {
    type: "oauth", access: "old-access", refresh: "obsolete-refresh",
    expires: 1, accountId: "test-account"
  };
  const fresh = { ...old, access: "new-access", refresh: "updated-refresh" };
  const store = new MemoryCredentials(old);
  const bootstrap = Buffer.from(JSON.stringify(fresh));
  const payload = Buffer.from(JSON.stringify({
    "https://api.openai.com/auth": { chatgpt_account_id: "test-account" }
  })).toString("base64");
  const access = "eyJhbGciOiJub25lIn0." + payload + ".signature";
  const originalFetch = globalThis.fetch;
  const observedRefresh = [];
  let runtime;
  globalThis.fetch = async (url, init = {}) => {
    assert.equal(String(url), "https://auth.openai.com/oauth/token");
    const refresh = new URLSearchParams(init.body).get("refresh_token");
    observedRefresh.push(refresh);
    if (refresh === "obsolete-refresh") {
      return new Response(JSON.stringify({ error: "invalid_grant" }), {
        status: 400, headers: { "content-type": "application/json" }
      });
    }
    assert.equal(refresh, "updated-refresh");
    return new Response(JSON.stringify({
      access_token: access, refresh_token: "rotated-again", expires_in: 3600
    }), { status: 200, headers: { "content-type": "application/json" } });
  };
  try {
    runtime = await ModelRuntime.create({
      credentials: store, modelsPath: null, refreshOnCreate: false
    });
    await runtime.refresh({ allowNetwork: false });
    const model = runtime.getModel("openai-codex", "gpt-6-luna");
    const result = await getSubscriptionAuthWithRecovery(
      () => runtime.getAuth(model), store, bootstrap, key, "123456789-6"
    );
    assert.equal(result.auth.apiKey, access);
    await runtime.settleCredentialWrites();
    assert.deepEqual(observedRefresh, ["obsolete-refresh", "updated-refresh"]);
    assert.equal((await store.read("openai-codex")).refresh, "rotated-again");
    assert.ok(bootstrap.every((byte) => byte === 0));
  } finally {
    try { if (runtime) await runtime.settleCredentialWrites(); }
    finally { globalThis.fetch = originalFetch; key.fill(0); }
  }
});
