import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import { NOT_IN_RELEASE } from "src/components/NotInRelease/notInRelease";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { madeRealPathTemplates } from "src/launch/madeReal";
import { routeOffered } from "src/sections/common/Collab/routeOffer";
import { setRealBackendForTests } from "src/sections/develop/realBackendCaps";
import {
  TASK_COMPARE_PATH,
  taskCompareServed,
} from "src/api/develop/taskCompareServed";
import CompareWithPicker from "../CompareWithPicker";
import {
  sideBySideDisabledReason,
  sideBySideHref,
  sideBySideOffered,
} from "../sideBySide";

vi.mock("src/components/iconify", () => ({ default: () => null }));

// Real contract and launch helpers: the absent-server fixtures live separately.
const RUNS = [
  { run_id: "r1", label: "#1A", experiment_id: "e1" },
  { run_id: "r2", label: "#1B", experiment_id: "e1" },
  { run_id: "r3", label: "#2A", experiment_id: "e2" },
];
const context = {
  datasetId: "dataset-a",
  baselineId: "r1",
  pinnedRunId: "r1",
  baselineRun: RUNS[0],
  allRuns: RUNS,
};
let client;

beforeEach(() => {
  setRealBackendForTests(true);
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
});
afterEach(() => {
  cleanup();
  client.clear();
  setLaunchOverrideForTest(null);
  setRealBackendForTests(null);
  vi.restoreAllMocks();
});

describe.each([
  { mode: "launch", launch: true },
  { mode: "full UI", launch: false },
])("side-by-side admission in $mode", ({ launch }) => {
  const offered = () =>
    !launch || madeRealPathTemplates().has(TASK_COMPARE_PATH);

  beforeEach(() => setLaunchOverrideForTest({ showUnreleased: false, launch }));

  it("keeps server availability separate from launch route admission", () => {
    // The real server now contracts this read even when launch withholds it.
    expect(taskCompareServed()).toBe(true);
    expect(routeOffered(TASK_COMPARE_PATH)).toBe(offered());
    expect(sideBySideOffered()).toBe(offered());
    expect(sideBySideHref(RUNS[2], context)).toBe(
      offered()
        ? "/dashboard/develop/dataset-a/compare/tasks?runs=r3%2Cr1&baseline=r1"
        : null,
    );
    expect(sideBySideHref(RUNS[2], context, RUNS[1])).toBe(
      offered()
        ? "/dashboard/develop/dataset-a/compare/tasks?runs=r3%2Cr2"
        : null,
    );
    expect(sideBySideDisabledReason(RUNS[2], context)).toBe(
      offered() ? null : NOT_IN_RELEASE,
    );
  });

  it("allows exact run picks only when the route is admitted", () => {
    const onPick = vi.fn();
    render(
      <QueryClientProvider client={client}>
        <CompareWithPicker run={RUNS[0]} runs={RUNS} onPick={onPick} />
      </QueryClientProvider>,
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Compare #1A with another run" }),
    );
    const items = screen
      .getAllByRole("menuitem")
      .filter((el) => /^#\d+[A-Z]+/.test(el.textContent ?? ""));
    expect(items.map((el) => el.textContent?.split(" ")[0])).toEqual([
      "#1B",
      "#2A",
    ]);
    for (const item of items) {
      expect(item).toBeVisible();
      if (offered()) {
        expect(item).not.toHaveAttribute("aria-disabled");
        expect(item).not.toHaveAttribute("aria-describedby");
      } else {
        expect(item).toHaveAttribute("aria-disabled", "true");
        expect(item).toHaveAccessibleDescription(NOT_IN_RELEASE);
        fireEvent.click(item);
      }
    }
    expect(onPick).not.toHaveBeenCalled();
    if (offered()) {
      expect(screen.queryByText(NOT_IN_RELEASE)).toBeNull();
      fireEvent.click(items[0]);
      expect(onPick.mock.calls).toEqual([[RUNS[1]]]);
    } else {
      expect(screen.getByText(NOT_IN_RELEASE)).toBeVisible();
    }
  });
});
