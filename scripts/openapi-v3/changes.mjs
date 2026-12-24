import { execFileSync } from "node:child_process";
import {
  appendFileSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { fileURLToPath } from "node:url";
import { mcp, publicOperations, snapshot } from "./catalog.mjs";
import { convert, outputPath } from "./generate.mjs";

const options = { encoding: "utf8", maxBuffer: 128 * 1024 ** 2 };
const approvals = "scripts/openapi-v3/accepted-changes.json";
const swagger = "api_contracts/openapi/swagger.json";

function validate(entries) {
  if (
    !Array.isArray(entries) ||
    entries.some(
      ({ change, reason }) =>
        typeof change !== "string" ||
        !change.trim() ||
        typeof reason !== "string" ||
        !reason.trim(),
    )
  )
    throw Error("Each accepted change needs an exact change and a reason");
  return entries;
}

export function reviewedChanges(previous, current) {
  const trusted = validate(previous);
  return validate(current).filter((entry) =>
    trusted.some(
      (old) => old.change === entry.change && old.reason === entry.reason,
    ),
  );
}

export function compare(base, head, operations, accepted = []) {
  const dir = mkdtempSync(tmpdir() + "/public-api-");
  const blocked = [];
  const lines = [];
  try {
    const files = [base, head].map((doc, i) => {
      const file = dir + "/" + i + ".json";
      writeFileSync(file, doc);
      return file;
    });
    // No --fail-on: findings are data. Any unsuccessful invocation is fatal.
    const findings = JSON.parse(
      execFileSync(
        "oasdiff",
        ["changelog", "--allow-external-refs=false", "-f", "json", ...files],
        options,
      ),
    );
    if (!Array.isArray(findings)) throw Error("Invalid oasdiff output");
    for (const { operation, path, level, id, text } of findings) {
      if (![1, 2, 3].includes(level) || !id || !text)
        throw Error("Invalid oasdiff finding");
      const key = operation ? operation + " " + path : path || "global";
      const change = [key, id, text].join(" | ");
      // oasdiff assigns INFO to optional property removals and sunset endpoints.
      const breaking =
        level >= 2 ||
        id === "response-optional-property-removed" ||
        /^api-(path-)?removed-/.test(id);
      let status = "report";
      if (operations.has(key) && breaking) {
        if (accepted.some((entry) => entry.change === change))
          status = "accepted";
        else {
          status = "blocked";
          blocked.push(change);
        }
      }
      lines.push(status + " | " + change.replace(/[\r\n]/g, " "));
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
  return { blocked, report: lines.sort().join("\n") || "No API changes" };
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const git = (...args) => execFileSync("git", args, options).trimEnd();
  const base = git("merge-base", process.argv[2], "HEAD");
  const readBase = (path) => git("show", base + ":" + path);
  const read = (path) => readFileSync(path, "utf8");
  const present = (path) =>
    git("ls-tree", "--name-only", base, "--", path) !== "";
  const current = JSON.parse(read(snapshot));
  const operations = publicOperations(read(mcp), current);
  const previous = present(snapshot) ? JSON.parse(readBase(snapshot)) : current;
  for (const key of publicOperations(readBase(mcp), previous))
    operations.add(key);
  // A PR cannot approve itself. An entry must already be on dev and still active.
  const accepted = reviewedChanges(
    present(approvals) ? JSON.parse(readBase(approvals)) : [],
    JSON.parse(read(approvals)),
  );
  const { blocked, report } = compare(
    await convert(readBase(swagger)),
    read(outputPath),
    operations,
    accepted,
  );
  const title = `Public API — ${blocked.length} blocked (base ${base})`;
  console.log(title, "\n" + report);
  if (process.env.GITHUB_STEP_SUMMARY) {
    const escaped = report
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;");
    appendFileSync(
      process.env.GITHUB_STEP_SUMMARY,
      "### " + title + "\n<pre>" + escaped.slice(0, 100000) + "</pre>\n",
    );
  }
  if (blocked.length) process.exitCode = 1;
}
