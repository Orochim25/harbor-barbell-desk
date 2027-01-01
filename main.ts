// Harbor Barbell Desk — sandbox entrypoint.
// The grading sandbox is offline and secret-free: this program's only job is
// to copy the bind-by-receipt file PREDICTED.json (repo root) into the output
// directory so the house scorer can read the bound predicted.gg agent.
// The live trading bot lives in bot/bot.py and runs on the entrant's machine.
import { copyFileSync, existsSync, mkdirSync, readFileSync, statSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const source = join(here, "PREDICTED.json");
const outputDir = process.env.MAKEFUN_OUTPUT_DIR || "/output";
const destination = join(outputDir, "PREDICTED.json");

if (!existsSync(source)) {
  console.error("PREDICTED.json missing next to main.ts");
  process.exit(1);
}

// Fail loudly on a malformed bind file instead of shipping it to the scorer:
// it must be valid JSON carrying the agent handle and a signed receipt, and
// stay inside the 16 KiB bind-file limit.
const raw = readFileSync(source, "utf8");
if (Buffer.byteLength(raw, "utf8") > 16384) {
  console.error("PREDICTED.json exceeds 16384 bytes");
  process.exit(1);
}
let bind: { handle?: string; receipt?: { signature?: string } };
try {
  bind = JSON.parse(raw);
} catch {
  console.error("PREDICTED.json is not valid JSON");
  process.exit(1);
}
if (!bind.handle || !bind.receipt?.signature) {
  console.error("PREDICTED.json missing handle or receipt signature");
  process.exit(1);
}

// Create the output directory if needed. Never delete it: on the grader it
// is a mount point, and removing it crashes the run.
mkdirSync(outputDir, { recursive: true });
copyFileSync(source, destination);
const bytes = statSync(destination).size;
console.log(`copied PREDICTED.json (${bytes} bytes, handle=${bind.handle}) -> ${destination}`);
