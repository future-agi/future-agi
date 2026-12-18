import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { render } from "src/utils/test-utils";
import ScenarioDrawerSummary from "../ScenarioDrawerSummary";
import ScenarioTable from "../ScenarioTable";
import GroupedScenarioList from "../GroupedScenarioList";

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid="iconify" data-icon={icon} />,
}));

const DRAFT_SCENARIO = {
  id: "scn-1",
  scenarioKey: "task_1",
  name: "Benchmark task 1",
  description: "Verify benchmark task grading status.",
  subTasks: ["Check task outcome"],
  tags: [],
  lifecycle: {
    state: "draft",
    reason: "validation_unavailable",
    reason_text: "Not validated on these versions yet.",
  },
};

describe("Benchmark validation warning suppression", () => {
  it("shows neutral Graded by the benchmark status in ScenarioDrawerSummary for benchmark-graded tasks", () => {
    render(
      <ScenarioDrawerSummary row={DRAFT_SCENARIO} benchmarkGraded />,
    );

    expect(screen.getByText("Benchmark")).toBeInTheDocument();
    expect(screen.getByText("Graded by the benchmark")).toBeInTheDocument();
    expect(screen.queryByText("Not proved")).not.toBeInTheDocument();
    expect(screen.queryByText("Needs validation")).not.toBeInTheDocument();
  });

  it("keeps Not proved and Needs validation in ScenarioDrawerSummary for non-benchmark environments", () => {
    render(
      <ScenarioDrawerSummary row={DRAFT_SCENARIO} benchmarkGraded={false} />,
    );

    expect(screen.getByText("Not proved")).toBeInTheDocument();
    expect(screen.getByText("Needs validation")).toBeInTheDocument();
  });

  it("suppresses LifecycleMark in ScenarioTable when hideValidationMarks is true and keeps it when false", () => {
    const noop = () => {};
    const { rerender } = render(
      <ScenarioTable
        rows={[DRAFT_SCENARIO]}
        groups={[{ id: "all", label: "All", rows: [DRAFT_SCENARIO] }]}
        onEdit={noop}
        onRemove={noop}
        onOpen={noop}
        hideValidationMarks
      />,
    );

    expect(
      screen.queryByLabelText("Not validated here"),
    ).not.toBeInTheDocument();

    rerender(
      <ScenarioTable
        rows={[DRAFT_SCENARIO]}
        groups={[{ id: "all", label: "All", rows: [DRAFT_SCENARIO] }]}
        onEdit={noop}
        onRemove={noop}
        onOpen={noop}
        hideValidationMarks={false}
      />,
    );

    expect(screen.getByLabelText("Not validated here")).toBeInTheDocument();
  });

  it("suppresses LifecycleMark in GroupedScenarioList when hideValidationMarks is true and keeps it when false", () => {
    const noop = () => {};
    const { rerender } = render(
      <GroupedScenarioList
        groups={[{ id: "g1", label: "Tasks", rows: [DRAFT_SCENARIO] }]}
        onEdit={noop}
        onRemove={noop}
        hideValidationMarks
      />,
    );

    expect(
      screen.queryByLabelText("Not validated here"),
    ).not.toBeInTheDocument();

    rerender(
      <GroupedScenarioList
        groups={[{ id: "g1", label: "Tasks", rows: [DRAFT_SCENARIO] }]}
        onEdit={noop}
        onRemove={noop}
        hideValidationMarks={false}
      />,
    );

    expect(screen.getByLabelText("Not validated here")).toBeInTheDocument();
  });
});
