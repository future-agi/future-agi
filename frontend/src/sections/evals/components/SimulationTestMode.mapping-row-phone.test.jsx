import React from "react";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { rulesOf } from "src/utils/__tests__/styleRules";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
}));

vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return {
    ...actual,
    default: { ...actual.default, get: mocks.get, post: mocks.post },
  };
});

vi.mock("./useMapToVariable", () => ({
  useMapToVariable: () => ({
    renderRowMapAction: () => null,
    mapMenu: null,
    rowHoverSx: {},
  }),
}));
vi.mock("../hooks/useCompositeEval", () => ({
  useExecuteCompositeEval: () => ({ mutateAsync: vi.fn() }),
  useExecuteCompositeEvalAdhoc: () => ({ mutateAsync: vi.fn() }),
}));
vi.mock("../hooks/useErrorLocalizerPoll", () => ({
  default: () => ({ state: {}, start: vi.fn() }),
}));
vi.mock("./DatasetTestMode", () => ({
  JsonValueTree: () => null,
}));
vi.mock("./EvalResultDisplay", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/RequiredMark", () => ({ default: () => null }));
vi.mock("src/components/custom-audio/CustomAudioPlayer", () => ({
  default: () => null,
}));
vi.mock(
  "src/components/custom-audio/context-provider/AudioPlaybackContext",
  () => ({ AudioPlaybackProvider: ({ children }) => children }),
);
vi.mock("src/components/tooltip/CustomTooltip", () => ({
  default: ({ children }) => children,
}));
vi.mock("src/components/draggable-col-resizer", () => ({
  default: () => null,
}));

import SimulationTestMode from "./SimulationTestMode";

// xs values come out at every width ("base"); sm and up override them.
const SM_UP = "@media(min-width:600px)";
const LONG =
  "expected_resolution_summary_written_by_the_quality_assurance_reviewer";

async function mountRow() {
  mocks.get.mockResolvedValue({ data: { count: 0, results: [] } });
  render(<SimulationTestMode variables={[LONG]} />);
  const text = await screen.findByText(LONG, {
    selector: ".MuiTypography-root",
  });
  const chip = text.parentElement;
  const row = chip.parentElement;
  const select = row.lastElementChild;
  return { text, chip, row, select };
}

describe("Simulation test variable mapping rows on a phone", () => {
  it("wraps a long variable inside its chip and gives the column select its own full-width line", async () => {
    const { text, chip, row, select } = await mountRow();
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
    expect(rulesOf(select).base).toMatchObject({ "flex-basis": "100%" });
  });

  it("keeps the one-line row with a 120px chip and a growing select from sm up", async () => {
    const { text, chip, row, select } = await mountRow();
    expect(rulesOf(row)[SM_UP]).toMatchObject({ "flex-wrap": "nowrap" });
    expect(rulesOf(text)[SM_UP]).toMatchObject({
      "min-width": "auto",
      "overflow-wrap": "normal",
    });
    expect(rulesOf(chip)[SM_UP]).toMatchObject({
      "min-width": "120px",
      "max-width": "none",
    });
    expect(rulesOf(select)[SM_UP]).toMatchObject({ "flex-basis": "0%" });
  });
});
