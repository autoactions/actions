// Only the authenticated compressed archive is persisted. The key is supplied
// to this short-lived process, never to the browser or the RCA child.
import { createCipheriv, createDecipheriv, createHash, hkdfSync, randomBytes } from 'node:crypto';
import { createReadStream, createWriteStream } from 'node:fs';
import { open, writeFile, appendFile } from 'node:fs/promises';
import { pipeline } from 'node:stream/promises';
import { pathToFileURL } from 'node:url';

const LEGACY_MAGIC = 'rca-ubuntu-browser-cache-1';
const MAGIC = 'rca-ubuntu-browser-cache-2';
const PURPOSE = 'browser-profile';
const TAG_BYTES = 16;
const MAX_HEADER = 4096;

export function deriveKey(masterKey, purpose, namespace) {
  if (masterKey.length !== 32 || typeof purpose !== 'string' || !purpose ||
      typeof namespace !== 'string' || !namespace) throw new Error('invalid derivation context');
  const salt = Buffer.from('lirtual/session-cache/hkdf-sha256/v2', 'utf8');
  const info = Buffer.from(`lirtual/session-cache/v2\0${purpose}\0${namespace}`, 'utf8');
  return Buffer.from(hkdfSync('sha256', masterKey, salt, info, 32));
}

async function readExact(file, length, position) {
  const buffer = Buffer.alloc(length);
  const { bytesRead } = await file.read(buffer, 0, length, position);
  if (bytesRead !== length) throw new Error('truncated archive');
  return buffer;
}

async function main() {
  const [mode, source, destination, namespace, generation] = process.argv.slice(2);
  const keyHex = process.env.SESSION_CACHE_KEY;
  delete process.env.SESSION_CACHE_KEY;
  if (!/^[0-9a-fA-F]{64}$/.test(keyHex ?? '') ||
      !/^[-a-zA-Z0-9/._|]{1,256}$/.test(namespace ?? '')) throw new Error('invalid key or scope');
  const key = Buffer.from(keyHex, 'hex');
  let derivedKey;
  const keyId = createHash('sha256').update(key).digest('hex').slice(0, 32);
  try {
    if (mode === 'seal') {
      if (!/^\d{1,20}-\d{1,10}$/.test(generation ?? '')) throw new Error('invalid generation');
      const nonce = randomBytes(12);
      derivedKey = deriveKey(key, PURPOSE, namespace);
      const header = Buffer.from(JSON.stringify({ format: MAGIC, purpose: PURPOSE, namespace, generation, keyId, nonce: nonce.toString('hex') }));
      const length = Buffer.alloc(4);
      length.writeUInt32BE(header.length);
      const cipher = createCipheriv('aes-256-gcm', derivedKey, nonce);
      cipher.setAAD(header);
      await writeFile(destination, Buffer.concat([length, header]), { flag: 'wx', mode: 0o600 });
      await pipeline(createReadStream(source), cipher, createWriteStream(destination, { flags: 'a' }));
      await appendFile(destination, cipher.getAuthTag());
      return;
    }
    if (mode !== 'open') throw new Error('invalid mode');
    const file = await open(source, 'r');
    try {
      const size = (await file.stat()).size;
      const length = (await readExact(file, 4, 0)).readUInt32BE();
      if (length === 0 || length > MAX_HEADER || size <= 4 + length + TAG_BYTES)
        throw new Error('invalid archive');
      const header = await readExact(file, length, 4);
      const value = JSON.parse(header.toString('utf8'));
      if ((value.format !== LEGACY_MAGIC && value.format !== MAGIC) || value.namespace !== namespace || value.keyId !== keyId ||
          !/^\d{1,20}-\d{1,10}$/.test(value.generation ?? '') ||
          !/^[0-9a-f]{24}$/.test(value.nonce ?? '')) throw new Error('wrong scope, key or format');
      let decryptionKey = key;
      if (value.format === MAGIC) {
        if (value.purpose !== PURPOSE) throw new Error('wrong purpose');
        derivedKey = deriveKey(key, value.purpose, namespace);
        decryptionKey = derivedKey;
      }
      const decipher = createDecipheriv('aes-256-gcm', decryptionKey, Buffer.from(value.nonce, 'hex'));
      decipher.setAAD(header);
      decipher.setAuthTag(await readExact(file, TAG_BYTES, size - TAG_BYTES));
      // The destination is a private staging file, never an extracted profile.
      // pipeline resolves only after GCM authenticates the complete ciphertext.
      await pipeline(file.createReadStream({ start: 4 + length, end: size - TAG_BYTES - 1, autoClose: false }),
        decipher, createWriteStream(destination, { flags: 'wx', mode: 0o600 }));
    } finally {
      await file.close();
    }
  } finally {
    derivedKey?.fill(0);
    key.fill(0);
  }
}
if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch(() => {
    console.error('browser_cache_crypto_failed');
    process.exitCode = 1;
  });
}
