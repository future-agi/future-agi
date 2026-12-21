import React from "react";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import ResultsVerdict from "../ResultsVerdict";

const matrix = vi.hoisted(() => ({ data: undefined }));
vi.mock("src/api/develop/r2", () => ({
  useMatrix: (_params, { enabled }) => (enabled ? matrix : {}),
  useRunConfigs: () => ({}),
  configKeyOf: (run) => run.run_id,
}));
vi.mock("src/sections/common/Datasets/datasetKind", () => ({
  useDatasetKind: () => ({ kind: "task_suite" }),
}));
vi.mock("../../paths/usePagePair", () => ({
  default: () => ({ candidateId: "candidate" }),
}));

const runIds = ["base", "candidate"];

function matrixPayload(candidateWins) {
  return {
    summary: {
      runs: runIds.map((run_id, i) => ({ run_id, label: `#${i + 1}` })),
    },
    columns: {
      base: { trials: 1 },
      candidate: { trials: 1 },
    },
    rows: Array.from({ length: 40 }, (_, i) => ({
      row_id: `row-${i}`,
      cells: {
        base: { trials: [i % 2] },
        candidate: { trials: [candidateWins ? 1 : i % 2] },
      },
    })),
  };
}

function viewOf(incompleteEvidence, frozen = false) {
  return (
    <MemoryRouter initialEntries={["/compare/data?cand=candidate"]}>
      <ResultsVerdict
        datasetId="dataset"
        mode="compare"
        runIds={runIds}
        baselineId="base"
        incompleteEvidence={incompleteEvidence}
        frozen={frozen}
      />
    </MemoryRouter>
  );
}

it("recovers the verdict current at pause time when analysis was refused", () => {
  const verdict = () => screen.getByTestId("results-verdict");
  matrix.data = matrixPayload(false);
  const view = render(viewOf(false));
  expect(verdict()).toHaveTextContent("Too close to call");

  view.rerender(viewOf(true));
  matrix.data = matrixPayload(true);
  view.rerender(viewOf(true));
  expect(verdict()).toHaveTextContent(/^Recorded results are shown below\.$/);

  view.rerender(viewOf(true, true));
  expect(verdict()).toHaveTextContent(/^Recorded results are shown below\.$/);
  view.rerender(viewOf(false, true));
  expect(verdict()).toHaveTextContent("+50.0 pts");

  matrix.data = matrixPayload(false);
  view.rerender(viewOf(false, true));
  expect(verdict()).toHaveTextContent("+50.0 pts");
  view.rerender(viewOf(false));
  expect(verdict()).toHaveTextContent("Too close to call");
});
