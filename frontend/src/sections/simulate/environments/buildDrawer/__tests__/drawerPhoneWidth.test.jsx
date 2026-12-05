import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import BuildEnvironmentDrawer from "../BuildEnvironmentDrawer";

const PHONE = 390;
const DESKTOP = 1440;

// A screen this wide: width queries answer as a browser would, anything else
// (reduced motion) doesn't match.
const viewport = (width) => (query) => {
  const min = /min-width:\s*([\d.]+)px/.exec(query);
  const max = /max-width:\s*([\d.]+)px/.exec(query);
  return {
    matches:
      Boolean(min || max) &&
      (!min || width >= Number(min[1])) &&
      (!max || width <= Number(max[1])),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  };
};

// jsdom does no layout and its getComputedStyle skips @media rules, so read
// what the real SideDrawer wrote for its paper from the stylesheets, keeping
// the media rules that hold on the stubbed screen. Later rules win: the paper's
// width rules share one selector and differ only by breakpoint.
function paperStyle(paper, properties) {
  const found = {};
  const collect = (rules) => {
    for (const rule of rules) {
      if (rule.selectorText) {
        let hit = false;
        try {
          hit = paper.matches(rule.selectorText);
        } catch {
          // A selector jsdom can't parse (vendor pseudo classes) isn't ours.
        }
        if (hit)
          for (const property of properties) {
            const value = rule.style.getPropertyValue(property);
            if (value) found[property] = value;
          }
      }
      const condition = rule.conditionText ?? rule.media?.mediaText;
      if (
        rule.cssRules &&
        (!condition || window.matchMedia(condition).matches)
      )
        collect(rule.cssRules);
    }
  };
  for (const sheet of document.styleSheets) collect(sheet.cssRules);
  return found;
}

const withClient = (ui) => (
  <QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>
);

const onlyPaper = () => {
  const papers = document.querySelectorAll(".MuiDrawer-paper");
  expect(papers).toHaveLength(1);
  return papers[0];
};

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("Build environment drawer on a phone (390 px) and a desktop (1440 px)", () => {
  it("is full width on a phone", () => {
    vi.stubGlobal("matchMedia", viewport(PHONE));
    render(withClient(<BuildEnvironmentDrawer open onClose={vi.fn()} />));
    expect(paperStyle(onlyPaper(), ["width", "max-width"])).toEqual({
      width: "100vw",
      "max-width": "100vw",
    });
  });

  it("keeps the desktop width and cap from sm up", () => {
    vi.stubGlobal("matchMedia", viewport(DESKTOP));
    render(withClient(<BuildEnvironmentDrawer open onClose={vi.fn()} />));
    expect(paperStyle(onlyPaper(), ["width", "max-width"])).toEqual({
      width: "960px",
      "max-width": "96vw",
    });
  });

  it("lets the layer header's title row wrap inside the full-width paper", async () => {
    vi.stubGlobal("matchMedia", viewport(PHONE));
    render(
      withClient(<BuildEnvironmentDrawer open onClose={vi.fn()} way="phone" />),
    );
    const row = await screen.findByTestId("layer-header-title-row");
    const paper = row.closest(".MuiDrawer-paper");
    expect(paper).not.toBeNull();
    expect(paperStyle(paper, ["width"]).width).toBe("100vw");
    expect(row).toHaveStyle({ flexWrap: "wrap" });
    expect(row).toHaveStyle({ minWidth: "0" });
  });
});
