import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, userEvent } from "src/utils/test-utils";
import { ObserveHeaderContext } from "src/sections/project/context/ObserveHeaderContext";
import ObserveTabBar from "../ObserveTabBar";

vi.mock("src/hooks/useCapabilities", async (original) => ({
  ...(await original()),
  useFeatureDenied: () => false,
}));
vi.mock("src/api/project/saved-views", () => ({
  useGetSavedViews: () => ({ data: { custom_views: [] } }),
  useCreateSavedView: () => ({ mutate: vi.fn() }),
  useUpdateSavedView: () => ({ mutate: vi.fn() }),
  useDeleteSavedView: () => ({ mutate: vi.fn() }),
  useReorderSavedViews: () => ({ mutate: vi.fn() }),
  getOwnViewNames: () => [],
}));

function renderStrip(viewport, width, content) {
  vi.stubGlobal("matchMedia", (query) => ({
    matches: query.includes("max-width:599.95px") && viewport < 600,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
  vi.spyOn(Element.prototype, "clientWidth", "get").mockImplementation(
    function () {
      return this.hasAttribute("data-observe-tab-strip") ? width : width + 30;
    },
  );
  vi.spyOn(Element.prototype, "scrollWidth", "get").mockReturnValue(content);
  render(
    <ObserveHeaderContext.Provider
      value={{ headerConfig: {}, getViewConfig: () => ({}) }}
    >
      <ObserveTabBar projectId="p1" activeTab="traces" onTabChange={() => {}} />
    </ObserveHeaderContext.Provider>,
  );
  return document.querySelector("[data-observe-tab-strip]");
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const left = "Scroll tabs left";
const right = "Scroll tabs right";

describe("Observe tab strip scroll cues", () => {
  it.each([360, 390])(
    "shows which way to scroll the overflowing tabs at %ipx",
    async (viewport) => {
      const user = userEvent.setup();
      const strip = renderStrip(viewport, 296, 480);
      expect(
        screen.queryByRole("button", { name: left }),
      ).not.toBeInTheDocument();
      const forward = screen.getByRole("button", { name: right });
      forward.focus();
      await user.keyboard("{Enter}");
      expect(strip.scrollLeft).toBeGreaterThan(0);
      strip.scrollLeft = 184;
      fireEvent.scroll(strip);
      expect(
        screen.queryByRole("button", { name: right }),
      ).not.toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: left }));
      expect(strip.scrollLeft).toBeLessThan(184);
    },
  );

  it("returns to the starting tabs even when the second cue narrows the strip", async () => {
    const user = userEvent.setup();
    const strip = renderStrip(360, 296, 600);
    await user.click(screen.getByRole("button", { name: right }));
    expect(strip.scrollLeft).toBeGreaterThan(0);

    Object.defineProperty(strip, "clientWidth", { value: 262 });
    await user.click(screen.getByRole("button", { name: left }));
    expect(strip.scrollLeft).toBe(0);
    expect(screen.getByRole("button", { name: "Trace" })).toHaveFocus();
  });

  it("has no cues on a phone when all tabs fit", () => {
    renderStrip(390, 320, 315);
    expect(
      screen.queryByRole("button", { name: /Scroll tabs/ }),
    ).not.toBeInTheDocument();
  });

  it("removes the cue when all tabs fit in the wider rail", () => {
    const strip = renderStrip(390, 296, 480);
    expect(screen.getByRole("button", { name: right })).toBeVisible();

    // The cue still takes up space at the first measurement after a resize.
    Object.defineProperty(strip.parentElement, "clientWidth", { value: 510 });
    fireEvent.scroll(strip);
    expect(
      screen.queryByRole("button", { name: /Scroll tabs/ }),
    ).not.toBeInTheDocument();
  });

  it("renders no cues at 1440 even with many saved tabs", () => {
    renderStrip(1440, 550, 850);
    expect(
      screen.queryByRole("button", { name: /Scroll tabs/ }),
    ).not.toBeInTheDocument();
  });
});
