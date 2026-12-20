/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render } from "src/utils/test-utils";
import { screen, fireEvent, act, waitFor } from "@testing-library/react";
import { createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { customShadows } from "src/theme/custom-shadows";
import { dsShape } from "src/theme/ds-tokens";
import { componentsOverrides } from "src/theme/overrides";

import { CAPABILITY } from "src/hooks/useCapabilities";
import EvalPickerProvider from "./context/EvalPickerProvider";
import EvalPickerCreateNew from "./EvalPickerCreateNew";

// On a 390px phone the picker's "Create New Evaluation" view kept its desktop
// split: the details form and the variable mapping / test pane side by side,
// each about 170px wide, so the Single / Composite and type tabs fell back to
// scroll arrows and Eval Name and the mapping were cut. On a phone one pane
// shows at a time at full width: the details form first, a full-width
// "Variable mapping & test" button opens the mapping pane, and "Back to
// details" returns. The type tabs wrap instead of scrolling, and the action
// bar's two buttons share their row. From sm up the split is unchanged.

const { capturedProps, lockedCapabilities } = vi.hoisted(() => ({
  capturedProps: { simulation: null, modelMenuSignal: 0 },
  lockedCapabilities: new Set(),
}));

vi.mock("src/sections/evals/components/SimulationTestMode", () => {
  const M = React.forwardRef((props, _ref) => {
    capturedProps.simulation = props;
    return <div data-testid="mapping-pane-content">Mapping rows</div>;
  });
  M.displayName = "SimulationTestModeMock";
  return { default: M };
});
vi.mock("src/sections/evals/components/TracingTestMode", () => {
  const M = React.forwardRef(() => <div />);
  M.displayName = "TracingTestModeMock";
  return { default: M };
});
vi.mock("src/sections/evals/components/DatasetTestMode", () => {
  const M = React.forwardRef(() => <div />);
  M.displayName = "DatasetTestModeMock";
  return { default: M, JsonValueTree: () => <div /> };
});
vi.mock("src/sections/evals/components/TestPlayground", () => {
  const M = React.forwardRef(() => <div />);
  M.displayName = "TestPlaygroundMock";
  return { default: M };
});
vi.mock("src/api/evaluations/decision-models", () => ({
  default: () => ({ data: [] }),
  decisionModelsQueryKey: ["eval-decision-models"],
}));
vi.mock("src/sections/evals/components/ModelSelector", () => ({
  default: () => <div />,
  FAGI_MODEL_VALUES: new Set(["turing_large"]),
}));
vi.mock("src/sections/evals/components/InstructionEditor", () => ({
  default: ({ value, onChange, openModelMenuSignal }) => {
    capturedProps.modelMenuSignal = openModelMenuSignal;
    return (
      <textarea
        aria-label="Instructions"
        value={value ?? ""}
        onChange={(e) => onChange?.(e.target.value)}
      />
    );
  },
}));
vi.mock("src/sections/evals/components/LLMPromptEditor", () => ({
  default: () => <div />,
}));
vi.mock("src/sections/evals/components/CodeEvalEditor", () => ({
  default: () => <div />,
}));
vi.mock("src/sections/evals/components/OutputTypeConfig", () => ({
  default: () => <div />,
}));
vi.mock("src/sections/evals/components/FewShotExamples", () => ({
  default: () => <div />,
}));
vi.mock("src/sections/evals/components/CompositeDetailPanel", () => ({
  default: () => <div />,
}));
vi.mock("src/sections/tasks/components/TaskFilterBar", () => ({
  default: () => <div />,
}));
vi.mock(
  "src/sections/tasks/components/TaskLivePreview",
  async (importOriginal) => {
    const actual = await importOriginal();
    return { buildApiFilterArray: actual.buildApiFilterArray };
  },
);
vi.mock("src/sections/evals/components/EvalResultDisplay", () => ({
  default: () => <div />,
}));
vi.mock("src/sections/evals/hooks/useCreateEval", () => ({
  useCreateEval: () => ({
    mutateAsync: vi.fn(async () => ({ id: "draft-1" })),
  }),
}));
vi.mock("src/sections/evals/hooks/useEvalDetail", () => ({
  useUpdateEval: () => ({
    mutate: vi.fn(),
    mutateAsync: vi.fn(async () => ({})),
  }),
}));
vi.mock("src/sections/evals/hooks/useCompositeEval", () => ({
  useCreateCompositeEval: () => ({ mutateAsync: vi.fn() }),
}));
vi.mock("src/sections/evals/hooks/useCompositeChildrenKeys", () => ({
  useCompositeChildrenUnionKeys: () => [],
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useFeatureAllowed: () => ({ allowed: true, isLoading: false }),
    useFeatureLocked: (capability) => ({
      locked: lockedCapabilities.has(capability),
      isLoading: false,
    }),
    useFeatureDenied: () => false,
    useCapabilities: () => ({ data: undefined, isLoading: false }),
  };
});
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false, isCloud: true }),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));

const realMatchMedia = window.matchMedia;

// A viewport `width` px wide: min-width / max-width queries answer for it.
const setViewport = (width) => {
  window.matchMedia = vi.fn().mockImplementation((query) => {
    const min = /min-width:\s*([\d.]+)px/.exec(query);
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    const matches =
      (!min || width >= parseFloat(min[1])) &&
      (!max || width <= parseFloat(max[1]));
    return {
      matches,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    };
  });
};

// The app's theme, built as theme/index.jsx builds it: its Tabs default to
// the scrollable variant, which shows arrows when a strip is too narrow.
const appTheme = () => {
  const theme = createTheme({
    palette: palette("light"),
    typography,
    customShadows: customShadows("light"),
    shape: dsShape,
  });
  theme.components = componentsOverrides(theme);
  return theme;
};

const renderPicker = () =>
  render(
    <EvalPickerProvider
      source="simulation"
      sourceId="sim-1"
      sourceColumns={[]}
      existingEvals={[]}
      onEvalAdded={() => {}}
      onClose={() => {}}
    >
      <EvalPickerCreateNew onBack={() => {}} onSave={() => {}} />
    </EvalPickerProvider>,
    { theme: appTheme() },
  );

const nameField = () =>
  screen.getByPlaceholderText("e.g. hallucination_detector");
const mappingContent = () => screen.getByTestId("mapping-pane-content");
const firstPanel = () => document.querySelector(".first-panel");
const secondPanel = () => document.querySelector(".second-panel");
const resizeHandle = () => document.querySelector(".divider-handle");
const isShown = (el) => window.getComputedStyle(el).display !== "none";
// The width a panel gets: a stylesheet !important rule beats its inline
// percentage (jsdom's computed style does not weigh !important).
const panelWidth = (el) => {
  let width = el.style.width;
  const visit = (rules) => {
    for (const rule of rules) {
      if (rule.cssRules && !rule.selectorText) visit(rule.cssRules);
      if (!rule.selectorText || !rule.style) continue;
      let matches = false;
      try {
        matches = el.matches(rule.selectorText);
      } catch (error) {
        if (error.name !== "SyntaxError") throw error;
      }
      if (matches && rule.style.getPropertyPriority("width") === "important")
        width = rule.style.getPropertyValue("width").trim();
    }
  };
  for (const sheet of document.styleSheets) visit(sheet.cssRules);
  return width;
};
// A strip that falls back to scrolling (and its arrows) carries the
// scrollable scroller; a wrapping strip does not.
const scrolls = (tabName) =>
  !!screen
    .getByRole("tab", { name: tabName })
    .closest(".MuiTabs-root")
    .querySelector(".MuiTabs-scrollableX");

beforeEach(() => {
  capturedProps.simulation = null;
  capturedProps.modelMenuSignal = 0;
  lockedCapabilities.clear();
});

afterEach(() => {
  window.matchMedia = realMatchMedia;
});

describe("create new evaluation in the picker on a 390px phone", () => {
  beforeEach(() => setViewport(390));

  it("opens on the details form alone at full width", () => {
    renderPicker();

    expect(isShown(firstPanel())).toBe(true);
    expect(isShown(secondPanel())).toBe(false);
    expect(isShown(resizeHandle())).toBe(false);
    expect(panelWidth(firstPanel())).toBe("100%");
    expect(nameField()).toBeVisible();
    expect(mappingContent()).not.toBeVisible();
    expect(
      screen.getByRole("button", { name: "Variable mapping & test" }),
    ).toBeVisible();
  });

  it("goes to the mapping pane and comes back with a labelled Back", () => {
    renderPicker();

    fireEvent.click(
      screen.getByRole("button", { name: "Variable mapping & test" }),
    );

    expect(isShown(secondPanel())).toBe(true);
    expect(isShown(firstPanel())).toBe(false);
    expect(panelWidth(secondPanel())).toBe("100%");
    expect(mappingContent()).toBeVisible();
    expect(nameField()).not.toBeVisible();

    fireEvent.click(screen.getByRole("button", { name: "Back to details" }));

    expect(nameField()).toBeVisible();
    expect(mappingContent()).not.toBeVisible();
    expect(
      screen.getByRole("button", { name: "Variable mapping & test" }),
    ).toBeVisible();
  });

  it("keeps the mapping pane mounted while the details form shows", () => {
    renderPicker();
    const content = mappingContent();

    fireEvent.click(
      screen.getByRole("button", { name: "Variable mapping & test" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Back to details" }));

    expect(mappingContent()).toBe(content);
  });

  it("wraps the Single / Composite and type tabs instead of scrolling", () => {
    renderPicker();

    expect(scrolls("Single")).toBe(false);
    expect(scrolls("Agents")).toBe(false);
  });

  it("lets the two action buttons share the action bar's row", () => {
    renderPicker();

    const testButton = screen.getByRole("button", { name: "Test Evaluation" });
    const saveButton = screen.getByRole("button", {
      name: "Save & Add Evaluation",
    });
    expect(testButton).toHaveClass("MuiButton-fullWidth");
    expect(saveButton).toHaveClass("MuiButton-fullWidth");
    expect(window.getComputedStyle(testButton.parentElement).flexGrow).toBe(
      "1",
    );
    expect(window.getComputedStyle(saveButton.parentElement).flexGrow).toBe(
      "1",
    );
  });

  it("brings the details form back when a save is blocked by its name", async () => {
    renderPicker();
    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Pass if {{output}} is polite." },
    });
    // Ends with an underscore, which the save check refuses.
    fireEvent.change(nameField(), { target: { value: "polite_" } });
    await act(async () => {
      capturedProps.simulation.onReadyChange(true, { output: "col-1" });
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Variable mapping & test" }),
    );
    expect(nameField()).not.toBeVisible();

    const save = screen.getByRole("button", { name: "Save & Add Evaluation" });
    await waitFor(() => expect(save).toBeEnabled());
    await act(async () => {
      fireEvent.click(save);
    });

    expect(nameField()).toBeVisible();
    expect(
      screen.getByText(
        "Name cannot start or end with hyphens (-) or underscores (_)",
      ),
    ).toBeVisible();
  });

  it("shows the test pane when a test starts from the details form", async () => {
    renderPicker();
    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Pass if {{output}} is polite." },
    });
    fireEvent.change(nameField(), { target: { value: "polite_reply" } });
    await act(async () => {
      capturedProps.simulation.onReadyChange(true, { output: "col-1" });
    });
    expect(nameField()).toBeVisible();

    const testButton = screen.getByRole("button", { name: "Test Evaluation" });
    await waitFor(() => expect(testButton).toBeEnabled());
    await act(async () => {
      fireEvent.click(testButton);
    });

    expect(mappingContent()).toBeVisible();
    expect(nameField()).not.toBeVisible();
  });

  it("brings the details form back when the model menu has to open", async () => {
    lockedCapabilities.add(CAPABILITY.TURING_MODELS);
    renderPicker();
    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Pass if {{output}} is polite." },
    });
    fireEvent.change(nameField(), { target: { value: "polite_reply" } });
    await act(async () => {
      capturedProps.simulation.onReadyChange(true, { output: "col-1" });
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Variable mapping & test" }),
    );
    expect(nameField()).not.toBeVisible();
    const signalBefore = capturedProps.modelMenuSignal;

    // No model is picked, so the test asks for one in the details form.
    const testButton = screen.getByRole("button", { name: "Test Evaluation" });
    await waitFor(() => expect(testButton).toBeEnabled());
    await act(async () => {
      fireEvent.click(testButton);
    });

    expect(capturedProps.modelMenuSignal).toBeGreaterThan(signalBefore);
    expect(nameField()).toBeVisible();
    expect(mappingContent()).not.toBeVisible();
  });
});

describe.each([600, 1440])(
  "create new evaluation in the picker at %ipx",
  (width) => {
    beforeEach(() => setViewport(width));

    it("keeps both panes side by side with the resize handle", () => {
      renderPicker();

      expect(isShown(firstPanel())).toBe(true);
      expect(isShown(secondPanel())).toBe(true);
      expect(isShown(resizeHandle())).toBe(true);
      expect(firstPanel().style.width).toBe("55%");
      expect(secondPanel().style.width).toBe("45%");
      expect(panelWidth(firstPanel())).toBe("55%");
      expect(panelWidth(secondPanel())).toBe("45%");
      expect(nameField()).toBeVisible();
      expect(mappingContent()).toBeVisible();
      expect(
        screen.queryByRole("button", { name: "Variable mapping & test" }),
      ).toBeNull();
      expect(
        screen.queryByRole("button", { name: "Back to details" }),
      ).toBeNull();
    });

    it("keeps the tab strips and action buttons as they were", () => {
      renderPicker();

      expect(scrolls("Single")).toBe(true);
      expect(scrolls("Agents")).toBe(true);
      expect(
        screen.getByRole("button", { name: "Test Evaluation" }),
      ).not.toHaveClass("MuiButton-fullWidth");
      expect(
        screen.getByRole("button", { name: "Save & Add Evaluation" }),
      ).not.toHaveClass("MuiButton-fullWidth");
    });
  },
);
