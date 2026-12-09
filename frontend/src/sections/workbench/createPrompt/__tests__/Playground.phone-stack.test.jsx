import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";
import Playground from "../Playground";

vi.mock("src/components/resizablePanels/ResizablePanels", () => {
  const SplitView = ({ leftPanel, rightPanel }) => (
    <div data-testid="split-view">
      {leftPanel}
      {rightPanel}
    </div>
  );
  SplitView.propTypes = {
    leftPanel: PropTypes.node,
    rightPanel: PropTypes.node,
  };
  return { default: SplitView };
});
vi.mock("../Playground/PromptSection", () => ({
  default: () => <div>Prompt pane</div>,
}));
vi.mock("../Playground/OutputSection/OutputSection", () => ({
  default: () => <div>Output pane</div>,
}));
vi.mock("../Playground/SpanRerunCompare", () => ({ default: () => null }));
vi.mock("src/components/VariableDrawer/VariableDrawer", () => ({
  default: () => null,
}));
vi.mock(
  "src/components/VariableDrawer/ImportDataset/ImportDatasetDrawer",
  () => ({ default: () => null }),
);
vi.mock("src/sections/workbench-v2/components/SavePromptTemplate", () => ({
  default: () => null,
}));
vi.mock("src/sections/workbench/ChoosePromptTemplateDrawer", () => ({
  ChoosePromptTemplateDrawer: () => null,
}));
vi.mock("../hooks/use-extract-all-variables", () => ({
  useExtractAllVariables: () => [],
}));
vi.mock("src/sections/workbench-v2/store/usePromptStore", () => ({
  usePromptStoreShallow: (selector) =>
    selector({
      selectTemplateDrawerOpen: false,
      setSelectTemplateDrawerOpen: vi.fn(),
      openSaveTemplate: false,
      setOpenSaveTemplate: vi.fn(),
    }),
}));
vi.mock("../WorkbenchContext", () => ({
  usePromptWorkbenchContext: () => ({
    promptGeneratingStatus: [],
    results: [],
    loadingPrompt: false,
    prompts: [{ prompts: [] }],
    placeholders: [[]],
    setPromptsByIndex: vi.fn(),
    modelConfig: [{}],
    setModelConfigByIndex: vi.fn(),
    variableDrawerOpen: false,
    setVariableDrawerOpen: vi.fn(),
    variableData: {},
    isImportDatasetDrawerOpen: false,
    setImportDatasetDrawerOpen: vi.fn(),
    setVariableData: vi.fn(),
    setPlaceholdersByIndex: vi.fn(),
    templateFormat: "mustache",
  }),
}));

// jsdom has no layout: the window width drives matchMedia, which MUI's
// useMediaQuery reads for the md breakpoint (900px).
const realMatchMedia = window.matchMedia;
function setWidth(width) {
  window.matchMedia = (query) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    const min = /min-width:\s*([\d.]+)px/.exec(query);
    const matches =
      (!max || width <= Number(max[1])) && (!min || width >= Number(min[1]));
    return {
      matches,
      media: query,
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    };
  };
}

describe("Playground layout by screen width", () => {
  beforeEach(() => {
    window.matchMedia = realMatchMedia;
  });
  afterEach(() => {
    cleanup();
    window.matchMedia = realMatchMedia;
  });

  it("stacks the prompt over the output on a 390px phone", () => {
    setWidth(390);
    render(<Playground />);
    expect(screen.queryByTestId("split-view")).toBeNull();
    const prompt = screen.getByText("Prompt pane");
    const output = screen.getByText("Output pane");
    expect(
      prompt.compareDocumentPosition(output) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    const stack = screen.getByTestId("playground-stack");
    expect(stack).toContainElement(prompt);
    expect(stack).toContainElement(output);
  });

  it("does not scroll in its own box under the tab bar on a 390px phone", () => {
    setWidth(390);
    render(<Playground />);
    const stack = screen.getByTestId("playground-stack");
    expect(getComputedStyle(stack).overflowY).not.toBe("auto");
    expect(getComputedStyle(stack.parentElement).overflow).not.toBe("hidden");
  });

  it("keeps the resizable side-by-side split at 1440px", () => {
    setWidth(1440);
    render(<Playground />);
    const split = screen.getByTestId("split-view");
    expect(split).toContainElement(screen.getByText("Prompt pane"));
    expect(split).toContainElement(screen.getByText("Output pane"));
    expect(screen.queryByTestId("playground-stack")).toBeNull();
  });
});
