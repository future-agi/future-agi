/* eslint-env node */
/* eslint-disable no-console */
// Keeps design-system lint opt-outs rare and explained.
//
// An opt-out is `eslint-disable-next-line no-restricted-syntax -- ds: <reason>`.
// This check fails when:
//   - an opt-out has no `-- ds: <reason>`, or a reason outside ALLOWED_REASONS;
//   - a file turns the rule off for the whole file and isn't in WHOLE_FILE_EXCEPTIONS;
//   - a directive disables or reconfigures the Dialog rule outside the shared wrappers;
//   - the number of opt-outs grows past MAX_DS_OPTOUTS.
// Lower MAX_DS_OPTOUTS (and trim WHOLE_FILE_EXCEPTIONS) when you remove opt-outs.
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import tsParser from "@typescript-eslint/parser";
import dialogWrappers from "./eslint-rules/dialog-wrappers.cjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const srcRoot = path.resolve(__dirname, "..", "src");

// Chart and series colours are not on this list: use theme.palette.data
// (seriesColor / seriesColors in src/theme/data-colors.js).
export const ALLOWED_REASONS = {
  brand: "a third-party or Future AGI brand colour or logo",
  encoding:
    "a fixed colour that names a type everywhere it appears (span, label, message role)",
  "user-picked": "a colour a user chose and the product stores",
  illustration: "decorative artwork or animation",
  "editor theme": "a code editor's syntax colours",
  avatar: "the avatar palette",
  "status dot size": "the size of a status dot",
  layout: "a layout value the rule mistakes for styling",
  "error state": "a menu option shown in red because it can't be used",
};

// Files that are whole tables of exception colours. This list can only shrink.
export const WHOLE_FILE_EXCEPTIONS = [
  "components/animate/variants/background.js",
  "components/label-type-chip/LabelTypeChip.jsx",
  "components/logo/logo.jsx",
  "components/multi-track-audio-player/MultiTrackAudioPlayer.jsx",
  "components/scenarios/helper.jsx",
  "components/traceDetail/spanTypeConfig.js",
  "components/traceDetail/tagUtils.js",
  "sections/evals/EvalPlayground/BottomEvaluationSection/BottomEvaluationSection.jsx",
  "sections/evals/components/CodeEditor.jsx",
  "sections/evals/components/EvalsListView.jsx",
  "sections/experiment-detail/ExperimentData/Common.js",
  "sections/project/TagEditor.jsx",
  "sections/projects/LLMTracing/GraphSection/AgentGraph.jsx",
  "sections/projects/LLMTracing/GraphSection/agentPathUtils.js",
  "sections/simulate/environments/buildEnvironment/buildTones.js",
];

export const MAX_DS_OPTOUTS = 81;

const STYLE_RULE = "no-restricted-syntax";
const DIALOG_RULE = "ds-no-bare-dialog";
// Raw right drawers are tracked in eslint-rules/right-drawer-baseline.cjs, not
// opted out inline.
const DRAWER_RULE = "ds-no-bare-right-drawer";
const DISABLE = /^eslint-disable(-next-line|-line)?(?:\s+([\s\S]*))?$/;

const walk = (dir) =>
  fs.readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      return entry.name === "node_modules" ? [] : walk(full);
    }
    return /\.[jt]sx?$/.test(entry.name) ? [full] : [];
  });

const reasonOf = (rest) => {
  const match = rest.match(/--\s*ds:\s*(.+)$/);
  return match ? match[1].trim() : null;
};

const allowed = (reason) =>
  Object.keys(ALLOWED_REASONS).some(
    (key) => reason === key || reason.startsWith(`${key} (`),
  );

const problems = [];
let optouts = 0;

for (const file of walk(srcRoot)) {
  const source = fs.readFileSync(file, "utf8");
  if (!source.includes("eslint")) continue;
  const rel = path.relative(srcRoot, file).split(path.sep).join("/");
  const wrapper = dialogWrappers.some((glob) => path.matchesGlob(`src/${rel}`, glob));
  // Read actual comments so multiline rule lists count, but examples in strings don't.
  const { comments } = tsParser.parse(source, {
    filePath: file,
    jsx: true,
    comment: true,
    loc: true,
    // The parser also runs scope analysis, which reads node ranges.
    range: true,
  });
  for (const comment of comments) {
    const text = comment.value.trim();
    const where = `src/${rel}:${comment.loc.start.line}`;
    if (
      !wrapper && comment.type === "Block" &&
      /^eslint\s/.test(text) && text.includes(DIALOG_RULE)
    ) {
      problems.push(`${where}  cannot configure ${DIALOG_RULE} outside a shared dialog wrapper`);
      continue;
    }
    const match = text.match(DISABLE);
    if (!match) continue;
    const [, kind, rest = ""] = match;
    if (!kind && comment.type !== "Block") continue;
    const ruleList = rest.split(/(?:^|\s)--+(?:\s|$)/, 1)[0];
    const rules = ruleList.split(",").map((s) => s.trim()).filter(Boolean);
    if (!wrapper && (!rules.length || rules.includes(DIALOG_RULE))) {
      problems.push(`${where}  cannot disable ${DIALOG_RULE} outside a shared dialog wrapper`);
    }
    if (rules.includes(DRAWER_RULE)) {
      problems.push(`${where}  cannot disable ${DRAWER_RULE}; use SideDrawer (src/components/side-drawer)`);
    }
    if (!rules.includes(STYLE_RULE)) continue;
    const reason = reasonOf(rest);
    if (!kind) {
      if (!WHOLE_FILE_EXCEPTIONS.includes(rel)) {
        problems.push(
          `${where}  turns the design-system rules off for the whole file; opt out per line instead`,
        );
      }
      continue;
    }
    optouts += 1;
    if (!reason) {
      problems.push(
        `${where}  opt-out without a reason; add "-- ds: <reason>"`,
      );
    } else if (!allowed(reason)) {
      problems.push(
        `${where}  "${reason}" isn't an allowed reason (${Object.keys(ALLOWED_REASONS).join(", ")})`,
      );
    }
  }
}

if (optouts > MAX_DS_OPTOUTS) {
  problems.push(
    `${optouts} design-system opt-outs, above the limit of ${MAX_DS_OPTOUTS}. Use a theme token or a shared component instead of a new opt-out.`,
  );
}

for (const p of problems) console.log(p);
console.log(
  `\nds:optouts: ${optouts} opt-out(s), limit ${MAX_DS_OPTOUTS}, ${problems.length} problem(s).`,
);
process.exit(problems.length ? 1 : 0);
