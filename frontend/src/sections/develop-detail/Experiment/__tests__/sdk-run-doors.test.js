// OME-403: the script run, waiting-run and upload doors are controlled by one
// publish switch (sdkRunner.js, default true). Switch on: each door opens its
// working run_and_upload script flow. Switch off: Your code falls back to
// YourCodeRunnerPanel and every other door holds with the fallback guidance.
import { beforeEach, describe, expect, it, vi } from "vitest";

const sw = vi.hoisted(() => ({ on: true, realPublished: false }));
vi.mock("../sdkRunner", async (importOriginal) => {
  const real = await importOriginal();
  sw.realPublished = real.SDK_RUN_COMMANDS_PUBLISHED;
  return {
    ...real,
    get SDK_RUN_COMMANDS_PUBLISHED() {
      return sw.on;
    },
    sdkCommandsAvailable: () => sw.on,
    sdkInstallInfo: () => ({ install: real.SDK_INSTALL_LINE }),
  };
});
vi.mock("src/launch/launchSwitch", async (importOriginal) => ({
  ...(await importOriginal()),
  isSurfaceShown: () => true,
}));

import {
  SDK_RUN_COMMANDS_MIN_VERSION,
  SDK_INSTALL_LINE,
  sdkRunCodeCommand,
  sdkWaitingRunCommands,
  sdkUploadCommand,
  UPLOAD_LINE_FIELDS,
} from "../sdkRunner";
import { terminalCommandOf, waitingOf } from "../waitingModel";
import {
  cardUnavailableReason,
  catalogEntry,
  heldEntriesFor,
  isOffered,
  isRunnerDoor,
  isSdkDoor,
  stepCard,
  tileUnavailableReason,
} from "src/sections/common/RunSources/catalog";

const NEEDS_CLI =
  "To run from your own code now, pick Your code: its script needs Python 3 and the packages in its install line and uploads the results itself.";
const RUN = "94ef9494-49d7-4f1f-91a6-524e25442d66";
const CODE_RUN = {
  run_id: RUN,
  label: "#1",
  trials: 1,
  config: {
    kind: "code",
    framework: { id: "langgraph" },
    execution: { mode: "local" },
  },
};

beforeEach(() => {
  sw.on = true;
});

describe("the publish switch", () => {
  it("OME-403: defaults to published and uses the published install line", () => {
    expect(sw.realPublished).toBe(true);
    expect(SDK_RUN_COMMANDS_MIN_VERSION).toBe("0.8.0");
    expect(SDK_INSTALL_LINE).toBe(
      "pip install -U futureagi fi-instrumentation-otel requests",
    );
  });
});

describe("command shapes", () => {
  it("run: invokes run_and_upload.py or run_and_upload.ts with --agent and optional --run", () => {
    expect(sdkRunCodeCommand()).toBe(
      "python run_and_upload.py --agent agent.py:target",
    );
    expect(
      sdkRunCodeCommand({ target: "agent.py:graph", runId: RUN }),
    ).toBe(`python run_and_upload.py --agent agent.py:graph --run ${RUN}`);
    expect(sdkRunCodeCommand({ lang: "typescript" })).toBe(
      "npx tsx run_and_upload.ts --agent src/app.ts:target",
    );
  });
  it("waiting run: script run line and retry-failed line for Python and TypeScript", () => {
    expect(sdkWaitingRunCommands({ runId: RUN })).toEqual({
      run: `python run_and_upload.py --agent agent.py:target --run ${RUN}`,
      resume: `python run_and_upload.py --agent agent.py:target --rows failed --run ${RUN}`,
    });
    expect(
      sdkWaitingRunCommands({ runId: RUN, target: "agent.py:graph" }).run,
    ).toBe(`python run_and_upload.py --agent agent.py:graph --run ${RUN}`);
    expect(
      sdkWaitingRunCommands({
        runId: RUN,
        target: "src/agent.ts:agent",
        lang: "typescript",
      }),
    ).toEqual({
      run: `npx tsx run_and_upload.ts --agent src/agent.ts:agent --run ${RUN}`,
      resume: `npx tsx run_and_upload.ts --agent src/agent.ts:agent --rows failed --run ${RUN}`,
    });
  });
  it("upload: invokes the script and preserves upload row field names", () => {
    expect(sdkUploadCommand()).toBe(
      "python run_and_upload.py --agent agent.py:target",
    );
    expect(sdkUploadCommand({ lang: "typescript", runId: RUN })).toBe(
      `npx tsx run_and_upload.ts --agent src/app.ts:target --run ${RUN}`,
    );
    expect(UPLOAD_LINE_FIELDS).toEqual([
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
  });
});

describe("switch on: every door offers its script command", () => {
  beforeEach(() => {
    sw.on = true;
  });
  it("a waiting run prints run and retry-failed forms for its run id", () => {
    const wait = waitingOf(CODE_RUN, { entryId: "langgraph", mode: "local" });
    expect(wait.command).toMatch(
      new RegExp(`^python run_and_upload\\.py --agent \\S+ --run ${RUN}$`),
    );
    expect(wait.resumeCommand).toBe(
      wait.command.replace("--run", "--rows failed --run"),
    );
    expect(wait.unavailable).toBeNull();
    expect(terminalCommandOf(CODE_RUN)).toBe(wait.command);
  });
  it("the Your code card and the Upload results tile can be picked", () => {
    expect(cardUnavailableReason(stepCard("code"))).toBeNull();
    expect(isSdkDoor(stepCard("code"))).toBe(true);
    expect(isRunnerDoor(stepCard("code"))).toBe(false);
    const upload = catalogEntry("upload");
    expect(tileUnavailableReason(upload)).toBeNull();
  });
  it("the Traces tile is not held and the other held cards stay greyed", () => {
    // Traces I already have is a real run source: offered, not held.
    expect(heldEntriesFor("running").some((e) => e.id === "traces")).toBe(
      false,
    );
    expect(isOffered("traces")).toBe(true);
    const traces = catalogEntry("traces");
    expect(traces).not.toBeNull();
    expect(tileUnavailableReason(traces)).not.toBe(
      "Not available in this release",
    );
    expect(cardUnavailableReason(stepCard("harness"))).toBeNull();
    // Voice agent is offered too; without a server report it waits on this deployment, not on a release.
    expect(cardUnavailableReason(stepCard("voice"))).not.toBe(
      "Not available in this release",
    );
  });
});

describe("switch off: gate holds Upload results and waiting runs while Your code falls back", () => {
  beforeEach(() => {
    sw.on = false;
  });
  it("a waiting run holds with guidance and prints no command", () => {
    const wait = waitingOf(CODE_RUN, { entryId: "langgraph", mode: "local" });
    expect(wait.command).toBeNull();
    expect(wait.resumeCommand ?? null).toBeNull();
    expect(wait.unavailable).toBe(NEEDS_CLI);
  });
  it("the Your code card opens its fallback panel; Upload results is offered directly", () => {
    expect(cardUnavailableReason(stepCard("code"))).toBeNull();
    expect(isRunnerDoor(stepCard("code"))).toBe(true);
    expect(isSdkDoor(stepCard("code"))).toBe(false);
    expect(heldEntriesFor("running")).toEqual([]);
    expect(isOffered("upload")).toBe(true);
    expect(tileUnavailableReason(catalogEntry("upload"))).toBeNull();
  });
});
