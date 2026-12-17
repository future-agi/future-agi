/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, screen } from "@testing-library/react";
import { renderWithQueryClient as render } from "src/sections/evals/__tests__/renderWithQueryClient";
import { rulesOf } from "src/utils/__tests__/styleRules";
import EvalDetailPage from "./EvalDetailPage";

// On a phone the eval form and the Test pane stack in one column, each at
// the full page width; from sm up they keep the resizable side-by-side split.

const state = vi.hoisted(() => ({
  detail: null,
  composite: null,
  // Hook results keep one identity across renders, as react-query's do.
  versions: { versions: [] },
  idleMutation: { mutateAsync: vi.fn(), isPending: false },
}));

vi.mock("src/utils/axios", () => {
  const unexpectedRequest = () => {
    throw new Error("Unexpected request in phone split test");
  };
  return {
    default: {
      get: unexpectedRequest,
      post: unexpectedRequest,
      patch: unexpectedRequest,
      delete: unexpectedRequest,
    },
    endpoints: {},
  };
});
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureLocked: () => ({ locked: false, isLoading: false }),
  useFeatureDenied: () => false,
}));
vi.mock("src/hooks/useErrorLocalization", () => ({
  useErrorLocalizationAvailable: () => false,
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));
vi.mock("../hooks/useEvalDetail", () => ({
  useEvalDetail: () => ({ data: state.detail, isLoading: false }),
  useUpdateEval: () => state.idleMutation,
  useDuplicateEval: () => state.idleMutation,
}));
vi.mock("../hooks/useEvalVersions", () => ({
  useEvalVersions: () => ({ data: state.versions }),
  useCreateEvalVersion: () => state.idleMutation,
}));
vi.mock("../hooks/useCompositeEval", () => ({
  useCompositeDetail: () => ({ data: state.composite }),
  useUpdateCompositeEval: () => state.idleMutation,
}));
vi.mock("./CompositeDetailPanel", () => ({
  default: ({ name }) => (
    <input aria-label="Composite name" value={name} readOnly />
  ),
}));
vi.mock("./TestPlayground", () => {
  const Playground = React.forwardRef((_props, ref) => (
    <div ref={ref} data-testid="test-playground" />
  ));
  Playground.displayName = "TestPlaygroundMock";
  return { default: Playground };
});
vi.mock("./InstructionEditor", () => ({ default: () => null }));
vi.mock("./LLMPromptEditor", () => ({ default: () => null }));
vi.mock("./OutputTypeConfig", () => ({ default: () => null }));
vi.mock("./FewShotExamples", () => ({ default: () => null }));
vi.mock("./CodeEvalEditor", () => ({ default: () => null }));
vi.mock("./EvalFeedbackTab", () => ({ default: () => null }));
vi.mock("./EvalGroundTruthTab", () => ({ default: () => null }));
vi.mock("./EvalUsageTab", () => ({ default: () => null }));
vi.mock("./BulkDeleteDialog", () => ({ default: () => null }));
vi.mock("./VersionBadge", () => ({ default: () => null }));
vi.mock("../types/TypedEvalDetail", () => ({ default: () => null }));
vi.mock("../alignment/AgreementTab", () => ({ default: () => null }));
vi.mock("./ModelSelector", () => ({
  FAGI_MODEL_VALUES: new Set(["turing_large"]),
  JEV_MODEL_VALUES: new Set(["jev-latest"]),
}));

const desktopMatchMedia = window.matchMedia.getMockImplementation();

// A phone-width screen: only the down-sm query matches.
function mockPhone() {
  window.matchMedia.mockImplementation((query) => ({
    matches: /max-width:\s*599\.95px/.test(query),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
}

beforeEach(() => {
  window.history.replaceState({}, "", "/dashboard/evaluations/composite-1");
  state.detail = {
    id: "composite-1",
    name: "Composite evaluation",
    owner: "user",
    eval_type: "llm",
    template_type: "composite",
    config: {},
  };
  state.composite = {
    name: "Composite evaluation",
    description: "",
    aggregation_enabled: true,
    aggregation_function: "weighted_avg",
    children: [],
  };
});
afterEach(() => {
  cleanup();
  window.matchMedia.mockImplementation(desktopMatchMedia);
  window.history.replaceState({}, "", "/");
});

const mountPage = async () => {
  await act(async () => {
    render(<EvalDetailPage />);
  });
};

describe("EvalDetailPage details layout by width", () => {
  it("stacks the form above a full-width Test pane on a phone", async () => {
    mockPhone();
    await mountPage();

    const form = screen.getByLabelText("Composite name");
    const playground = screen.getByTestId("test-playground");

    // No side-by-side split and no drag handle.
    expect(
      screen.queryByRole("button", { name: "Resize panels" }),
    ).not.toBeInTheDocument();
    expect(document.querySelector(".panels-container")).toBeNull();
    expect(playground.closest(".second-panel")).toBeNull();

    // One column: the form first, the Test pane under it.
    const stack = playground.closest("[data-layout='phone-stack']");
    expect(stack).not.toBeNull();
    expect(stack.contains(form)).toBe(true);
    expect(
      form.compareDocumentPosition(playground) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    const stackRules = rulesOf(stack).base;
    expect(stackRules.display).toBe("flex");
    expect(stackRules["flex-direction"]).toBe("column");

    // Each pane spans the column; the Test pane drops its side gutter.
    const [leftPane, rightPane] = stack.children;
    expect(leftPane.contains(form)).toBe(true);
    expect(rightPane.contains(playground)).toBe(true);
    [leftPane, rightPane].forEach((pane) => {
      const width = rulesOf(pane).base?.width;
      expect(width === undefined || width === "100%").toBe(true);
    });
    expect(parseFloat(rulesOf(rightPane).base["padding-left"])).toBe(0);
    // The form keeps its small even gutter on both sides.
    const leftRules = rulesOf(leftPane).base;
    expect(leftRules["padding-right"]).toBe(leftRules["padding-left"]);
  });

  it("keeps the resizable split with its handle from sm up", async () => {
    await mountPage();

    const playground = screen.getByTestId("test-playground");
    expect(
      screen.getByRole("button", { name: "Resize panels" }),
    ).toBeInTheDocument();
    expect(document.querySelector("[data-layout='phone-stack']")).toBeNull();

    const first = document.querySelector(".first-panel");
    const second = playground.closest(".second-panel");
    expect(first.contains(screen.getByLabelText("Composite name"))).toBe(true);
    expect(second).not.toBeNull();
    expect(first.style.width).toBe("55%");
    expect(second.style.width).toBe("45%");
    // The panes keep their spacing(2) gutters at the divider (four times the
    // form's spacing(0.5) outer gutter).
    const leftRules = rulesOf(first.firstElementChild).base;
    const rightRules = rulesOf(second.firstElementChild).base;
    expect(rightRules["padding-left"]).toBe(leftRules["padding-right"]);
    expect(parseFloat(leftRules["padding-right"])).toBe(
      4 * parseFloat(leftRules["padding-left"]),
    );
  });

  it("wraps a long eval name in the header on a phone", async () => {
    mockPhone();
    state.detail.name =
      "support_answer_faithfulness_check_with_a_rather_long_evaluation_name";
    await mountPage();

    const crumbs = document.querySelector(".MuiBreadcrumbs-root");
    const name = screen.getByText(state.detail.name, { selector: "p" });
    // The name breaks inside the screen width (it has no spaces to wrap at),
    // and the header group may shrink and wrap so the badges and the actions
    // menu stay on screen.
    expect(rulesOf(name).base["overflow-wrap"]).toBe("anywhere");
    expect(rulesOf(crumbs).base["min-width"]).toBe("0");
    const group = crumbs.parentElement;
    expect(rulesOf(group).base["min-width"]).toBe("0");
    expect(rulesOf(group).base["flex-wrap"]).toBe("wrap");
  });

  it("keeps the header on one unwrapped line from sm up", async () => {
    await mountPage();

    const crumbs = document.querySelector(".MuiBreadcrumbs-root");
    const name = screen.getByText(state.detail.name, { selector: "p" });
    expect(rulesOf(name).base?.["overflow-wrap"]).toBeUndefined();
    expect(rulesOf(crumbs.parentElement).base["flex-wrap"]).toBeUndefined();
  });

  it("keeps the split when matchMedia gives no result", async () => {
    window.matchMedia.mockImplementation(() => undefined);
    await mountPage();

    expect(
      screen.getByRole("button", { name: "Resize panels" }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("test-playground")).toBeInTheDocument();
  });
});
