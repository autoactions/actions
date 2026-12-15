import test from "node:test";
import assert from "node:assert/strict";
import {
  getAuthCacheKeyId,
  openAuthCache,
  sealAuthCache
} from "../.github/agent/auth-cache.mjs";

const key = Buffer.alloc(32, 0x42);
const credential = {
  type: "oauth",
  access: "access-token-value",
  refresh: "rotating-refresh-token-value",
  expires: 1900000000000,
  accountId: "test-account"
};

test("encrypts and restores a Codex OAuth credential", () => {
  const encrypted = sealAuthCache(credential, key, "123456789-2");
  assert.deepEqual(openAuthCache(encrypted, key), credential);
  assert.equal(encrypted.includes(Buffer.from(credential.access)), false);
  assert.equal(encrypted.includes(Buffer.from(credential.refresh)), false);
  assert.equal(getAuthCacheKeyId(key).length, 16);
});

test("rejects a cache encrypted with another master key", () => {
  const encrypted = sealAuthCache(credential, key, "123456789-2");
  assert.throws(() => openAuthCache(encrypted, Buffer.alloc(32, 0x43)), {
    message: "auth_cache_invalid"
  });
});

test("rejects a valid cache from a different physical Run generation", () => {
  const encrypted = sealAuthCache(credential, key, "123456789-2");
  assert.throws(() => openAuthCache(encrypted, key, "123456789-3"), {
    message: "auth_cache_invalid"
  });
});

test("rejects modified ciphertext", () => {
  const encrypted = sealAuthCache(credential, key, "123456789-2");
  encrypted[encrypted.length - 1] ^= 0x01;
  assert.throws(() => openAuthCache(encrypted, key), {
    message: "auth_cache_invalid"
  });
});

test("rejects invalid generation and non-OAuth credentials", () => {
  assert.throws(() => sealAuthCache(credential, key, "latest"));
  assert.throws(() => sealAuthCache({ type: "api_key", key: "secret" }, key, "123-1"));
});
