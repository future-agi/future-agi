import { describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen } from "src/utils/test-utils";

import ScenarioBatchContainer from "../ScenarioBatchContainer";
import {
  SCENARIO_BATCH_SOURCE,
  groupScenariosByBatch,
  type ScenarioBatch,
} from "../scenarioBatchUtils";

const MANUAL_BATCH: ScenarioBatch = {
  id: "batch-manual-1",
  label: "",
  source: SCENARIO_BATCH_SOURCE.MANUAL,
  version_label: "v1",
  added_by: { id: "user-arjun", name: "Arjun Kapoor" },
  added_at: new Date(Date.now() - 5 * 60 * 60 * 1000).toISOString(),
};

const BUILT_BATCH: ScenarioBatch = {
  id: "batch-derived-1",
  label: "",
  source: SCENARIO_BATCH_SOURCE.DERIVED,
  version_label: "v1",
  added_by: { id: "user-vel", name: "Vel" },
  added_at: new Date(Date.now() - 24 * 60 * 60 * 1000).toISOString(),
};

describe("ScenarioBatchContainer", () => {
  it("renders author avatar, added headline, Latest badge, source chip, version, and inner rows", () => {
    render(
      <ScenarioBatchContainer batch={MANUAL_BATCH} scenarioCount={2} latest>
        <div data-testid="inner-group">Refund policy group</div>
      </ScenarioBatchContainer>,
    );

    expect(screen.getByText("AK")).toBeInTheDocument();
    expect(
      screen.getByText("Arjun Kapoor added 2 scenarios"),
    ).toBeInTheDocument();
    expect(screen.getByText("Latest")).toBeInTheDocument();
    expect(screen.getByText(/By hand/i)).toBeInTheDocument();
    expect(screen.getByText(/→ scenarios v1/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Hide 2" })).toHaveAttribute(
      "aria-expanded",
      "true",
    );
    expect(screen.getByTestId("inner-group")).toBeInTheDocument();
  });

  it("renders built-from-agent headline and build yield with clickable not-proved action", async () => {
    const user = userEvent.setup();
    const onNotProvedClick = vi.fn();

    render(
      <ScenarioBatchContainer
        batch={BUILT_BATCH}
        scenarioCount={64}
        yieldSummary={{
          runnableCount: 61,
          totalCount: 64,
          notProvedCount: 3,
          onNotProvedClick,
        }}
      >
        <div>Built rows</div>
      </ScenarioBatchContainer>,
    );

    expect(screen.getByText("V")).toBeInTheDocument();
    expect(screen.getByText("Vel built the environment")).toBeInTheDocument();
    expect(screen.getByText(/Written from the agent/)).toBeInTheDocument();
    expect(screen.getByText(/61 of 64 can run/)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "3 not proved" }));
    expect(onNotProvedClick).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Built rows")).toBeInTheDocument();
  });

  it("collapses and re-expands inner rows on Hide / Show toggle (plural and singular)", async () => {
    const user = userEvent.setup();

    const { rerender } = render(
      <ScenarioBatchContainer batch={MANUAL_BATCH} scenarioCount={2}>
        <div data-testid="batch-body">Inner grouped rows</div>
      </ScenarioBatchContainer>,
    );

    expect(screen.getByTestId("batch-body")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Hide 2" }));
    expect(screen.queryByTestId("batch-body")).not.toBeInTheDocument();
    const showButton = screen.getByRole("button", {
      name: "Show 2 scenarios",
    });
    expect(showButton).toHaveAttribute("aria-expanded", "false");

    await user.click(showButton);
    expect(screen.getByTestId("batch-body")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Hide 2" })).toHaveAttribute(
      "aria-expanded",
      "true",
    );

    rerender(
      <ScenarioBatchContainer
        key="single-row"
        batch={MANUAL_BATCH}
        scenarioCount={1}
      >
        <div data-testid="batch-body">Single row</div>
      </ScenarioBatchContainer>,
    );
    expect(
      screen.getByText("Arjun Kapoor added 1 scenario"),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Hide 1" }));
    expect(
      screen.getByRole("button", { name: "Show 1 scenario" }),
    ).toBeInTheDocument();
  });

  it("hides runnable yield text when all scenarios in the batch can run", () => {
    render(
      <ScenarioBatchContainer
        batch={MANUAL_BATCH}
        scenarioCount={2}
        yieldSummary={{ runnableCount: 2, totalCount: 2, notProvedCount: 0 }}
      >
        <div>All runnable rows</div>
      </ScenarioBatchContainer>,
    );

    expect(screen.queryByText(/can run/)).not.toBeInTheDocument();
  });

  it("supports controlled open and onToggle props without mutating internal state", async () => {
    const user = userEvent.setup();
    const onToggle = vi.fn();

    render(
      <ScenarioBatchContainer
        batch={MANUAL_BATCH}
        scenarioCount={2}
        open={false}
        onToggle={onToggle}
      >
        <div data-testid="controlled-batch-body">Controlled rows</div>
      </ScenarioBatchContainer>,
    );

    expect(
      screen.queryByTestId("controlled-batch-body"),
    ).not.toBeInTheDocument();
    const showButton = screen.getByRole("button", { name: "Show 2 scenarios" });
    expect(showButton).toHaveAttribute("aria-expanded", "false");

    await user.click(showButton);
    expect(onToggle).toHaveBeenCalledTimes(1);
    expect(
      screen.queryByTestId("controlled-batch-body"),
    ).not.toBeInTheDocument();
  });

  it("handles null added_by, null added_at, null version_label, and epoch/call/trace sources", () => {
    const epochBatch: ScenarioBatch = {
      id: "batch-epoch-1",
      label: "Refund escalations",
      source: SCENARIO_BATCH_SOURCE.EPOCH,
      version_label: null,
      added_by: null,
      added_at: null,
    };

    render(
      <ScenarioBatchContainer batch={epochBatch} scenarioCount={3}>
        <div>Epoch rows</div>
      </ScenarioBatchContainer>,
    );

    expect(screen.getByText("S")).toBeInTheDocument();
    expect(screen.getByText("System added 3 scenarios")).toBeInTheDocument();
    expect(screen.getByText(/From an epoch/)).toBeInTheDocument();
    expect(screen.queryByText(/Refund escalations/)).not.toBeInTheDocument();
    expect(screen.getByLabelText(/Refund escalations/)).toBeInTheDocument();
    expect(screen.queryByText("Latest")).not.toBeInTheDocument();
    expect(screen.queryByText(/→ scenarios/)).not.toBeInTheDocument();
  });
});

describe("groupScenariosByBatch", () => {
  it("groups scenarios by batch newest-first and places unbatched rows in a trailing legacy group", () => {
    const olderBatch: ScenarioBatch = {
      id: "batch-old",
      label: "",
      source: SCENARIO_BATCH_SOURCE.DERIVED,
      version_label: "v1",
      added_by: { id: "u1", name: "Vel" },
      added_at: "2026-12-01T10:00:00Z",
    };
    const newerBatch: ScenarioBatch = {
      id: "batch-new",
      label: "",
      source: SCENARIO_BATCH_SOURCE.MANUAL,
      version_label: "v2",
      added_by: { id: "u2", name: "Arjun Kapoor" },
      added_at: "2026-12-03T10:00:00Z",
    };

    const rows = [
      { id: "s1", batch: olderBatch },
      { id: "s2", batch: null },
      { id: "s3", batch: newerBatch },
      { id: "s4", batch: olderBatch },
    ];

    const grouped = groupScenariosByBatch(rows);
    expect(grouped.map((group) => group.batch.id)).toEqual([
      "batch-new",
      "batch-old",
      "__unbatched__",
    ]);
    expect(grouped[0].rows.map((row) => row.id)).toEqual(["s3"]);
    expect(grouped[1].rows.map((row) => row.id)).toEqual(["s1", "s4"]);
    expect(grouped[2].rows.map((row) => row.id)).toEqual(["s2"]);
  });

  it("returns empty array for empty input", () => {
    expect(groupScenariosByBatch([])).toEqual([]);
  });

  it("folds from the keyboard with its Hide button", async () => {
    const user = userEvent.setup();
    render(
      <ScenarioBatchContainer batch={MANUAL_BATCH} scenarioCount={2}>
        <div>Refund policy group</div>
      </ScenarioBatchContainer>,
    );
    await user.tab();
    expect(screen.getByRole("button", { name: "Hide 2" })).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(screen.queryByText("Refund policy group")).toBeNull();
    await user.keyboard(" ");
    expect(screen.getByText("Refund policy group")).toBeInTheDocument();
  });
});
