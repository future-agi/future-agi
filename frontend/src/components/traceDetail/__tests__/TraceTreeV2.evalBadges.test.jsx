import { expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import TraceTreeV2 from "../TraceTreeV2";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const span = (name, verdicts = [], children = []) => ({
  observation_span: {
    id: name,
    name,
    observation_type: "chain",
    latency_ms: 1240,
    total_tokens: 1234,
  },
  eval_scores: verdicts.map((result) => ({ result })),
  children,
});

const renderTree = (children) =>
  render(
    <TraceTreeV2
      spans={[span("Root step", [], children)]}
      onSelectSpan={vi.fn()}
    />,
  );

const badgeIn = (name, label) =>
  within(screen.getByRole("treeitem", { name })).getByText(label, {
    exact: true,
  });

it("labels the root verdict across its subtree", () => {
  renderTree([span("Passing step", [true]), span("Failing step", [false])]);

  expect(badgeIn(/Root step/, "1 of 2 passed")).toBeVisible();
});

it.each([
  [[true], "1 passed"],
  [[true, true], "2 passed"],
  [[false], "1 failed"],
  [[false, false], "2 failed"],
  [[true, false, null], "1 of 2 passed"],
])("labels a child with verdicts %j as %s", (verdicts, label) => {
  renderTree([span("Evaluated step", verdicts)]);

  expect(badgeIn(/Evaluated step/, label)).toBeVisible();
});

it("allows metrics to wrap without splitting the verdict badge", () => {
  renderTree([span("Evaluated step", [true, false])]);

  for (const rowName of [/Root step/, /Evaluated step/]) {
    const badge = badgeIn(rowName, "1 of 2 passed");
    expect(badge).toHaveStyle({ whiteSpace: "nowrap", flexShrink: "0" });
    expect(badge.parentElement).toHaveStyle({ flexWrap: "wrap" });
  }
});
