import {
  CLI_INSTALL,
  cliCommands,
  shortScript,
  shortWayFor,
} from "src/sections/common/RunSources/snippets/sdkShort";

// every script door (the Your code card, a waiting run's local
// command, the Upload results tile) follows this one switch. Each door shows
// the short ways first (`fagi` commands, the SDK snippet, a notebook:
// RunSources/snippets/sdkShort.js) and keeps the full generated scripts
// (run_and_upload.py / run_and_upload.ts) one click behind them. Those call
// the /model-hub/experiment-runs/ REST routes directly and install packages
// published today, so SDK_RUN_COMMANDS_PUBLISHED is true. The short ways need
// newer releases than the ones named in sdkShort.js (CLI_NEEDS and its
// neighbours), and the doors say so.
//
// Keep the gate intact: if SDK_RUN_COMMANDS_PUBLISHED is set to false, Your
// code falls back to YourCodeRunnerPanel (SDK_NOT_PUBLISHED_LINE), the other
// doors hold with SDK_UPLOAD_NEEDS_CLI_LINE, and a staging build may still
// open them with a hash-pinned release-candidate wheel
// (VITE_SDK_PRERELEASE_INSTALL: an absolute https URL ending in
// .whl#sha256=<64 lowercase hex>).
// Ask sdkCommandsAvailable(), never the constant, whether the doors are open.
export const SDK_RUN_COMMANDS_MIN_VERSION = "0.8.0";
export const SDK_RUN_COMMANDS_PUBLISHED = true;

// What the full generated script imports besides the SDK.
const RUNNER_PACKAGES = " fi-instrumentation-otel requests";
/** Shown with every command of the full Python script. */
export const SDK_INSTALL_LINE = `pip install -U futureagi${RUNNER_PACKAGES}`;
/** What the fallback Your code panel says when the publish switch is off. */
export const SDK_NOT_PUBLISHED_LINE =
  "Run an experiment here in Future AGI, or run your own code with the CLI or the SDK below. Each uploads the results itself.";
/** The fallback panel's line when no in-product run can be offered here. */
export const SDK_RUNNER_ONLY_LINE =
  "Run your own code with the CLI or the SDK below. Each uploads the results itself.";
/** What every other held door says when the publish switch is off. */
export const SDK_UPLOAD_NEEDS_CLI_LINE =
  "To run from your own code now, pick Your code: its script needs Python 3 and the packages in its install line and uploads the results itself.";
/** The Your code docs page, and its link text. */
export const YOUR_CODE_DOCS_URL =
  "https://github.com/future-agi/future-agi/blob/main/docs/experiments/your-code.md";
export const YOUR_CODE_DOCS_TEXT = "How Your code works";
/** Its section for administrators (opening the SDK doors on a deployment). */
export const YOUR_CODE_ADMIN_URL = `${YOUR_CODE_DOCS_URL}#for-administrators`;
export const SDK_RC_LABEL = "Release candidate (0.8.0), staging test build";
export const SDK_RC_HTTPS_LINE =
  "Use the https URL shown; plain http is not supported in this build.";

// https, a plain host (no credentials), a path of safe characters ending in
// .whl, then #sha256= and exactly 64 lowercase hex characters. Nothing else:
// no query, no whitespace, quotes, backticks, $ ; | & < > ( ) or newline.
const RC_PATTERN =
  /^https:\/\/[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::\d{1,5})?(?:\/[A-Za-z0-9._~%+@:=,-]+)*\/[A-Za-z0-9._~%+@:=,-]*\.whl#sha256=([0-9a-f]{64})$/;

const warned = new Set();

/**
 * The configured release-candidate wheel as `{ url, sha256 }`, or null when it
 * is unset, blank or not the one valid shape (a bad value warns once).
 * Read at call time: window.__FUTURE_AGI_CONFIG__ first, then the build.
 */
export function sdkPrereleaseSource() {
  const NAME = "VITE_SDK_PRERELEASE_INSTALL";
  const runtime =
    (typeof window !== "undefined" && window.__FUTURE_AGI_CONFIG__) || {};
  const fromRuntime = runtime[NAME];
  const raw =
    typeof fromRuntime === "string" && fromRuntime.trim()
      ? fromRuntime
      : import.meta.env?.[NAME];
  if (typeof raw !== "string" || !raw.trim()) return null;
  const m = RC_PATTERN.exec(raw);
  if (!m) {
    if (!warned.has(raw)) {
      warned.add(raw);
      // eslint-disable-next-line no-console
      console.warn(
        `${NAME} ignored: it must be an https URL ending in .whl#sha256=<64 lowercase hex>.`,
      );
    }
    return null;
  }
  return { url: raw, sha256: m[1] };
}

/** True when the script doors are open: published, or a valid release candidate. */
export function sdkCommandsAvailable({
  published = SDK_RUN_COMMANDS_PUBLISHED,
} = {}) {
  return published === true || sdkPrereleaseSource() !== null;
}

/**
 * The install lines for the open doors: `{ install }` once published (or with
 * no valid release candidate), plus `sha256Line`, `label` and `httpsLine`
 * when the release-candidate wheel opened them.
 */
export function sdkInstallInfo({
  published = SDK_RUN_COMMANDS_PUBLISHED,
} = {}) {
  const rc = published === true ? null : sdkPrereleaseSource();
  if (!rc) return { install: SDK_INSTALL_LINE };
  return {
    install: `pip install -U "futureagi @ ${rc.url}"${RUNNER_PACKAGES}`,
    sha256Line: `SHA-256: ${rc.sha256}`,
    label: SDK_RC_LABEL,
    httpsLine: SDK_RC_HTTPS_LINE,
  };
}
/**
 * The same install without the packages only the full script imports: what
 * the SDK snippet, the short script and the notebook need.
 */
export function sdkShortInstall(info = sdkInstallInfo()) {
  return { ...info, install: info.install.replace(RUNNER_PACKAGES, "") };
}

/** Where the SDK and the scripts read their credentials from. */
export const SDK_CREDENTIALS_LINE =
  "Set FI_API_KEY and FI_SECRET_KEY (and FI_BASE_URL for self-hosted installs) in your environment first.";

const PY_TARGET = "agent.py:target";
const TS_TARGET = "src/app.ts:target";

/** The keys an uploaded line may carry (the first of the first three names its row). */
export const UPLOAD_LINE_FIELDS = Object.freeze([
  "example_id",
  "id",
  "number",
  "trial",
  "output",
  "error",
  "latency_ms",
  "cost_usd",
  "trace_id",
  "scores",
]);
export const UPLOAD_LINE_FORMAT =
  "One JSON object per line. Each line names its row (example_id, id or number) and may carry trial, output, error, latency_ms, cost_usd, trace_id and scores.";

const word = (v) => {
  const s = String(v);
  return /^[A-Za-z0-9_.:/=@%+-]+$/.test(s)
    ? s
    : `'${s.replace(/'/g, `'\\''`)}'`;
};
const flag = (out, name, value) => {
  if (value != null && String(value) !== "") out.push(name, word(value));
};
const scriptHead = (lang) =>
  lang === "typescript"
    ? "npx tsx run_and_upload.ts"
    : "python run_and_upload.py";
const defaultTarget = (lang) => (lang === "typescript" ? TS_TARGET : PY_TARGET);

/** `python run_and_upload.py --agent TARGET [--run RUN_ID] [--rows ...] [--trials N]` (or TS). */
export function sdkRunCodeCommand({
  target,
  runId,
  rows,
  trials,
  lang = "python",
} = {}) {
  const out = [
    scriptHead(lang),
    "--agent",
    word(target || defaultTarget(lang)),
  ];
  flag(out, "--run", runId);
  const rowList = (rows ?? [])
    .map((r) => String(r ?? "").trim())
    .filter(Boolean);
  if (rowList.length) flag(out, "--rows", rowList.join(","));
  const nTrials = Math.trunc(Number(trials));
  if (Number.isFinite(nTrials) && nTrials > 1)
    flag(out, "--trials", String(nTrials));
  return out.join(" ");
}

/**
 * How a waiting run is started the short way: `fagi eval run … --run-id <id>`
 * for a Python agent, or the short SDK script where the CLI cannot do it (a
 * TypeScript agent, several tries, picked rows). The script has the run's id
 * inside, so its command names none.
 * @param {{runId: string, datasetId?: string, experimentId?: string,
 *   lang?: string, tries?: number, rowIds?: string[]}} p
 * @returns {{way: "cli"|"script", command: string, install: string,
 *   fileName: string|null}}
 */
export function sdkWaitingShortCommand({ lang = "python", ...ids } = {}) {
  if (shortWayFor({ lang, ...ids }) === "cli")
    return {
      way: "cli",
      command: cliCommands(ids).local,
      install: CLI_INSTALL,
      fileName: null,
    };
  const script = shortScript({ lang, ...ids });
  return {
    way: "script",
    command: script.runCommand,
    install: lang === "typescript" ? script.install : sdkShortInstall().install,
    fileName: script.fileName,
  };
}

/**
 * The full script's two lines for a waiting run: start it, and retry only
 * its failed rows (which the short ways cannot do).
 */
export function sdkWaitingRunCommands({ target, runId, lang = "python" } = {}) {
  const t = word(target || defaultTarget(lang));
  const head = scriptHead(lang);
  return {
    run: `${head} --agent ${t} --run ${word(runId)}`,
    resume: `${head} --agent ${t} --rows failed --run ${word(runId)}`,
  };
}

/** `python run_and_upload.py --agent TARGET [--run RUN_ID] [--rows ...] [--trials N]` (or TS). */
export function sdkUploadCommand({
  target,
  runId,
  rows,
  trials,
  lang = "python",
} = {}) {
  const out = [
    scriptHead(lang),
    "--agent",
    word(target || defaultTarget(lang)),
  ];
  flag(out, "--run", runId);
  const rowList = (rows ?? [])
    .map((r) => String(r ?? "").trim())
    .filter(Boolean);
  if (rowList.length) flag(out, "--rows", rowList.join(","));
  const nTrials = Math.trunc(Number(trials));
  if (Number.isFinite(nTrials) && nTrials > 1)
    flag(out, "--trials", String(nTrials));
  return out.join(" ");
}
