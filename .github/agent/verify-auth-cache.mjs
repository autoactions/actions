import { readFileSync } from "node:fs";
import { openAuthCache } from "./auth-cache.mjs";

const keyHex = String(process.env.PI_AGENT_CACHE_KEY || "");
const file = String(process.env.PI_AGENT_STAGED_CACHE_FILE || "");
const generation = String(process.env.PI_AGENT_CACHE_GENERATION || "");
delete process.env.PI_AGENT_CACHE_KEY;
delete process.env.PI_AGENT_STAGED_CACHE_FILE;
delete process.env.PI_AGENT_CACHE_GENERATION;

if (!/^[0-9a-fA-F]{64}$/.test(keyHex) || !file || !/^[0-9]{1,20}-[0-9]{1,10}$/.test(generation)) {
  process.exitCode = 1;
} else {
  const key = Buffer.from(keyHex, "hex");
  try {
    openAuthCache(readFileSync(file), key, generation);
  } catch {
    process.exitCode = 1;
  } finally {
    key.fill(0);
  }
}
