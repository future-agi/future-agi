import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import { cssPx, rulesOf } from "src/utils/__tests__/styleRules";

// The emotion declarations for `.<class of el><child>` with no media query,
// e.g. child ">.MuiBox-root>.MuiBox-root".
function childRulesOf(el, child) {
  const css = [...document.querySelectorAll("style")]
    .map((s) => s.textContent)
    .join("\n");
  const esc = child.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const out = {};
  [...(el?.classList ?? [])]
    .filter((c) => c.startsWith("css-"))
    .forEach((cls) => {
      const re = new RegExp(
        `(@media[^{]*\\{)?\\.${cls}${esc}\\{([^}]*)\\}`,
        "g",
      );
      for (const m of css.matchAll(re)) {
        if (m[1]) continue;
        m[2].split(";").forEach((decl) => {
          const i = decl.indexOf(":");
          if (i > 0) out[decl.slice(0, i).trim()] = decl.slice(i + 1).trim();
        });
      }
    });
  return out;
}

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    develop: {
      eval: {
        getPreviouslyConfiguredEvalTemplateConfig: () => "/eval/structure",
        addEval: () => "/eval/add",
        addCompareEval: () => "/eval/compare/add",
        editEval: () => "/eval/edit",
        testEval: () => "/eval/test",
      },
      experiment: { addEval: () => "/experiment/eval/add" },
    },
  },
}));
vi.mock("src/hooks/useCapabilities", () => ({
  useFeatureLocked: () => ({ locked: true }),
  CAPABILITY: { TURING_MODELS: "turing_models" },
}));
vi.mock("src/sections/evals/components/ModelSelector", () => ({
  FAGI_MODEL_VALUES: new Set(),
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/custom-dialog", () => ({ ConfirmDialog: () => null }));
vi.mock("src/components/custom-dialog/confirm-dialog", () => ({
  default: () => null,
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useGetJsonColumnSchema: () => ({ data: {} }),
}));
// The test result pane keeps its own 30vw x 100vh box, as the real one does.
vi.mock("../../Common/EvaluationConfigure/EvaluationTest", async () => {
  const { Box, Button } = await import("@mui/material");
  return {
    // eslint-disable-next-line react/prop-types
    default: ({ onClose }) => (
      <Box
        data-testid="evaluation-test"
        sx={{ width: "30vw", height: "100vh", borderRight: "1px solid" }}
      >
        Evaluation Test
        <Button onClick={onClose}>Close test</Button>
      </Box>
    ),
  };
});
// The evaluations list is a 35vw MUI Box with its Add evaluation action.
vi.mock("../EvaluationListPage", async () => {
  const { Box, Button } = await import("@mui/material");
  return {
    // eslint-disable-next-line react/prop-types
    default: ({ setEvaluationTypeOpen }) => (
      <Box data-testid="evaluations-list" sx={{ width: "35vw" }}>
        <Button onClick={() => setEvaluationTypeOpen(true)}>
          Add evaluation
        </Button>
      </Box>
    ),
  };
});
vi.mock("../CompareEvaluationListPage", async () => {
  const { Box, Button } = await import("@mui/material");
  return {
    // eslint-disable-next-line react/prop-types
    default: ({ setEvaluationTypeOpen }) => (
      <Box data-testid="evaluations-list" sx={{ width: "35vw" }}>
        <Button onClick={() => setEvaluationTypeOpen(true)}>
          Add evaluation
        </Button>
      </Box>
    ),
  };
});
vi.mock("../../Common/EvaluationType/EvaluationTypes", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ onOptionClick }) => (
    <div data-testid="evaluation-picker">
      <button
        type="button"
        onClick={() =>
          onOptionClick({ id: "tpl-1", name: "Tone check", evalType: "user" })
        }
      >
        Pick Tone check
      </button>
    </div>
  ),
}));
vi.mock(
  "../../Common/ConfiguredEvaluationType/ConfiguredEvaluationType",
  () => ({ default: () => null }),
);

const { default: RunEvaluation } = await import("../RunEvaluation");
const { default: RunCompareEvaluation } = await import(
  "../RunCompareEvaluation"
);

const PHONE = 390;
const DESKTOP = 1440;

const structure = {
  id: "tpl-1",
  templateId: "tpl-1",
  name: "Tone check",
  description: "Scores the tone of an answer.",
  requiredKeys: ["input", "context"],
  optionalKeys: ["context"],
  mapping: { input: "col-1", context: "" },
  config: {},
};

const setViewport = (width) => {
  window.matchMedia = (query) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    const min = /min-width:\s*([\d.]+)px/.exec(query);
    return {
      matches:
        (max ? width <= Number(max[1]) : true) &&
        (min ? width >= Number(min[1]) : true),
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
    };
  };
};

let client;
const originalMatchMedia = window.matchMedia;

beforeEach(() => {
  vi.clearAllMocks();
  client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, staleTime: Infinity },
      mutations: { retry: false },
    },
  });
  axios.get.mockResolvedValue({ data: { result: { eval: structure } } });
  axios.post.mockResolvedValue({
    data: { result: { outputType: "reason", reason: "ok" } },
  });
});

afterEach(() => {
  cleanup();
  client.clear();
  window.matchMedia = originalMatchMedia;
});

// Opens the drawer, adds an evaluation and picks one, returning the
// configure step's elements once its fields have loaded.
async function openConfigureStep(width, Drawer = RunEvaluation) {
  setViewport(width);
  render(
    <ThemeProvider theme={createTheme()}>
      <QueryClientProvider client={client}>
        <Drawer
          open
          onClose={() => {}}
          refreshGrid={() => {}}
          datasetId="ds-1"
          module="develop"
          allColumns={[
            { field: "col-1", headerName: "answer", col: { dataType: "text" } },
          ]}
        />
      </QueryClientProvider>
    </ThemeProvider>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Add evaluation" }));
  fireEvent.click(
    await screen.findByRole("button", { name: "Pick Tone check" }),
  );
  const save = await screen.findByRole("button", { name: "Save" });
  const back = screen.getByRole("button", { name: /back/i });
  const header = back.parentElement;
  const pane = header.parentElement;
  const root = pane.parentElement;
  const footer = save.parentElement.parentElement;
  const inputs = screen.getByText("Required Inputs").parentElement;
  // The horizontal collapse the configure step slides in with; its inline
  // transition duration is the slide's length.
  const slide = root.closest(".MuiCollapse-root")?.style.transitionDuration;
  return { save, back, pane, root, footer, inputs, slide };
}

describe("run evaluation configure step on a phone", () => {
  it("covers the drawer alone at full width with Back, mapping and actions on screen", async () => {
    const { save, back, pane, root, footer, inputs, slide } =
      await openConfigureStep(PHONE);

    // The drawer paper is the phone's width and the visible screen's
    // height, so its footer is not under the browser's toolbar.
    const paper = document.querySelector(".MuiDrawer-paper");
    expect(rulesOf(paper).base?.width).toBe("100vw");
    expect(rulesOf(paper).base?.height).toBe("100dvh");

    // Panes switch at once: none slides over the next one.
    expect(slide).toBe("0ms");
    await waitFor(() =>
      expect(screen.queryByTestId("evaluation-picker")).toBeNull(),
    );

    // The configure step covers the whole drawer paper over the list.
    const rootRules = rulesOf(root).base ?? {};
    expect(rootRules.position).toBe("absolute");
    expect(rootRules.inset).toBe("0");
    expect(rootRules.width).toBe("100%");
    expect(rootRules.height).toBe("100%");
    expect(Number(rootRules["z-index"])).toBeGreaterThan(0);
    expect(rootRules["background-color"]).toBeTruthy();
    expect(root.contains(screen.getByTestId("evaluations-list"))).toBe(false);

    // Its scrolling pane fills it: no 35vw column, no 100vh overflow.
    const paneRules = rulesOf(pane).base ?? {};
    expect(paneRules.width).toBe("100%");
    expect(paneRules.height).toBe("100%");
    expect(paneRules["overflow-y"]).toBe("auto");
    expect(paneRules["border-right"]).toBe("none");

    // Back is shown at the top of the step.
    expect(back).toBeVisible();
    expect(back.textContent).toMatch(/Back/);

    // Test, Save and Save and Run sit in a footer pinned to the bottom.
    const footerRules = rulesOf(footer).base ?? {};
    expect(footerRules.position).toBe("sticky");
    expect(footerRules.bottom).toBe("0");
    expect(footer.contains(save)).toBe(true);
    expect(
      footer.contains(screen.getByRole("button", { name: "Save and Run" })),
    ).toBe(true);
    expect(footer.contains(screen.getByRole("button", { name: "Test" }))).toBe(
      true,
    );

    // Each mapping row stacks the input over a full-width column select.
    const row = screen.getByText("input").closest(".MuiBox-root")
      .parentElement.parentElement;
    expect(row.parentElement.parentElement).toBe(inputs);
    const rowRules = childRulesOf(inputs, ">.MuiBox-root>.MuiBox-root");
    expect(rowRules["flex-direction"]).toBe("column");
    const selectRules = childRulesOf(
      inputs,
      ">.MuiBox-root>.MuiBox-root>:last-child",
    );
    expect(selectRules.width).toBe("100%");
    // The name may use the row's width and the sideways arrow is hidden.
    expect(
      childRulesOf(
        inputs,
        ">.MuiBox-root>.MuiBox-root>:first-child>.MuiBox-root",
      ).width,
    ).toBe("auto");
    expect(
      childRulesOf(
        inputs,
        ">.MuiBox-root>.MuiBox-root>:first-child>.component-iconify",
      ).display,
    ).toBe("none");
    expect(row.lastElementChild.querySelector("input")).toBeTruthy();
    // The select spans the pane's content box: the screen less its padding.
    const selectPx =
      cssPx(rootRules.width === "100%" ? "100vw" : rootRules.width, PHONE) -
      2 * cssPx(paneRules.padding, PHONE);
    expect(selectPx).toBeGreaterThanOrEqual(200);
  });

  it("opens a test result as its own full-width pane and Back returns to the picker", async () => {
    const { root } = await openConfigureStep(PHONE);

    fireEvent.click(screen.getByRole("button", { name: "Test" }));
    const result = await screen.findByTestId("evaluation-test");
    const cover = result.parentElement;
    expect(root.contains(cover)).toBe(true);
    expect(cover.classList.contains("MuiCollapse-wrapperInner")).toBe(false);
    const coverRules = rulesOf(cover).base ?? {};
    expect(coverRules.position).toBe("absolute");
    expect(coverRules.inset).toBe("0");
    expect(Number(coverRules["z-index"])).toBeGreaterThan(5);
    const resultRules = childRulesOf(cover, ">.MuiBox-root");
    expect(resultRules.width).toBe("100%");
    expect(resultRules.height).toBe("100%");

    // Closing the result returns to the form with its actions.
    fireEvent.click(screen.getByRole("button", { name: "Close test" }));
    await waitFor(() =>
      expect(screen.queryByTestId("evaluation-test")).toBeNull(),
    );
    expect(screen.getByRole("button", { name: "Save" })).toBeInTheDocument();

    // Back leaves the configure step for the picker.
    fireEvent.click(screen.getByRole("button", { name: /back/i }));
    expect(await screen.findByTestId("evaluation-picker")).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Save" })).toBeNull(),
    );
  });
});

describe("run evaluation configure step from sm up", () => {
  it("keeps the 35vw configure column beside the list and the test result beside it", async () => {
    const { pane, root, footer, inputs, slide } =
      await openConfigureStep(DESKTOP);

    // The configure column still slides in beside the list.
    expect(slide).toBe("300ms");

    const rootRules = rulesOf(root).base ?? {};
    expect(rootRules.display).toBe("flex");
    expect(rootRules.height).toBe("100%");
    expect(rootRules.position).toBeUndefined();
    expect(rootRules.inset).toBeUndefined();

    const paneRules = rulesOf(pane).base ?? {};
    expect(paneRules.width).toBe("35vw");
    expect(paneRules.height).toBe("100vh");
    expect(paneRules["border-right"]).toBe("1px solid");
    expect(paneRules.padding).toBe("20px");

    expect(rulesOf(footer).base?.position).toBeUndefined();
    expect(childRulesOf(inputs, ">.MuiBox-root>.MuiBox-root")).toEqual({});
    expect(
      childRulesOf(
        inputs,
        ">.MuiBox-root>.MuiBox-root>:first-child>.component-iconify",
      ),
    ).toEqual({});
    // From sm up the drawer paper keeps the screen's 100vh.
    const paper = document.querySelector(".MuiDrawer-paper");
    const paperRules = rulesOf(paper);
    expect(
      paperRules["@media(min-width:600px)"]?.height ?? paperRules.base?.height,
    ).toBe("100vh");

    // The configure step sits in its horizontal collapse beside the list.
    expect(root.parentElement.classList).toContain("MuiCollapse-wrapperInner");
    expect(screen.getByTestId("evaluations-list")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Test" }));
    const result = await screen.findByTestId("evaluation-test");
    expect(result.parentElement.classList).toContain(
      "MuiCollapse-wrapperInner",
    );
  });
});

describe("compare run evaluation configure step", () => {
  it("covers the drawer alone on a phone and keeps the 35vw column from sm up", async () => {
    const phone = await openConfigureStep(PHONE, RunCompareEvaluation);
    expect(phone.slide).toBe("0ms");
    expect(rulesOf(phone.root).base?.position).toBe("absolute");
    expect(rulesOf(phone.root).base?.inset).toBe("0");
    expect(rulesOf(phone.pane).base?.width).toBe("100%");
    expect(rulesOf(phone.footer).base?.position).toBe("sticky");
    expect(phone.footer.contains(phone.save)).toBe(true);
    expect(phone.back).toBeVisible();
    cleanup();
    client.clear();

    const desktop = await openConfigureStep(DESKTOP, RunCompareEvaluation);
    expect(desktop.slide).toBe("300ms");
    expect(rulesOf(desktop.root).base?.position).toBeUndefined();
    expect(rulesOf(desktop.pane).base?.width).toBe("35vw");
    expect(rulesOf(desktop.pane).base?.height).toBe("100vh");
    expect(rulesOf(desktop.footer).base?.position).toBeUndefined();
  });
});
