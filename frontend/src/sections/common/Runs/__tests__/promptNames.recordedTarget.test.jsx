/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import { withRecordedTarget } from "src/sections/common/RunSettings/targetLinks";
import {
  runModelsText,
  runShortName,
  runSpokenName,
} from "src/sections/common/Runs/runLabel";
import { runModelOf } from "src/sections/common/Runs/runWhere";
import { runSourceLine } from "src/sections/common/Runs/RunSourceBadge";
import RunChip from "src/sections/common/Runs/RunChip";
import { configDiff } from "src/sections/common/Runs/configDiff";
import ConfigDiffStrip from "src/sections/common/Runs/ConfigDiffStrip";
import { configRows } from "src/sections/common/CompareRuns/configRows";
import { sourceLine } from "src/sections/experiment-detail/results/runSourceLines";
import { ResultRunColumnHeader } from "src/sections/experiment-detail/ExperimentData/CustomExperimentColumnHeader";
import { agentShortName } from "src/sections/experiment-detail/matrix/matrixModel";
import { summaryRunName } from "src/sections/experiment-detail/ExperimentSummary/Analysis/summaryNames";
import {
  modelOf,
  runConfigLine,
  targetVersionOf,
} from "src/sections/develop-detail/ExperimentTab/leaderboardModel";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => <>{children}</>,
}));
vi.mock("src/sections/common/ValueViewer/TextDiff", () => ({
  default: ({ from, to }) => <div>{`${from} -> ${to}`}</div>,
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

beforeEach(() => {
  window.matchMedia?.mockImplementation?.((query) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
});

afterEach(cleanup);

const promptRun = ({
  id,
  label,
  promptId,
  promptName,
  versionId,
  versionName = "v1",
  model = "stub-support",
  name = model,
  params = { temperature: 0.2, max_tokens: 120 },
}) => ({
  run_id: id,
  label,
  name,
  status: "completed",
  task_kind: "prompt",
  kind: "run",
  source: "native",
  trials: 1,
  progress: { status: "Completed", unit: "examples", total: 20, done: 20 },
  config: {
    model: { name: model, params },
    tools: [],
  },
  recorded_target: {
    target_type: "prompt",
    target: {
      prompt_id: promptId,
      prompt_name: promptName,
      prompt_version_id: versionId,
      prompt_version_name: versionName,
      model,
      model_params: params,
    },
  },
});

const RUN_A = promptRun({
  id: "run-29",
  label: "#29",
  promptId: "p-friendly",
  promptName: "Friendly steps",
  versionId: "pv-1",
  versionName: "v1",
});

const RUN_B = promptRun({
  id: "run-30",
  label: "#30",
  promptId: "p-short",
  promptName: "Short answer",
  versionId: "pv-2",
  versionName: "v1",
  params: { temperature: 0.5, max_tokens: 120 },
});

describe("prompt names from recorded_target", () => {
  it("resolves distinct prompt names for same-model in-app runs", () => {
    expect(runShortName(RUN_A)).toBe("Friendly steps v1 × stub-support");
    expect(runShortName(RUN_B)).toBe("Short answer v1 × stub-support");

    expect(runSpokenName(RUN_A)).toBe("Friendly steps v1");
    expect(runSpokenName(RUN_B)).toBe("Short answer v1");

    expect(runModelsText(RUN_A)).toBe("stub-support");
    expect(runModelOf(RUN_A)).toBe("stub-support");

    expect(sourceLine(RUN_A)).toBe(
      "Prompt · Friendly steps v1 × stub-support · Runs in Future AGI",
    );
    expect(sourceLine(RUN_B)).toBe(
      "Prompt · Short answer v1 × stub-support · Runs in Future AGI",
    );
    expect(runSourceLine(RUN_A)).toBe("Friendly steps v1 × stub-support");
    expect(agentShortName(RUN_A)).toBe("Friendly steps v1");
    expect(summaryRunName(RUN_A)).toBe(
      "Friendly steps v1 × stub-support (#29)",
    );
    expect(summaryRunName(RUN_B)).toBe("Short answer v1 × stub-support (#30)");

    expect(runConfigLine(RUN_A)).toBe(
      "Friendly steps v1 · stub-support · t=0.2",
    );
    expect(modelOf(RUN_A)).toBe("stub-support");
    expect(targetVersionOf(RUN_A)).toBe("Friendly steps v1");
  });

  it("keeps custom run names and falls back when target is absent", () => {
    const custom = { ...RUN_A, name: "Reply A" };
    expect(runShortName(custom)).toBe("Reply A");
    expect(summaryRunName(custom)).toBe("Reply A (#29)");

    const rescored = { ...RUN_A, recorded_target: null };
    expect(runShortName(rescored)).toBe("stub-support");
    expect(summaryRunName(rescored)).toBe("stub-support (#29)");
  });

  it("resolves agent names from recorded_target when name is generic", () => {
    const agentRun = {
      run_id: "run-5",
      label: "#5",
      name: "#5",
      task_kind: "graph",
      kind: "run",
      config: { agent: { id: "g-1", version_id: "gv-2" } },
      recorded_target: {
        target_type: "agent",
        target: {
          graph_id: "g-1",
          graph_name: "Support agent",
          version_id: "gv-2",
          version_name: "v2",
        },
      },
    };
    expect(withRecordedTarget(agentRun).target_type).toBe("agent");
    expect(runShortName(agentRun)).toBe("Support agent v2");
    expect(runSpokenName(agentRun)).toBe("Support agent v2");
    expect(sourceLine(agentRun)).toBe(
      "Agent · Support agent v2 · Runs in Future AGI",
    );
    expect(summaryRunName(agentRun)).toBe("Support agent v2 (#5)");
  });

  it("renders prompt names in column headers and RunChip", () => {
    render(
      <div>
        <ResultRunColumnHeader run={RUN_A} isBaseline />
        <ResultRunColumnHeader run={RUN_B} />
        <RunChip run={RUN_A} />
      </div>,
    );
    expect(
      screen.getAllByText("Friendly steps v1 × stub-support").length,
    ).toBeGreaterThanOrEqual(2);
    expect(
      screen.getByText("Short answer v1 × stub-support"),
    ).toBeInTheDocument();
  });
});

describe("What changed and What differs prompt diffs", () => {
  it("emits a prompt diff when same-model runs use different prompts", () => {
    const chips = configDiff(RUN_A, RUN_B);
    expect(chips.map((c) => c.label)).toEqual([
      "prompt Friendly steps v1 → Short answer v1",
      "temperature 0.2 → 0.5",
    ]);

    const rows = configRows(RUN_A, RUN_B);
    const promptGroup = rows.groups.find((g) => g.title === "Prompt");
    expect(promptGroup?.rows).toHaveLength(1);
    expect(promptGroup.rows[0]).toMatchObject({
      axis: "prompt",
      a: "Friendly steps v1",
      b: "Short answer v1",
      changed: true,
    });
  });

  it("omits diff on matching prompt and reports version changes", () => {
    const samePrompt = promptRun({
      id: "run-31",
      label: "#31",
      promptId: "p-friendly",
      promptName: "Friendly steps",
      versionId: "pv-1",
      versionName: "v1",
      params: { temperature: 0.9, max_tokens: 120 },
    });
    expect(configDiff(RUN_A, samePrompt).map((c) => c.label)).toEqual([
      "temperature 0.2 → 0.9",
    ]);

    const allRows = configRows(RUN_A, samePrompt, { differencesOnly: false });
    const promptGroup = allRows.groups.find((g) => g.title === "Prompt");
    expect(promptGroup?.rows[0]).toMatchObject({
      axis: "prompt",
      a: "Friendly steps v1",
      b: "Friendly steps v1",
      changed: false,
    });

    const nextVersion = promptRun({
      id: "run-32",
      label: "#32",
      promptId: "p-friendly",
      promptName: "Friendly steps",
      versionId: "pv-3",
      versionName: "v2",
    });
    expect(configDiff(RUN_A, nextVersion).map((c) => c.label)).toEqual([
      "prompt v1 → v2",
    ]);
  });

  it("shows the prompt diff chip and details in ConfigDiffStrip", () => {
    render(
      <ConfigDiffStrip
        baseline={RUN_A.run_id}
        candidate={RUN_B.run_id}
        runs={[RUN_A, RUN_B]}
      />,
    );
    const chip = screen.getByRole("button", {
      name: /Friendly steps v1 → Short answer v1/,
    });
    expect(chip).toBeVisible();
    fireEvent.click(chip);
    const detailLine =
      "Friendly steps v1 → Short answer v1 (the message text was not captured)";
    expect(screen.getByText(detailLine)).toBeVisible();
  });
});
