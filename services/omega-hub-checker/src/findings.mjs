/** One finding: `{ id, step, severity, rule, file, line, message, fix }`, with a stable id. */
import { createHash } from "node:crypto";
import { README_SECTIONS } from "../vendor/omega-hub/src/schema.mjs";

/** The sections for the fix of a missing README; the one about a key is only for an entry with a live model. */
const SECTIONS = README_SECTIONS.map((name) => (name === "Run it with your key" ? `${name} (only when models.live lists a model)` : name)).join(", ");

/**
 * The fix, for somebody who uploads in the browser. The shared rules name `omega hub new` and `omega hub check`, which
 * work only inside a checkout of Omega, so what needs no command stands first.
 */
function fixFor(rule, file, fix) {
  const text = String(fix ?? "");
  if (!/\bomega hub (?:new|check)\b/.test(text)) return text;
  if (rule === "R8" && text.startsWith("omega hub new ")) return `add README.md with these sections: ${SECTIONS}`;
  if (rule === "R14") return `install the entry's packages in its folder and run: node --test ${file}. In a checkout of Omega: ${text.replace(/^run it: /, "")}`;
  return `${text}. This command needs a checkout of Omega`;
}

export function finding(step, severity, rule, file, message, { line = null, fix = "" } = {}) {
  const id = `scan-${createHash("sha256").update([step, rule, file, line ?? "", message].join("\u0000")).digest("hex").slice(0, 8)}`;
  return { id, step, severity, rule, file, line, message, fix: fixFor(rule, file, fix) };
}

export const block = (step, rule, file, message, extra) => finding(step, "block", rule, file, message, extra);
export const flag = (step, rule, file, message, extra) => finding(step, "flag", rule, file, message, extra);

/** A step's status from its findings. */
export function statusOf(findings) {
  if (findings.some((item) => item.severity === "block")) return "fail";
  if (findings.some((item) => item.severity === "flag")) return "flag";
  return "pass";
}
