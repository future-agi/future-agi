import React from "react";
import { createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  userEvent,
  within,
} from "src/utils/test-utils";
import { MD_UP, rulesOf } from "src/utils/__tests__/styleRules";
import EvaluationDrawer from "../EvaluationDrawer";

const mocks = vi.hoisted(() => ({
  list: { data: { evals: [] }, isLoading: false },
  store: { pendingEditEvalId: null, clearPendingEditEval: () => {} },
}));

vi.mock("react-router", async (original) => ({
  ...(await original()),
  useParams: () => ({ experimentId: "exp-1" }),
}));
vi.mock("src/sections/common/EvalPicker", () => ({
  EvalPickerDrawer: () => null,
}));
vi.mock("../getEvalsList", () => ({
  useEvalsList: () => mocks.list,
  getUserEvalListKey: () => ["saved-evals"],
}));
vi.mock("../EvaluationsSelectionGrid", () => ({ default: () => null }));
vi.mock("../SavedEvalsList", () => ({ default: () => null }));
vi.mock("../SavedEvalsSkeleton", () => ({ default: () => null }));
vi.mock("../DeleteEval", () => ({ default: () => null }));
vi.mock("../RunEvals", () => ({ default: () => null }));
vi.mock("../CustomEvalsForm", () => ({ default: () => null }));
vi.mock("../EvaluationMappingForm", () => ({ default: () => null }));
vi.mock("../CreateEvaluationGroupDrawer", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("@iconify/react", async (original) => ({
  ...(await original()),
  Icon: () => null,
}));
vi.mock("src/sections/evals/store/useEvalStore", () => ({
  resetEvalStore: () => {},
}));
vi.mock("src/sections/develop-detail/states", () => ({
  useRunEvaluationStore: Object.assign((select) => select(mocks.store), {
    getState: () => mocks.store,
  }),
}));
vi.mock(
  "src/sections/workbench/createPrompt/Evaluation/context/WorkbenchEvaluationContext",
  () => ({
    useWorkbenchEvaluationContext: () => ({ versions: [] }),
  }),
);

function paperOf(module) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <EvaluationDrawer
        open
        id="source-1"
        module={module}
        onClose={() => {}}
        allColumns={[]}
        listComponent={<div />}
      />
    </QueryClientProvider>,
    { theme: createTheme({ customShadows: { drawer: "none" } }) },
  );
  return document.querySelector('.MuiDrawer-paper[aria-label="Evaluations"]');
}

const NOTE =
  "This comparison uses the baseline selected for this view. Evaluation movement is unavailable because the dataset has no pinned baseline.";

function experimentList({ listStatus, onClose = () => {}, extra = {} } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <EvaluationDrawer
        open
        id="dataset-1"
        module="experiment"
        onClose={onClose}
        allColumns={[]}
        showAdd
        showTest
        runLabel="Add & Run"
        listStatus={listStatus}
        {...extra}
      />
    </QueryClientProvider>,
    { theme: createTheme({ customShadows: { drawer: "none" } }) },
  );
  return onClose;
}

describe("All evaluations on the experiment Data host", () => {
  it("puts the scoped note right under the title and Close row, inside 16px gutters", () => {
    experimentList({ listStatus: NOTE, extra: { experimentList: true } });
    const dialog = screen.getByRole("dialog", { name: "All evaluations" });
    expect(dialog).toHaveAccessibleDescription(NOTE);
    const title = within(dialog).getByRole("heading", {
      name: "All evaluations",
    });
    const close = within(dialog).getByRole("button", {
      name: "Close evaluations",
    });
    const status = within(dialog).getByRole("status");
    expect(status).toHaveTextContent(NOTE);
    expect(status).toHaveAttribute("aria-atomic", "true");
    expect(status).not.toHaveAttribute("tabindex");
    // Title row first, then the note, then the list's own empty state.
    const row = title.parentElement;
    expect(row).toContainElement(close);
    expect(row.nextElementSibling).toBe(status);
    expect(
      status.compareDocumentPosition(
        within(dialog).getByText("No evaluations added"),
      ) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(within(dialog).queryByRole("link")).toBeNull();
    expect(within(dialog).queryByRole("button", { name: /retry/i })).toBeNull();
    expect(
      within(dialog).getByRole("button", { name: "Add Evaluations" }),
    ).toBeEnabled();
    // A true 44x44 Close, shrink-safe title and note, 16px inner gutters in
    // the existing 640px paper at every width.
    expect(rulesOf(close).base).toMatchObject({
      "min-width": "44px",
      "min-height": "44px",
      "flex-shrink": "0",
    });
    expect(rulesOf(title).base).toMatchObject({ "min-width": "0" });
    expect(rulesOf(row).base).toMatchObject({
      "min-width": "0",
      "flex-shrink": "0",
    });
    expect(rulesOf(status).base).toMatchObject({
      "min-width": "0",
      "white-space": "normal",
      "overflow-wrap": "anywhere",
    });
    const gutter = row.closest(".MuiCollapse-root").parentElement;
    expect(rulesOf(gutter).base).toMatchObject({ padding: "16px" });
    expect(rulesOf(dialog).base).toMatchObject({
      width: "640px",
      "max-width": "100vw",
      "overflow-x": "hidden",
    });
  });

  it("keeps an empty status slot mounted and undescribed with no note", () => {
    experimentList({ extra: { experimentList: true } });
    const dialog = screen.getByRole("dialog", { name: "All evaluations" });
    expect(within(dialog).getByRole("status")).toBeEmptyDOMElement();
    expect(dialog).not.toHaveAttribute("aria-describedby");
  });

  it.each(["{Enter}", "{Escape}"])(
    "closes the clean drawer from the keyboard (%s) through one close path",
    async (key) => {
      const onClose = experimentList({
        listStatus: NOTE,
        onClose: vi.fn(),
        extra: { experimentList: true },
      });
      const close = screen.getByRole("button", { name: "Close evaluations" });
      close.focus();
      if (key === "{Enter}") await userEvent.keyboard("{Enter}");
      else fireEvent.keyDown(close, { key: "Escape" });
      expect(onClose).toHaveBeenCalledTimes(1);
    },
  );

  it("leaves other hosts' default list unchanged", () => {
    experimentList({ listStatus: NOTE });
    const paper = document.querySelector(
      '.MuiDrawer-paper[aria-label="Evaluations"]',
    );
    expect(paper).not.toBeNull();
    expect(within(paper).queryByRole("status")).toBeNull();
    expect(within(paper).queryByText(NOTE)).toBeNull();
    expect(
      rulesOf(within(paper).getByRole("button", { name: "Close evaluations" }))
        .base,
    ).not.toHaveProperty("min-width");
  });
});

describe("evaluations drawer on a phone", () => {
  // Experiments and tasks open it docked (persistent), in the page rather
  // than in a modal layer, so its own layer must clear the 48px top bar
  // (the theme's appBar layer, 1100).
  it.each(["experiment", "task"])(
    "%s: opens above the app top bar below md and keeps its layer from md up",
    (module) => {
      const rules = rulesOf(paperOf(module));
      expect(Number(rules.base["z-index"])).toBeGreaterThan(1101);
      expect(Number(rules.base["z-index"])).toBeLessThan(1200);
      expect(rules[MD_UP]?.["z-index"]).toBe("10");
    },
  );
});
