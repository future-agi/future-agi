// lh_pass.mjs --cell <id> --tree <TREE> --out <lhr.json>
// One Lighthouse 12.6.1 audit (performance only) of the cell's route on the tree's port, in a FRESH
// Chrome profile (puppeteer.launch makes a new temporary user-data-dir: empty HTTP cache, no storage).
// Launch, seeding and the lighthouse() call are kept as in the earlier kit2 lh2.mjs, which ran on a VM:
//   - Chromium is the Playwright-pinned build (chromium.executablePath() of playwright@1.48.2);
//   - storage is seeded on <origin>/speedapp-blank.html (a harness file written next to the build,
//     outside /assets/, referenced by nothing in the app), then that page is closed;
//   - disableStorageReset: true keeps the seeded localStorage (the profile is fresh anyway);
//   - mobile = Lighthouse default config (simulated throttling), desktop = desktop-config.js.
// Seed: trace cells get the stub token (signed in) and, for return/stale cells, the remembered source
// exactly as projectSourceHint.ts writes it: key observe-project-source-v1, value JSON.stringify({[id]: source}).
// Auth cells get nothing (signed out). Only the three screenshot audits are skipped (no metric uses them).
// Exit 0 only if Lighthouse returned a report; the report is written as-is (parse_walk.py validates it).
import lighthouse from "lighthouse";
import desktopConfig from "lighthouse/core/config/desktop-config.js";
import puppeteer from "puppeteer-core";
import { chromium } from "playwright";
import fs from "fs";

const argv = process.argv.slice(2);
const arg = (k) => { const i = argv.indexOf(`--${k}`); if (i < 0 || i + 1 >= argv.length) throw new Error(`missing --${k}`); return argv[i + 1]; };
const cellId = arg("cell"), tree = arg("tree"), out = arg("out");
const cfg = JSON.parse(fs.readFileSync(new URL("./cells.json", import.meta.url), "utf8"));
const cell = cfg.cells.find((c) => c.id === cellId);
if (!cell) throw new Error(`unknown cell ${cellId}`);
if (!cfg.trees[tree]) throw new Error(`unknown tree ${tree}`);
const origin = `http://127.0.0.1:${cfg.trees[tree].port}`;
const path = cell.kind === "auth" ? cell.path : `/dashboard/observe/${cfg.fixtures[cell.project]}/llm-tracing`;
const url = origin + path;
const seed = {};
if (cell.kind === "trace") {
  seed[cfg.token_key] = cfg.token;
  if (cell.hint) seed[cfg.hint_key] = JSON.stringify({ [cfg.fixtures[cell.hint.project]]: cell.hint.source });
}
const exe = chromium.executablePath();
const dbg = cfg.lh_debug_port;
const t0 = Date.now();
const browser = await puppeteer.launch({ executablePath: exe, headless: true, args: ["--no-sandbox", "--disable-gpu", `--remote-debugging-port=${dbg}`] });
let report = null;
try {
  const page = await browser.newPage();
  await page.goto(`${origin}/speedapp-blank.html`);
  await page.evaluate((s) => { localStorage.clear(); for (const [k, v] of Object.entries(s)) localStorage.setItem(k, v); }, seed);
  const seeded = await page.evaluate(() => Object.fromEntries(Object.keys(localStorage).map((k) => [k, localStorage.getItem(k)])));
  if (JSON.stringify(Object.keys(seeded).sort()) !== JSON.stringify(Object.keys(seed).sort())) throw new Error(`seed mismatch ${JSON.stringify(seeded)}`);
  await page.close();
  const flags = {
    port: dbg, output: "json", onlyCategories: ["performance"], disableStorageReset: true, logLevel: "error",
    skipAudits: ["full-page-screenshot", "screenshot-thumbnails", "final-screenshot"],
  };
  const r = await lighthouse(url, flags, cell.ff === "desktop" ? desktopConfig : undefined);
  if (!r || typeof r.report !== "string") throw new Error("lighthouse returned no report");
  report = r.report;
  fs.writeFileSync(out, report);
  fs.writeFileSync(out.replace(/\.json$/, ".meta.json"), JSON.stringify({ cell: cellId, tree, url, seed, exe, startedEpochMs: t0, endedEpochMs: Date.now() }, null, 1));
} finally {
  await browser.close().catch(() => {});
}
console.log(`lh ok ${cellId} ${tree} ${url}`);
