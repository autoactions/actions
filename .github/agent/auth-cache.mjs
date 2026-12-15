import { createCipheriv, createDecipheriv, createHash, randomBytes } from "node:crypto";
import { deriveKey } from "../scripts/session-browser-cache-crypto.mjs";

const FORMAT = "pi-codex-auth-cache-1";
const PURPOSE = "pi-codex-auth";
const NAMESPACE = "lirtual/actions|github-agent|openai-codex";
const MAX_CACHE_BYTES = 16 * 1024;
const GENERATION_PATTERN = /^\d{1,20}-\d{1,10}$/;

function validCredential(value) {
  return value !== null &&
    typeof value === "object" &&
    value.type === "oauth" &&
    typeof value.access === "string" && value.access.length > 0 &&
    typeof value.refresh === "string" && value.refresh.length > 0 &&
    typeof value.expires === "number" && Number.isFinite(value.expires) &&
    typeof value.accountId === "string" && value.accountId.length > 0;
}

function keyId(masterKey) {
  if (!Buffer.isBuffer(masterKey) || masterKey.length !== 32) {
    throw new Error("auth_cache_key_invalid");
  }
  return createHash("sha256").update(masterKey).digest("hex").slice(0, 32);
}

export function getAuthCacheKeyId(masterKey) {
  return keyId(masterKey).slice(0, 16);
}

export function sealAuthCache(credential, masterKey, generation) {
  if (!validCredential(credential) || !GENERATION_PATTERN.test(generation || "")) {
    throw new Error("auth_cache_input_invalid");
  }
  const derivedKey = deriveKey(masterKey, PURPOSE, NAMESPACE);
  let plaintext;
  try {
    const nonce = randomBytes(12);
    const header = Buffer.from(JSON.stringify({
      format: FORMAT,
      purpose: PURPOSE,
      namespace: NAMESPACE,
      generation,
      keyId: keyId(masterKey),
      nonce: nonce.toString("hex")
    }), "utf8");
    if (header.length > 4096) throw new Error("auth_cache_header_invalid");
    const cipher = createCipheriv("aes-256-gcm", derivedKey, nonce);
    cipher.setAAD(header);
    plaintext = Buffer.from(JSON.stringify({
      providerId: "openai-codex",
      credential
    }), "utf8");
    const ciphertext = Buffer.concat([cipher.update(plaintext), cipher.final()]);
    const length = Buffer.alloc(4);
    length.writeUInt32BE(header.length);
    return Buffer.concat([length, header, ciphertext, cipher.getAuthTag()]);
  } finally {
    plaintext?.fill(0);
    derivedKey.fill(0);
  }
}

export function openAuthCache(encrypted, masterKey, expectedGeneration) {
  try {
    if (!Buffer.isBuffer(encrypted) || encrypted.length > MAX_CACHE_BYTES || encrypted.length < 64) {
      throw new Error("invalid_size");
    }
    const headerLength = encrypted.readUInt32BE(0);
    if (headerLength < 1 || headerLength > 4096 ||
        encrypted.length <= 4 + headerLength + 16) {
      throw new Error("invalid_header");
    }
    const headerBytes = encrypted.subarray(4, 4 + headerLength);
    const header = JSON.parse(headerBytes.toString("utf8"));
    if (header.format !== FORMAT || header.purpose !== PURPOSE ||
        header.namespace !== NAMESPACE ||
        header.keyId !== keyId(masterKey) ||
        !GENERATION_PATTERN.test(header.generation || "") ||
        (expectedGeneration && header.generation !== expectedGeneration) ||
        typeof header.nonce !== "string" ||
        !/^[0-9a-f]{24}$/.test(header.nonce)) {
      throw new Error("invalid_scope");
    }
    const derivedKey = deriveKey(masterKey, PURPOSE, NAMESPACE);
    let plaintext;
    try {
      const decipher = createDecipheriv("aes-256-gcm", derivedKey, Buffer.from(header.nonce, "hex"));
      decipher.setAAD(headerBytes);
      decipher.setAuthTag(encrypted.subarray(encrypted.length - 16));
      plaintext = Buffer.concat([
        decipher.update(encrypted.subarray(4 + headerLength, encrypted.length - 16)),
        decipher.final()
      ]);
      const payload = JSON.parse(plaintext.toString("utf8"));
      if (payload.providerId !== "openai-codex" || !validCredential(payload.credential)) {
        throw new Error("invalid_credential");
      }
      return payload.credential;
    } finally {
      plaintext?.fill(0);
      derivedKey.fill(0);
    }
  } catch {
    throw new Error("auth_cache_invalid");
  }
}
