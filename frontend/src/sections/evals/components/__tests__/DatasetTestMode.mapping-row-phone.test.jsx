import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";
import axios, { endpoints } from "src/utils/axios";
import DatasetTestMode from "../DatasetTestMode";

vi.mock("src/utils/axios", async (original) => {
  const actual = await original();
  return { ...actual, default: { get: vi.fn(), post: vi.fn() } };
});
vi.mock("../useMapToVariable", () => ({
  useMapToVariable: () => ({
    renderRowMapAction: () => null,
    mapMenu: null,
    rowHoverSx: {},
  }),
}));
vi.mock("../../hooks/useCompositeEval", () => ({
  useExecuteCompositeEvalAdhoc: () => ({ mutateAsync: vi.fn() }),
}));
vi.mock("../../hooks/useErrorLocalizerPoll", () => ({
  default: () => ({ state: {}, start: vi.fn() }),
}));
vi.mock("../EvalResultDisplay", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

// xs values come out at every width ("base"); sm and up override them.
const SM_UP = "@media(min-width:600px)";
const LONG =
  "expected_resolution_summary_written_by_the_quality_assurance_reviewer";

async function mountMapping() {
  const columns = [{ id: "c1", name: "answer", data_type: "text" }];
  axios.get.mockImplementation(async (url) => {
    if (url === endpoints.develop.getDatasetDetail("dataset")) {
      return {
        data: {
          result: {
            column_config: columns,
            table: [{ c1: { cell_id: "x", cell_value: "hi" } }],
            metadata: { total_rows: 1 },
          },
        },
      };
    }
    if (url === endpoints.develop.getJsonColumnSchema("dataset")) {
      return { data: { result: {} } };
    }
    return { data: { status: true, result: { datasets: [] } } };
  });
  const onColumnsLoaded = vi.fn();
  render(
    <DatasetTestMode
      templateId="eval"
      initialDatasetId="dataset"
      variables={[LONG]}
      initialMapping={{ [LONG]: "" }}
      onColumnsLoaded={onColumnsLoaded}
    />,
  );
  await waitFor(() => expect(onColumnsLoaded).toHaveBeenCalled());
  const text = screen.getByText(LONG);
  const chip = text.parentElement;
  const row = chip.parentElement;
  const select = row.lastElementChild;
  return { text, chip, row, select };
}

describe("Dataset test variable mapping rows on a phone", () => {
  it("wraps a long variable inside its chip and gives the column select its own full-width line", async () => {
    const { text, chip, row, select } = await mountMapping();
    expect(rulesOf(row).base).toMatchObject({ "flex-wrap": "wrap" });
    expect(rulesOf(chip).base).toMatchObject({
      "min-width": "0",
      "max-width": "100%",
    });
    expect(rulesOf(text).base).toMatchObject({
      "min-width": "0",
      "overflow-wrap": "anywhere",
    });
    expect(text).toHaveAttribute("title", LONG);
    expect(rulesOf(select).base).toMatchObject({ "min-width": "100%" });
  });

  it("keeps the one-line row with a 120px chip from sm up", async () => {
    const { text, chip, row, select } = await mountMapping();
    expect(rulesOf(row)[SM_UP]).toMatchObject({ "flex-wrap": "nowrap" });
    expect(rulesOf(text)[SM_UP]).toMatchObject({
      "min-width": "auto",
      "overflow-wrap": "normal",
    });
    expect(rulesOf(chip)[SM_UP]).toMatchObject({
      "min-width": "120px",
      "max-width": "none",
    });
    expect(rulesOf(select)[SM_UP]).toMatchObject({ "min-width": "auto" });
  });
});
