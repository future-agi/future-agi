// the script doors are open by default (SDK_RUN_COMMANDS_PUBLISHED = true),
// serving the published install line; when the publish switch is off, only an
// absolute https URL ending in .whl#sha256=<64 lowercase hex> opens the gate.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  SDK_INSTALL_LINE,
  SDK_RUN_COMMANDS_PUBLISHED,
  SDK_UPLOAD_NEEDS_CLI_LINE,
  sdkCommandsAvailable,
  sdkInstallInfo,
  sdkPrereleaseSource,
} from "../sdkRunner";
import { terminalCommandOf, waitingOf, launchedHowLine } from "../waitingModel";
import {
  cardUnavailableReason,
  isRunnerDoor,
  isSdkDoor,
  stepCard,
  heldEntriesFor,
} from "src/sections/common/RunSources/catalog";

const HEX = "0123456789abcdef".repeat(4);
const URL_OK =
  "https://staging.example/sdk/futureagi-0.8.0rc1-py3-none-any.whl";
const VALID = `${URL_OK}#sha256=${HEX}`;
const NEEDS_CLI =
  "To run from your own code now, pick Your code: its script needs Python 3 and the packages in its install line and uploads the results itself.";

const setRuntime = (v) => {
  window.__FUTURE_AGI_CONFIG__ =
    v === undefined ? {} : { VITE_SDK_PRERELEASE_INSTALL: v };
};
const RUN = "94ef9494-49d7-4f1f-91a6-524e25442d66";
const run = {
  run_id: RUN,
  config: {
    kind: "code",
    framework: { id: "langchain" },
    execution: { mode: "local" },
  },
};

const INVALID = {
  "plain http": `http://staging.example/a.whl#sha256=${HEX}`,
  "git+https": `git+https://staging.example/a.git#sha256=${HEX}`,
  "no .whl": `https://staging.example/a.tar.gz#sha256=${HEX}`,
  "no sha256": URL_OK,
  "short hash": `${URL_OK}#sha256=${HEX.slice(0, 63)}`,
  "long hash": `${URL_OK}#sha256=${HEX}0`,
  "uppercase hash": `${URL_OK}#sha256=${HEX.toUpperCase()}`,
  "a quote": `https://staging.example/a".whl#sha256=${HEX}`,
  "a space": `https://staging.example/a b.whl#sha256=${HEX}`,
  "a semicolon": `https://staging.example/a;rm.whl#sha256=${HEX}`,
  "a dollar": `https://staging.example/$x.whl#sha256=${HEX}`,
  "a newline": `${URL_OK}#sha256=${HEX}\n`,
  "a query": `https://staging.example/a.whl?x=1#sha256=${HEX}`,
  "credentials in the host": `https://u:p@staging.example/a.whl#sha256=${HEX}`,
};

let warn;
beforeEach(() => {
  warn = vi.spyOn(console, "warn").mockImplementation(() => {});
});
afterEach(() => {
  delete window.__FUTURE_AGI_CONFIG__;
  warn.mockRestore();
});

describe("published default state", () => {
  it("opens every door and uses the published install line", () => {
    expect(SDK_RUN_COMMANDS_PUBLISHED).toBe(true);
    expect(sdkCommandsAvailable()).toBe(true);
    expect(isSdkDoor({ door: "code" })).toBe(true);
    expect(isRunnerDoor(stepCard("code"))).toBe(false);
    expect(cardUnavailableReason(stepCard("code"))).toBe(null);
    expect(heldEntriesFor("running")).toEqual([]);
    expect(sdkInstallInfo()).toEqual({ install: SDK_INSTALL_LINE });
    // Even if an old prerelease wheel lingers in runtime config, published wins.
    setRuntime(VALID);
    expect(sdkInstallInfo()).toEqual({ install: SDK_INSTALL_LINE });
  });

  it("gives a waiting run its fagi command, and the full script's run and retry-failed lines", () => {
    const w = waitingOf(run);
    expect(w.command).toContain(`fagi eval run --dataset-id`);
    expect(w.command).toContain(`--run-id ${RUN}`);
    expect(w.standalone.command).toContain("python run_and_upload.py --agent");
    expect(w.standalone.resumeCommand).toContain("--rows failed --run");
    expect(w.unavailable).toBe(null);
    expect(terminalCommandOf(run)).toBe(w.command);
    expect(launchedHowLine([{ mode: "local" }])).toMatch(
      /^Run the command below/,
    );
    const all = JSON.stringify([sdkInstallInfo(), w]);
    expect(all).not.toContain("http://");
    expect(all).not.toContain("FI_ALLOW_INSECURE_HTTP");
  });
});

describe("with the publish switch off and a valid release-candidate source", () => {
  beforeEach(() => setRuntime(VALID));

  it("opens the gate", () => {
    expect(sdkCommandsAvailable({ published: false })).toBe(true);
    expect(sdkPrereleaseSource()).toEqual({ url: VALID, sha256: HEX });
  });
  it("prints the hash-pinned install, the SHA-256, the label and the https line", () => {
    const i = sdkInstallInfo({ published: false });
    expect(i.install).toBe(
      `pip install -U "futureagi @ ${VALID}" fi-instrumentation-otel requests`,
    );
    expect(i.sha256Line).toBe(`SHA-256: ${HEX}`);
    expect(i.label).toBe("Release candidate (0.8.0), staging test build");
    expect(i.httpsLine).toBe(
      "Use the https URL shown; plain http is not supported in this build.",
    );
  });
  it("never shows plain http or insecure guidance", () => {
    const all = JSON.stringify([
      sdkInstallInfo({ published: false }),
      waitingOf(run),
    ]);
    expect(all).not.toContain("http://");
    expect(all).not.toContain("FI_ALLOW_INSECURE_HTTP");
  });
});

describe("with the publish switch off, anything else counts as unset", () => {
  it.each(Object.entries(INVALID))("%s", (_name, value) => {
    setRuntime(value);
    expect(sdkCommandsAvailable({ published: false })).toBe(false);
    expect(sdkPrereleaseSource()).toBe(null);
    expect(sdkInstallInfo({ published: false }).install).toBe(SDK_INSTALL_LINE);
    expect(sdkInstallInfo({ published: false }).label).toBeUndefined();
  });
  it("logs a console warning once for a bad value", () => {
    setRuntime(`http://warn-once.example/a.whl#sha256=${HEX}`);
    sdkCommandsAvailable({ published: false });
    sdkCommandsAvailable({ published: false });
    expect(warn).toHaveBeenCalledTimes(1);
  });
  it("is silent when unset or blank", () => {
    setRuntime(undefined);
    sdkCommandsAvailable({ published: false });
    setRuntime("   ");
    sdkCommandsAvailable({ published: false });
    expect(warn).not.toHaveBeenCalled();
  });
});

describe("with the publish switch off and nothing set", () => {
  beforeEach(() => setRuntime(""));

  it("keeps the gate closed and exposes fallback script guidance while Upload results is offered directly", () => {
    expect(SDK_UPLOAD_NEEDS_CLI_LINE).toBe(NEEDS_CLI);
    expect(sdkCommandsAvailable({ published: false })).toBe(false);
    expect(sdkInstallInfo({ published: false })).toEqual({
      install: SDK_INSTALL_LINE,
    });
    expect(heldEntriesFor("running")).toEqual([]);
  });
});
