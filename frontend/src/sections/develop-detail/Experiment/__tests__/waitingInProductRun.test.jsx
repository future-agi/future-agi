// WaitingForResultsPanel renders the working script commands and
// published install line by default (SDK_RUN_COMMANDS_PUBLISHED = true), and
// keeps the fallback Your code script guidance (with no PyPI dead-end copy and
// no Run an experiment here action) when the publish switch is turned off.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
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

const { store, navigate, downloadText } = vi.hoisted(() => ({
  downloadText: vi.fn(),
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
  default: ({ text }) => (
    <pre>
      {text}
      <button type="button" data-testid="copy-command" data-value={text} />
    </pre>
  ),
  downloadText,
}));
/* eslint-enable react/prop-types */

const RUN = "94ef9494-49d7-4f1f-91a6-524e25442d66";
const RUN_URL = `/model-hub/experiment-runs/${RUN}/`;
const CODE_LOCAL = {
  kind: "code",
  framework: { id: "langchain" },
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

describe("WaitingForResultsPanel command guidance", () => {
  it("renders the fagi command and its install line by default, with no Run an experiment here action", async () => {
    render(
      <QueryClientProvider client={client}>
        <WaitingForResultsPanel launched={store.launched} onDone={vi.fn()} />
      </QueryClientProvider>,
    );
    await tick();

    expect(screen.queryByTestId("run-command-unavailable")).toBeNull();
    expect(screen.getByTestId("run-command-line").textContent).toBe(
      `fagi eval run --dataset-id dataset-1 --run-id ${RUN} agent.py:target`,
    );
    expect(screen.getByTestId("run-install-line").textContent).toBe(
      "npm i -g @future-agi/cli",
    );
    expect(screen.getByTestId("run-python-install-line").textContent).toBe(
      "pip install -U futureagi",
    );
    // files are offered, and the full script waits in a closed section
    expect(screen.getByTestId("run-download-script")).toBeEnabled();
    expect(screen.getByTestId("run-download-notebook")).toBeEnabled();
    expect(document.body.textContent).not.toContain("run_and_upload");
    fireEvent.click(screen.getByTestId("run-standalone-toggle"));
    expect(screen.getByTestId("run-standalone-install").textContent).toBe(
      "pip install -U futureagi fi-instrumentation-otel requests",
    );
    expect(screen.getByTestId("run-standalone-command").textContent).toContain(
      `python run_and_upload.py --agent agent.py:agent --run ${RUN}`,
    );
    expect(screen.getByTestId("resume-command-line").textContent).toContain(
      `--rows failed --run ${RUN}`,
    );
    expect(document.body.textContent).not.toMatch(
      /isn't on PyPI yet|\bPyPI\b/i,
    );
    expect(
      screen.queryByRole("button", { name: /Run an experiment here/i }),
    ).toBeNull();
    expect(screen.getByRole("button", { name: "Done" })).toBeInTheDocument();
  });

  it("keeps only the Your code guidance on WaitingForResultsPanel when the publish switch is off", async () => {
    gate.published = false;
    render(
      <QueryClientProvider client={client}>
        <WaitingForResultsPanel launched={store.launched} onDone={vi.fn()} />
      </QueryClientProvider>,
    );
    await tick();

    const block = screen.getByTestId("run-command-unavailable");
    expect(block.textContent).not.toMatch(/isn't on PyPI yet/i);
    expect(block.textContent).not.toMatch(/\bPyPI\b/i);
    expect(block.textContent).not.toMatch(/Run an experiment here/i);
    expect(screen.queryByTestId("run-command-in-app-link")).toBeNull();
    expect(
      screen.queryByRole("button", { name: /Run an experiment here/i }),
    ).toBeNull();

    expect(block.textContent).toContain(
      "pick Your code: its script needs Python 3 and the packages in its install line and uploads the results itself",
    );
    expect(
      within(block).getByRole("link", { name: "How Your code works" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Done" })).toBeInTheDocument();
  });

  const show = async (r4, run = {}) => {
    store.launched = {
      ...store.launched,
      runs: [{ ...store.launched.runs[0], ...run }],
      r4: [r4],
    };
    render(
      <QueryClientProvider client={client}>
        <WaitingForResultsPanel launched={store.launched} onDone={vi.fn()} />
      </QueryClientProvider>,
    );
    await tick();
  };
  const copied = () =>
    screen.getAllByTestId("copy-command").map((b) => b.dataset.value);

  it("prints a CI run's workflow, its files and the lines that name the run", async () => {
    await show({
      entryId: "langchain",
      kind: "code",
      mode: "ci",
      slot: { ci: { trigger: "push", threshold: 0.7 } },
      config: { ...CODE_LOCAL, execution: { mode: "ci" } },
    });
    const yaml = copied().find((v) => v.startsWith("# .github/workflows/"));
    expect(yaml).toContain("--fail-under 0.7");
    expect(yaml).toContain("fagi eval run --json --dataset-id dataset-1");
    expect(document.body.textContent).toContain("branches: [main]");
    expect(screen.getByTestId("ci-setup-commands").textContent).toContain(
      `gh variable set FI_RUN_ID --body ${RUN}`,
    );
    expect(screen.getByTestId("ci-setup-download").textContent).toBe(
      "Download agent.py",
    );
    expect(copied().every(Boolean)).toBe(true);
  });

  it("starts a local harness run with CLI | SDK, short script/notebook, and collapsed standalone runner", async () => {
    await show({
      entryId: "claude_code",
      kind: "harness",
      mode: "local",
      config: {
        kind: "harness",
        harness: { id: "claude_code" },
        execution: { mode: "local" },
        limits: { tries: 1 },
      },
    });
    expect(
      screen.getByTestId("run-harness-way-cli").getAttribute("aria-pressed"),
    ).toBe("true");
    expect(screen.getByTestId("run-harness-command").textContent).toBe(
      `fagi eval run --dataset-id dataset-1 --run-id ${RUN} agent.py:target`,
    );
    expect(screen.getByTestId("run-harness-cli-python-install").textContent).toBe(
      "pip install -U futureagi",
    );
    expect(screen.getByTestId("run-harness-cli-upload").textContent).toBe(
      `fagi experiments upload --file results.jsonl --run-id ${RUN} --wait`,
    );
    expect(screen.getByTestId("run-harness-download-agent")).toBeInTheDocument();
    expect(screen.getByTestId("run-harness-download-script")).toBeInTheDocument();
    expect(
      screen.getByTestId("run-harness-download-notebook"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("persisted-run-status")).toBeInTheDocument();
    expect(screen.getByTestId("open-experiment")).toBeInTheDocument();
    // Standalone harness runner stays closed until opened.
    const toggle = screen.getByTestId("run-harness-standalone-toggle");
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(toggle);
    expect(screen.getByTestId("run-standalone-command").textContent).toBe(
      `python run_harness_and_upload.py --workdir . --run ${RUN}`,
    );
    fireEvent.click(screen.getByTestId("run-harness-download"));
    const [fileName, file] = downloadText.mock.lastCall;
    expect(fileName).toBe("run_harness_and_upload.py");
    expect(file).toContain('DATASET_ID = "dataset-1"');
    expect(file).toContain('EXPERIMENT_ID = "experiment-1"');
    expect(file).toContain(`RUN_ID = "${RUN}"`);
  });

  it("defaults a multi-try local harness run to the SDK tab so every planned try is filled", async () => {
    await show({
      entryId: "claude_code",
      kind: "harness",
      mode: "local",
      config: {
        kind: "harness",
        harness: { id: "claude_code" },
        execution: { mode: "local" },
        limits: { tries: 3 },
      },
    });
    expect(
      screen.getByTestId("run-harness-way-sdk").getAttribute("aria-pressed"),
    ).toBe("true");
    expect(screen.getByTestId("run-harness-script").textContent).toContain(
      "range(1, 4)",
    );
  });

  it("prints the upload line of a run that waits for results", async () => {
    await show(null);
    expect(screen.getByTestId("run-upload-command").textContent).toContain(
      `--run-id ${RUN}`,
    );
  });

  it("holds the CI workflow with guidance when the publish switch is off", async () => {
    gate.published = false;
    await show({
      entryId: "langchain",
      kind: "code",
      mode: "ci",
      config: { ...CODE_LOCAL, execution: { mode: "ci" } },
    });
    expect(screen.getByTestId("run-command-unavailable")).toBeInTheDocument();
    expect(screen.queryByTestId("ci-how-to-run")).toBeNull();
    expect(screen.queryAllByTestId("copy-command")).toEqual([]);
  });
});
