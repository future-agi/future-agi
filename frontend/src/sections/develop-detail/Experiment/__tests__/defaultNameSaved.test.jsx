import { act, cleanup, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ui, mountDrawer } from "./createAdmissionDrawer.fixture";

vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn(), get: vi.fn() },
  endpoints: {
    develop: { experiment: { create: () => "/model-hub/experiments/v2/" } },
  },
}));
beforeEach(() => {
  ui.emptyDefaults = true;
  ui.store.currentStep = 0;
  ui.suggestion = {};
  ui.datasetName = undefined;
  ui.columns = [];
  ui.datasetEvals = [];
  ui.sampleRows = [];
  ui.nameAvailable = true;
});
afterEach(() => {
  cleanup();
  ui.emptyDefaults = false;
  ui.store.currentStep = 3;
  ui.suggestion = {};
});

const LONG = "support-qa-w1r4nokey1440light";
const nameValue = () =>
  /** @type {HTMLInputElement} */ (
    screen.getByRole("textbox", { name: "Experiment name" })
  ).value;

describe("the default experiment name keeps the whole dataset name", () => {
  it("fills the field with the full dataset name and the day, no ellipsis", async () => {
    ui.datasetName = LONG;
    mountDrawer();
    await waitFor(() =>
      expect(nameValue()).toMatch(
        /^support-qa-w1r4nokey1440light · \d{1,2} [A-Z][a-z]{2}$/,
      ),
    );
    expect(nameValue()).not.toMatch(/…|\.\.\./);
  });

  it("keeps a long suggested name as it arrived", async () => {
    ui.datasetName = LONG;
    const { rerender, view } = mountDrawer();
    ui.suggestion = { suggestedName: `${LONG} · 25 Nov` };
    await act(async () => rerender(view()));
    await waitFor(() => expect(nameValue()).toBe(`${LONG} · 25 Nov`));
  });
});
