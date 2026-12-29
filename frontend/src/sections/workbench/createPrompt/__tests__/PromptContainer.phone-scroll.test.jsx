import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";
import PromptContainer from "../PromptContainer";

let currentTab = "Playground";

vi.mock("../WorkbenchContext", () => ({
  usePromptWorkbenchContext: () => ({ currentTab }),
}));
vi.mock("../promptActions/PromptActions", () => ({
  default: () => <div>Prompt header and tabs</div>,
}));
vi.mock("../Playground", () => ({
  default: () => <div>Playground body</div>,
}));
vi.mock("../Evaluation", () => ({ default: () => <div>Evaluation body</div> }));
vi.mock("../Metrics/Metrics", () => ({ default: () => null }));
vi.mock("../Simulate", () => ({ default: () => null }));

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

function scrollerOf(text) {
  return screen.getByText(text).parentElement;
}

describe("Prompt page scrolling by screen width", () => {
  afterEach(() => {
    cleanup();
    window.matchMedia = realMatchMedia;
    currentTab = "Playground";
  });

  // At 390 the Playground scrolled in a short box under the tab bar, so the
  // model selector row slid half under the tabs. On a phone the header, the
  // tabs and the Playground now scroll together as one page.
  it("scrolls the header, tabs and Playground together on a 390px phone", () => {
    setWidth(390);
    render(<PromptContainer />);
    const page = scrollerOf("Playground body");
    expect(page).toContainElement(screen.getByText("Prompt header and tabs"));
    expect(getComputedStyle(page).overflowY).toBe("auto");
  });

  it("keeps the page fixed at 1440px so the Playground panes scroll on their own", () => {
    setWidth(1440);
    render(<PromptContainer />);
    expect(getComputedStyle(scrollerOf("Playground body")).overflow).toBe(
      "hidden",
    );
  });

  it("leaves the other tabs fixed on a phone", () => {
    setWidth(390);
    currentTab = "Evaluation";
    render(<PromptContainer />);
    expect(getComputedStyle(scrollerOf("Evaluation body")).overflow).toBe(
      "hidden",
    );
  });
});
