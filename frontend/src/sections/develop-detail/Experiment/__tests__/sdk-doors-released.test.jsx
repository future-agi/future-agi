// OME-403: waiting local runs open by default through SDK_RUN_COMMANDS_PUBLISHED
// and print working run_and_upload.py / run_and_upload.ts script commands with
// published install lines; turning the publish switch off still holds the gate.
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

import * as sdkRunner from "../sdkRunner";
import WaitingForResultsPanel from "../WaitingForResultsPanel";
import {
  launchedHowLine,
  terminalCommandOf,
  waitingOf,
} from "../waitingModel";
import {
  heldEntriesFor,
  tileUnavailableReason,
} from "src/sections/common/RunSources/catalog";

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
const HEX = "0123456789abcdef".repeat(4);
const WHEEL = `https://staging.example/sdk/futureagi-0.8.0rc1-py3-none-any.whl#sha256=${HEX}`;
const PY_LOCAL = {
  kind: "code",
  framework: { id: "langchain" },
  execution: { mode: "local" },
  limits: { tries: 1 },
};
const TS_LOCAL = {
  kind: "code",
  framework: { id: "mastra", language: "typescript" },
  execution: { mode: "local" },
  limits: { tries: 1 },
};
const envelope = (result) => ({ status: 200, data: { status: true, result } });
let client;

const tick = async (ms = 10) => {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
};

const setupLaunched = ({ entryId, name, config, lang }) => {
  store.launched = {
    experimentId: "experiment-1",
    datasetName: "Questions",
    examples: 1,
    trials: 1,
    runs: [{ run_id: RUN, label: "#1", name, target_type: "external" }],
    r4: [
      {
        entryId,
        kind: "code",
        mode: "local",
        ...(lang ? { lang } : {}),
        arrival: null,
        config,
      },
    ],
  };
};

beforeEach(() => {
  gate.published = undefined;
  vi.useFakeTimers();
  vi.clearAllMocks();
  focusManager.setFocused(true);
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  setupLaunched({ entryId: "langchain", name: "LangChain", config: PY_LOCAL });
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
  delete window.__FUTURE_AGI_CONFIG__;
  vi.useRealTimers();
});

describe("OME-403: waiting local runs open by default with script commands", () => {
  it("enables SDK_RUN_COMMANDS_PUBLISHED and serves the published Python install line", () => {
    expect(sdkRunner.SDK_RUN_COMMANDS_PUBLISHED).toBe(true);
    expect(sdkRunner.sdkCommandsAvailable()).toBe(true);
    expect(sdkRunner.sdkInstallInfo()).toEqual({
      install: "pip install -U futureagi fi-instrumentation-otel requests",
    });
  });

  it("builds working Python script commands for a waiting local run and renders them", async () => {
    const created = { run_id: RUN, label: "#1", config: PY_LOCAL };
    const wait = waitingOf(created, {
      entryId: "langchain",
      mode: "local",
      config: PY_LOCAL,
    });
    expect(wait.command).toMatch(
      new RegExp(`^python run_and_upload\\.py --agent \\S+ --run ${RUN}$`),
    );
    expect(wait.resumeCommand).toMatch(
      new RegExp(
        `^python run_and_upload\\.py --agent \\S+ --rows failed --run ${RUN}$`,
      ),
    );
    expect(wait.unavailable).toBeNull();
    expect(terminalCommandOf(created)).toBe(wait.command);

    render(
      <QueryClientProvider client={client}>
        <WaitingForResultsPanel launched={store.launched} onDone={vi.fn()} />
      </QueryClientProvider>,
    );
    await tick();

    expect(screen.queryByTestId("run-command-unavailable")).toBeNull();
    expect(screen.getByTestId("run-command-line").textContent).toContain(
      `python run_and_upload.py --agent`,
    );
    expect(screen.getByTestId("resume-command-line").textContent).toContain(
      `--rows failed --run ${RUN}`,
    );
    expect(screen.getByTestId("run-install-line").textContent).toContain(
      "pip install -U futureagi fi-instrumentation-otel requests",
    );
    const body = document.body.textContent;
    expect(body).not.toContain("futureagi-py");
    expect(body).not.toContain("futureagi[experiments]");
    expect(body).not.toContain("0.9.0");
    expect(body).not.toContain("0.4.0");
    expect(body).not.toMatch(/Future AGI SDK installed/i);
  });

  it("builds working TypeScript script commands and npm install line for a TypeScript framework run", async () => {
    setupLaunched({
      entryId: "mastra",
      name: "Mastra",
      config: TS_LOCAL,
      lang: "typescript",
    });
    const created = { run_id: RUN, label: "#1", config: TS_LOCAL };
    const wait = waitingOf(created, {
      entryId: "mastra",
      mode: "local",
      lang: "typescript",
      config: TS_LOCAL,
    });
    expect(wait.command).toMatch(
      new RegExp(`^npx tsx run_and_upload\\.ts --agent \\S+ --run ${RUN}$`),
    );
    expect(wait.resumeCommand).toMatch(
      new RegExp(
        `^npx tsx run_and_upload\\.ts --agent \\S+ --rows failed --run ${RUN}$`,
      ),
    );

    render(
      <QueryClientProvider client={client}>
        <WaitingForResultsPanel launched={store.launched} onDone={vi.fn()} />
      </QueryClientProvider>,
    );
    await tick();

    expect(screen.getByTestId("run-command-line").textContent).toContain(
      "npx tsx run_and_upload.ts --agent",
    );
    const install = screen.getByTestId("run-install-line").textContent;
    expect(install).toContain("npm i @traceai/fi-core");
    expect(install).not.toContain("@future-agi/sdk");
    expect(install).not.toContain("0.4.0");
  });

  it("words the waiting drawer guidance as the script", () => {
    const line = launchedHowLine([{ mode: "local" }]);
    expect(line).toMatch(/^Run the script below on your machine/);
    expect(line).not.toMatch(/SDK runner|futureagi-py/);
  });
});

describe("OME-403: gate still holds when the publish switch is off", () => {
  beforeEach(() => {
    gate.published = false;
  });

  it("holds local waiting runs and Upload results when the switch is off without a prerelease wheel", async () => {
    expect(sdkRunner.sdkCommandsAvailable()).toBe(false);
    const upload = heldEntriesFor("running").find((e) => e.id === "upload");
    expect(tileUnavailableReason(upload)).toBe(
      sdkRunner.SDK_UPLOAD_NEEDS_CLI_LINE,
    );

    const created = { run_id: RUN, label: "#1", config: PY_LOCAL };
    const wait = waitingOf(created, {
      entryId: "langchain",
      mode: "local",
      config: PY_LOCAL,
    });
    expect(wait.command).toBeNull();
    expect(wait.unavailable).toBe(sdkRunner.SDK_UPLOAD_NEEDS_CLI_LINE);

    render(
      <QueryClientProvider client={client}>
        <WaitingForResultsPanel launched={store.launched} onDone={vi.fn()} />
      </QueryClientProvider>,
    );
    await tick();

    expect(screen.queryByTestId("run-command-line")).toBeNull();
    expect(screen.getByTestId("run-command-unavailable").textContent).toContain(
      sdkRunner.SDK_UPLOAD_NEEDS_CLI_LINE,
    );
  });

  it("still opens the gate with a hash-pinned https prerelease wheel when the switch is off", () => {
    window.__FUTURE_AGI_CONFIG__ = { VITE_SDK_PRERELEASE_INSTALL: WHEEL };
    expect(sdkRunner.sdkCommandsAvailable()).toBe(true);
    const info = sdkRunner.sdkInstallInfo();
    expect(info.install).toBe(
      `pip install -U "futureagi @ ${WHEEL}" fi-instrumentation-otel requests`,
    );
    expect(info.sha256Line).toBe(`SHA-256: ${HEX}`);
    expect(info.label).toBe(sdkRunner.SDK_RC_LABEL);
    expect(info.httpsLine).toBe(sdkRunner.SDK_RC_HTTPS_LINE);
  });
});
