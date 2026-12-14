import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import ManageExperimentEvalsDrawer from "../ManageExperimentEvalsDrawer";

vi.mock("src/utils/axios", () => ({
  default: { put: vi.fn(), post: vi.fn(), get: vi.fn() },
  endpoints: { develop: { experiment: { update: () => "/x" } } },
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/sections/common/EvalPicker", () => ({
  EvalPickerDrawer: () => null,
}));
vi.mock("src/sections/common/EvaluationDrawer/ConfirmRunEvaluations", () => ({
  default: () => null,
}));

const originalWidth = window.innerWidth;
afterEach(() => {
  window.innerWidth = originalWidth;
});

// Any width wider than a 390px phone, or tied to the window width.
const overflows = (value) =>
  /vw$/.test(value) || (/px$/.test(value) && parseFloat(value) > 390);

describe("ManageExperimentEvalsDrawer at a 390px viewport", () => {
  it("is a SideDrawer md capped at the viewport, with no wider inner minimum", () => {
    window.innerWidth = 390;
    window.dispatchEvent(new Event("resize"));
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ManageExperimentEvalsDrawer
          open
          onClose={() => {}}
          allColumns={[]}
          experimentData={{ userEvalMetrics: [] }}
          isExperimentDetailLoading={false}
        />
      </QueryClientProvider>,
    );
    const paper = screen
      .getByText("No evaluations added")
      .closest(".MuiDrawer-paper");
    expect(paper).toHaveClass("MuiDrawer-paperAnchorRight");
    expect(paper).toHaveAttribute("data-side-drawer-size", "md");
    expect(getComputedStyle(paper).maxWidth).toBe("100vw");

    for (const el of paper.querySelectorAll("*")) {
      const { minWidth, width } = getComputedStyle(el);
      expect(overflows(minWidth), `min-width ${minWidth}`).toBe(false);
      expect(overflows(width), `width ${width}`).toBe(false);
    }
  });
});
