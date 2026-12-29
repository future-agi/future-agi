// Carry over unchanged rows in the launch build: the wizard lists the
// server's saved versions apart (`savedVersions`, `versions` stays empty), and
// the Review step's carry line must read that list. Picking a saved version
// that is not the one the source ran on shows the carry line with the
// server's counts, not "nothing to carry".
import React from "react";
import PropTypes from "prop-types";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useForm } from "react-hook-form";
import { wizardVersionsOf } from "src/api/develop/experiment-create";
import { CarryOverToggle } from "../StartFromExperiment";

const SOURCE = "e0e0e0e0-0000-4000-8000-000000000004";
const V1 = "9a8b7c6d-0000-4000-8000-000000000001";
const V2 = "9a8b7c6d-0000-4000-8000-000000000002";

const h = vi.hoisted(() => ({
  launch: true,
  list: [],
  preview: null,
  asked: [],
}));

vi.mock("src/api/develop/experiment-create", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useCarryOverPreview: (body, { enabled } = {}) => {
      if (enabled) h.asked.push(body);
      return { preview: enabled ? h.preview : null, failed: false };
    },
  };
});
vi.mock("src/api/develop/r2", () => ({
  useRunConfigs: () => ({ data: { results: [] } }),
}));
vi.mock("../ExperimentFormContext", async () => {
  const { wizardVersionsOf: of } = await import(
    "src/api/develop/experiment-create"
  );
  return {
    useExperimentForm: () => ({
      datasetId: "dataset-a",
      exampleCount: 4,
      ...of(h.list, h.launch),
    }),
  };
});

const saved = (id, created_at) => ({ id, created_at, item_count: 4 });

const Harness = ({ values }) => {
  const form = useForm({ defaultValues: values });
  return <CarryOverToggle control={form.control} setValue={form.setValue} />;
};
Harness.propTypes = { values: PropTypes.object.isRequired };

const values = (over = {}) => ({
  datasetVersionId: V2,
  trials: 1,
  promptConfig: [
    {
      targetType: "prompt",
      name: "Prompt A",
      model: [{ value: "gpt-4o-mini" }],
    },
  ],
  startFrom: {
    experimentId: SOURCE,
    label: "Experiment A",
    versionNumber: null,
    versionId: V1,
    carryOver: true,
  },
  ...over,
});

afterEach(() => {
  cleanup();
  h.asked.length = 0;
  h.preview = null;
});

describe("carry-over line in the launch build", () => {
  h.list = [
    saved(V2, "2026-01-02T00:00:00Z"),
    saved(V1, "2026-01-01T00:00:00Z"),
  ];

  it("reads the saved versions, which a launch build lists apart", () => {
    expect(wizardVersionsOf(h.list, true).versions).toEqual([]);
    expect(wizardVersionsOf(h.list, true).savedVersions).toHaveLength(2);
  });

  it("shows the carry line once a saved version other than the source's is picked", () => {
    h.preview = { carried: 3, toRun: 1, variants: [] };
    render(<Harness values={values()} />);
    expect(screen.getByTestId("carry-over").textContent).toMatch(
      /Carry over 3 unchanged rows from Experiment A .*run 1 new rows/,
    );
    expect(screen.getByTestId("carry-over").textContent).not.toMatch(
      /nothing to carry/,
    );
    expect(h.asked.at(-1)).toMatchObject({
      dataset_version_id: V2,
      carry_over_from_experiment_id: SOURCE,
    });
  });

  it("says nothing moved when the picked version is the one the source ran on", () => {
    render(<Harness values={values({ datasetVersionId: V1 })} />);
    expect(screen.getByTestId("carry-over").textContent).toMatch(
      /nothing to carry/,
    );
    expect(h.asked).toHaveLength(0);
  });

  it("keeps the non-launch path on version numbers", () => {
    h.launch = false;
    const old = h.list;
    h.list = [
      { id: V1, number: 1 },
      { id: V2, number: 2 },
    ];
    h.preview = { carried: 3, toRun: 1, variants: [] };
    try {
      render(
        <Harness
          values={values({
            startFrom: {
              experimentId: SOURCE,
              label: "Experiment A",
              versionNumber: 1,
              carryOver: true,
            },
          })}
        />,
      );
      expect(screen.getByTestId("carry-over").textContent).toMatch(
        /Carry over 3 unchanged rows/,
      );
    } finally {
      h.launch = true;
      h.list = old;
    }
  });
});
