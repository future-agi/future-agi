// The experiment switcher in the page header matches the Back button's
// height (it was 38px against Back's 26px).
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, renderWithRouter, screen } from "src/utils/test-utils";
import DevelopExperimentSelect from "../DevelopExperimentSelect";

const hooks = vi.hoisted(() => ({ datasetRuns: vi.fn() }));
vi.mock("src/api/develop/runs", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetRuns: hooks.datasetRuns,
}));
vi.mock("src/components/iconify", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));

const DATASET = "11111111-1111-4111-8111-111111111111";

const datasetRun = (experimentId, experimentName, extra = {}) => ({
  run_id: `${experimentId}-run`,
  experiment_id: experimentId,
  experiment_name: experimentName,
  status: "completed",
  ...extra,
});

beforeEach(() => {
  hooks.datasetRuns.mockReset().mockReturnValue({
    data: {
      results: [
        datasetRun("exp-old", "dsx33-exp"),
        datasetRun("exp-new", "Support agent v3", { experiment_ordinal: 4 }),
      ],
    },
    isLoading: false,
  });
});

afterEach(() => {
  cleanup();
});

describe("experiment switcher height", () => {
  it("is as tall as the small Back button beside it (26px)", () => {
    renderWithRouter(
      <DevelopExperimentSelect
        experiment={{ id: "exp-old", name: "dsx33-exp", dataset_id: DATASET }}
      />,
      { route: "/dashboard/develop/experiment/exp-old/data" },
    );
    expect(
      screen.getByRole("button", { name: "Switch experiment" }),
    ).toHaveStyle({ height: "26px" });
  });
});
