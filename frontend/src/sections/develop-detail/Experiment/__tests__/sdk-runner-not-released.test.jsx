// OME-403: by default SDK_RUN_COMMANDS_PUBLISHED is true so waiting local runs
// print the working run_and_upload.py script command and published install line.
// When the publish switch is turned off, the gate still holds and shows the
// fallback Your code script guidance (or opens with a hash-pinned RC wheel).
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen } from "@testing-library/react";
import {
  QueryClient,
  QueryClientProvider,
  focusManager,
} from "@tanstack/react-query";
import axios from "src/utils/axios";

const gate = vi.hoisted(() => ({ published: undefined }));
vi.mock("../sdkRunner", async (importOriginal) => {
  const real = await importOriginal();
  const opts = () =>
    gate.published === undefined ? undefined : { published: gate.published };
  return {
    ...real,
    sdkCommandsAvailable: () => real.sdkCommandsAvailable(opts()),
    sdkInstallInfo: () => real.sdkInstallInfo(opts()),
  };
});

import WaitingForResultsPanel from "../WaitingForResultsPanel";
import { SDK_INSTALL_LINE } from "../sdkRunner";
import {
  launchedHowLine,
  terminalCommandOf,
  terminalRunOf,
  waitingOf,
} from "../waitingModel";

const { store, navigate } = vi.hoisted(() => ({
  store: {},
  navigate: vi.fn(),
}));
vi.mock("react-router", () => ({
  useNavigate: () => navigate,
  useParams: () => ({ dataset: "dataset-1" }),
}));
vi.mock("../../states", () => ({
  useRunExperimentStore: { getState: () => store },
}));
vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
    put: vi.fn(),
    patch: vi.fn(),
    delete: vi.fn(),
  },
  endpoints: {
    develop: {
      r4: { runActivity: (id) => `/model-hub/r4/runs/${id}/activity/` },
      experiment: {
        getExperimentDetails: (id) => `/model-hub/experiments/v2/${id}/`,
      },
    },
  },
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/RunSources/SourceLogo", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/RunSources/PathTabs", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Datasets/datasetKind", () => ({
  useDatasetKind: () => ({ kind: "text" }),
}));
vi.mock("../ExperimentFormContext", () => ({
  useExperimentForm: () => ({ evalCount: 0 }),
}));
/* eslint-disable react/prop-types */
vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => <>{children}</>,
}));
vi.mock("src/sections/common/ux/CopyButton", () => ({
  default: ({ value }) => (
    <button type="button" data-testid="copy-command" data-value={value}>
      Copy command
    </button>
  ),
}));
vi.mock("src/sections/common/RunSources/ScriptBlock", () => ({
  default: ({ text }) => <pre>{text}</pre>,
}));
/* eslint-enable react/prop-types */

const RUN = "94ef9494-49d7-4f1f-91a6-524e25442d66";
const RUN_URL = `/model-hub/experiment-runs/${RUN}/`;
const LINE =
  "To run from your own code now, pick Your code: its script needs Python 3 and the packages in its install line and uploads the results itself.";
const DOCS_URL =
  "https://github.com/future-agi/future-agi/blob/main/docs/experiments/your-code.md";
const CODE_LOCAL = {
  kind: "code",
  framework: { id: "langchain" },
  execution: { mode: "local" },
  limits: { tries: 3, concurrency: 2, timeout_s: 90 },
  row_labels: ["T2", "T5"],
};
const envelope = (result) => ({ status: 200, data: { status: true, result } });
let client;

const tick = async (ms = 10) => {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
};

beforeEach(() => {
  gate.published = undefined;
  vi.useFakeTimers();
  vi.clearAllMocks();
  focusManager.setFocused(true);
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  store.launched = {
    experimentId: "experiment-1",
    datasetName: "Questions",
    examples: 1,
    trials: 1,
    runs: [
      { run_id: RUN, label: "#1", name: "LangChain", target_type: "external" },
    ],
    r4: [
      {
        entryId: "langchain",
        kind: "code",
        mode: "local",
        arrival: null,
        config: CODE_LOCAL,
      },
    ],
  };
  store.setLaunched = vi.fn((value) => {
    store.launched = value;
  });
  const run = {
    id: RUN,
    status: "draft",
    plan_size: 1,
    completed_at: null,
    item_counts: {
      not_started: 1,
      pending: 0,
      running: 0,
      completed: 0,
      failed: 0,
      skipped: 0,
    },
  };
  axios.get.mockImplementation(async (url) => {
    if (url === RUN_URL) return envelope(run);
    if (url.startsWith(`${RUN_URL}items/?`))
      return envelope({
        run_id: RUN,
        run_status: run.status,
        items: [],
        total: 0,
        limit: 20,
        offset: 0,
        has_more: false,
      });
    throw new Error(`Unexpected read: ${url}`);
  });
});
afterEach(() => {
  cleanup();
  client.clear();
  focusManager.setFocused(undefined);
  vi.useRealTimers();
});

describe("OME-403: released default prints working script commands and never `futureagi run`", () => {
  const created = { run_id: RUN, label: "#1", trials: 3, config: CODE_LOCAL };

  it("a created local code run builds the script run and retry-failed lines", () => {
    const wait = waitingOf(created, {
      entryId: "langchain",
      mode: "local",
      config: CODE_LOCAL,
    });
    expect(wait.mode).toBe("local");
    expect(wait.title).toBe("#1 waits for your terminal");
    expect(wait.simulate?.label).toBe("Simulate your terminal");
    expect(wait.command).toMatch(
      new RegExp(`^python run_and_upload\\.py --agent \\S+ --run ${RUN}$`),
    );
    expect(wait.resumeCommand).toMatch(
      new RegExp(
        `^python run_and_upload\\.py --agent \\S+ --rows failed --run ${RUN}$`,
      ),
    );
    expect(wait.unavailable).toBeNull();
    expect(terminalRunOf(created)?.command).toBe(wait.command);
    expect(terminalCommandOf(created)).toBe(wait.command);
    expect(launchedHowLine([{ mode: "local" }])).toMatch(
      /^Run the script below on your machine/,
    );
  });

  it("the waiting panel renders the script command and published install line", async () => {
    render(
      <QueryClientProvider client={client}>
        <WaitingForResultsPanel launched={store.launched} onDone={vi.fn()} />
      </QueryClientProvider>,
    );
    await tick();
    expect(document.body.textContent).not.toMatch(/futureagi run|futureagi-py/);
    expect(screen.queryByTestId("run-command-unavailable")).toBeNull();
    expect(screen.getByTestId("run-command-line").textContent).toContain(
      `python run_and_upload.py --agent`,
    );
    expect(
      screen.getByTestId("run-install-line").querySelector("code")?.textContent,
    ).toBe(SDK_INSTALL_LINE);
    expect(screen.getByTestId("local-run-waiting").textContent).toContain(
      "#1 · LangChain",
    );
    expect(screen.getByTestId("persisted-run-progress").textContent).toContain(
      "0 of 1",
    );
    expect(screen.getByRole("button", { name: "Done" })).toBeTruthy();
  });
});

describe("publish switch off: gate still holds with no script command", () => {
  const created = { run_id: RUN, label: "#1", trials: 3, config: CODE_LOCAL };
  beforeEach(() => {
    gate.published = false;
  });

  it("a created local code run has no command and says what it needs", () => {
    const wait = waitingOf(created, {
      entryId: "langchain",
      mode: "local",
      config: CODE_LOCAL,
    });
    expect(wait.mode).toBe("local");
    expect(wait.title).toBe("#1 waits for your terminal");
    expect(wait.simulate?.label).toBe("Simulate your terminal");
    expect(wait.command).toBeNull();
    expect(wait.unavailable).toBe(LINE);
    expect(waitingOf(created).command).toBeNull();
    expect(waitingOf(created).unavailable).toBe(LINE);
    expect(terminalRunOf(created)).toBeNull();
    expect(terminalCommandOf(created)).toBeNull();
  });

  it("runs that never printed a terminal command gain no line", () => {
    expect(waitingOf({ ...created, run_id: null }).unavailable).toBeFalsy();
    for (const mode of ["ci", "sandbox", "upload"]) {
      const wait = waitingOf({
        ...created,
        config: { ...CODE_LOCAL, execution: { mode } },
      });
      expect(wait.unavailable).toBeFalsy();
    }
  });

  it("the drawer's line under its title promises no script below when held", () => {
    const line = launchedHowLine([{ mode: "local" }]);
    expect(line).not.toMatch(/script below/);
    expect(line).toContain(LINE);
    expect(line).not.toMatch(/\.\. /);
    expect(launchedHowLine([{ mode: "ci" }])).toMatch(/^Commit the workflow/);
  });

  it("the waiting panel prints no futureagi run line and shows the line in its place", async () => {
    render(
      <QueryClientProvider client={client}>
        <WaitingForResultsPanel launched={store.launched} onDone={vi.fn()} />
      </QueryClientProvider>,
    );
    await tick();
    expect(document.body.textContent).not.toMatch(/futureagi run/);
    expect(screen.queryByTestId("run-command-line")).toBeNull();
    const copied = screen
      .queryAllByTestId("copy-command")
      .map((b) => b.getAttribute("data-value") ?? "");
    expect(copied.filter((v) => /futureagi/.test(v))).toEqual([]);
    expect(screen.getByTestId("run-command-unavailable").textContent).toContain(
      "Run command",
    );
    expect(screen.getByText(LINE)).toBeTruthy();
    expect(
      screen.getByRole("link", { name: "How Your code works" }),
    ).toHaveAttribute("href", DOCS_URL);
    // Nothing else on the panel goes: the run, its progress and Done stay.
    expect(screen.getByTestId("local-run-waiting").textContent).toContain(
      "#1 · LangChain",
    );
    expect(screen.getByTestId("persisted-run-progress").textContent).toContain(
      "0 of 1",
    );
    expect(screen.getByRole("button", { name: "Done" })).toBeTruthy();
  });
});

describe("the waiting panel with the switch off and a hash-pinned release-candidate wheel set", () => {
  const HEX = "ab12cd34".repeat(8);
  const WHEEL = `https://staging.example/sdk/futureagi-0.8.0rc1-py3-none-any.whl#sha256=${HEX}`;
  beforeEach(() => {
    gate.published = false;
  });
  afterEach(() => {
    delete window.__FUTURE_AGI_CONFIG__;
  });

  it("prints the run line, the pinned install, the SHA-256, the label and the https line", async () => {
    window.__FUTURE_AGI_CONFIG__ = { VITE_SDK_PRERELEASE_INSTALL: WHEEL };
    render(
      <QueryClientProvider client={client}>
        <WaitingForResultsPanel launched={store.launched} onDone={vi.fn()} />
      </QueryClientProvider>,
    );
    await tick();
    expect(screen.queryByTestId("run-command-unavailable")).toBeNull();
    expect(screen.getByTestId("run-install-line").textContent).toContain(
      `pip install -U "futureagi @ ${WHEEL}" fi-instrumentation-otel requests`,
    );
    expect(screen.getByTestId("run-install-sha256").textContent).toBe(
      `SHA-256: ${HEX}`,
    );
    expect(screen.getByTestId("run-install-rc-label").textContent).toBe(
      "Release candidate (0.8.0), staging test build",
    );
    expect(screen.getByTestId("run-install-https").textContent).toBe(
      "Use the https URL shown; plain http is not supported in this build.",
    );
    expect(document.body.textContent).not.toContain("http://");
    expect(document.body.textContent).not.toContain("FI_ALLOW_INSECURE_HTTP");
  });
});
