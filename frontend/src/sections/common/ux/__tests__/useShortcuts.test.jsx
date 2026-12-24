/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setLaunchVisibilityProvider } from "src/utils/launchVisibility";
import { fireEvent, render, screen } from "@testing-library/react";
import useShortcuts, {
  unavailableFor,
  useShortcutStore,
} from "../useShortcuts";
import ShortcutSheet from "src/sections/common/RowPanel/ShortcutSheet";
import useRowKeyboardNav from "src/sections/common/RowPanel/useRowKeyboardNav";

function Grid({ handlers }) {
  useShortcuts("grid", handlers);
  return (
    <div>
      <button type="button" role="tab">
        Runs across experiments
      </button>
      <input aria-label="Search rows" />
    </div>
  );
}

function RowPanel({ onNext }) {
  useRowKeyboardNav({ onNext, surface: "row" });
  return (
    <button type="button" role="tab">
      Runs across experiments
    </button>
  );
}

afterEach(() => useShortcutStore.setState({ stack: [], paletteOpen: false }));

describe("useShortcuts", () => {
  it("RV#1: after clicking a tab, J still moves the row", () => {
    const onNext = vi.fn();
    render(<RowPanel onNext={onNext} />);
    const tab = screen.getByRole("tab");
    fireEvent.click(tab);
    tab.focus();
    fireEvent.keyDown(document.activeElement, { key: "j" });
    expect(onNext).toHaveBeenCalledTimes(1);
  });

  it("binds by action, registers the surface, and never fires while typing", () => {
    const next = vi.fn();
    const density = vi.fn();
    const { unmount } = render(<Grid handlers={{ next, density }} />);
    expect(useShortcutStore.getState().current()).toBe("grid");
    screen.getByRole("tab").focus();
    fireEvent.keyDown(document.activeElement, { key: "d" });
    expect(density).toHaveBeenCalledTimes(1);
    screen.getByLabelText("Search rows").focus();
    fireEvent.keyDown(document.activeElement, { key: "j" });
    expect(next).not.toHaveBeenCalled();
    unmount();
    expect(useShortcutStore.getState().current()).toBeNull();
  });

  it("Enter on a focused button activates the button, not the shortcut", () => {
    const open = vi.fn();
    render(<Grid handlers={{ open }} />);
    screen.getByRole("tab").focus();
    fireEvent.keyDown(document.activeElement, { key: "Enter" });
    expect(open).not.toHaveBeenCalled();
    document.activeElement.blur();
    fireEvent.keyDown(document.body, { key: "Enter" });
    expect(open).toHaveBeenCalledTimes(1);
  });

  it("goes quiet while the palette is open", () => {
    const next = vi.fn();
    render(<Grid handlers={{ next }} />);
    useShortcutStore.getState().setPaletteOpen(true);
    fireEvent.keyDown(document.body, { key: "j" });
    expect(next).not.toHaveBeenCalled();
  });
});

// The results page and its open row panel both listen; the page was there
// first, so it gives up the keys the panel owns (release build, no provider).
describe("a page with an open row panel", () => {
  const listed = (action) =>
    document.querySelector(`[data-shortcut="${action}"]`);

  function Results({ open, page, panel }) {
    const when = () => !open;
    useShortcuts("results", {
      density: { run: page.density, when },
      reviewTab: { run: page.reviewTab, when },
      select: page.select,
    });
    return <Panel open={open} panel={panel} />;
  }
  function Panel({ open, panel }) {
    useRowKeyboardNav({
      enabled: open,
      surface: "drawer",
      onNext: panel.next,
      onClose: panel.close,
      keys: { diff: panel.diff, raw: panel.raw },
    });
    return null;
  }
  const mocks = (...names) =>
    Object.fromEntries(names.map((name) => [name, vi.fn()]));

  it("hands D and R to the panel and keeps the keys only the page has", () => {
    const page = mocks("density", "reviewTab", "select");
    const panel = mocks("next", "close", "diff", "raw");
    const { rerender } = render(
      <Results open={false} page={page} panel={panel} />,
    );
    fireEvent.keyDown(document.body, { key: "d" });
    expect(page.density).toHaveBeenCalledTimes(1);
    rerender(<Results open page={page} panel={panel} />);
    ["d", "r", "x", "Escape"].forEach((key) =>
      fireEvent.keyDown(document.body, { key }),
    );
    expect(page.density).toHaveBeenCalledTimes(1);
    expect(page.reviewTab).not.toHaveBeenCalled();
    expect(panel.diff).toHaveBeenCalledTimes(1);
    expect(panel.raw).toHaveBeenCalledTimes(1);
    expect(page.select).toHaveBeenCalledTimes(1);
    expect(panel.close).toHaveBeenCalledTimes(1);
  });

  it("lists in the ? sheet only the keys the panel handles", () => {
    const page = mocks("density", "reviewTab", "select");
    const panel = mocks("next", "close", "diff", "raw");
    const { rerender } = render(
      <Results open={false} page={page} panel={panel} />,
    );
    rerender(<Results open page={page} panel={panel} />);
    useShortcutStore.getState().openSheet();
    expect(useShortcutStore.getState().sheet.surface).toBe("drawer");
    render(<ShortcutSheet open onClose={() => {}} surface="drawer" />);
    // S skips on the Review tab, which listens itself.
    ["next", "diff", "raw", "escape", "skip"].forEach((action) =>
      expect(listed(action), action).not.toBeNull(),
    );
    ["prev", "copyLink", "full", "graphView", "submit"].forEach((action) =>
      expect(listed(action), action).toBeNull(),
    );
  });
});

describe("? where no screen registered its keys", () => {
  const TS = "d5a1e7c2-0b3f-4a8d-9e61-1c2b3a4d5e06";
  const surfaceAt = (path) => {
    window.history.replaceState(null, "", path);
    useShortcutStore.getState().openSheet();
    return useShortcutStore.getState().sheet.surface;
  };
  afterEach(() => {
    window.history.replaceState(null, "", "/");
    useShortcutStore.getState().closeSheet();
  });

  it("offers no page keys, except the annotate workspace's own", () => {
    expect(surfaceAt(`/dashboard/develop/${TS}?tab=experiments`)).toBeNull();
    expect(surfaceAt(`/dashboard/develop/experiment/${TS}/summary`)).toBeNull();
    expect(surfaceAt("/dashboard/annotations/queues/q1/annotate")).toBe(
      "review",
    );
  });
});

describe("routeSurface", async () => {
  const { surfaceForRoute } = await import("../routeSurface");
  const TS = "d5a1e7c2-0b3f-4a8d-9e61-1c2b3a4d5e06";
  it("maps routes to keymap surfaces", () => {
    expect(surfaceForRoute(`/dashboard/develop/${TS}`, "?tab=data")).toBe(
      "grid",
    );
    expect(
      surfaceForRoute(`/dashboard/develop/${TS}`, "?tab=experiments"),
    ).toBe("leaderboard");
    expect(surfaceForRoute(`/dashboard/develop/${TS}`, "?tab=data&row=x")).toBe(
      "row",
    );
    expect(surfaceForRoute(`/dashboard/develop/${TS}/compare/matrix`)).toBe(
      "matrix",
    );
    expect(surfaceForRoute(`/dashboard/develop/${TS}/compare/tasks`)).toBe(
      "taskCompare",
    );
    expect(surfaceForRoute(`/dashboard/develop/${TS}/compare/data`)).toBe(
      "results",
    );
    expect(surfaceForRoute("/dashboard/develop")).toBe("list");
    expect(surfaceForRoute("/dashboard/observe")).toBeNull();
  });

  beforeEach(() => {
    setLaunchVisibilityProvider({
      isLaunchBuild: () => false,
      isShortcutShown: () => true,
    });
  });

  afterEach(() => {
    setLaunchVisibilityProvider(null);
  });

  it("unavailable keys are named per surface and greyed in the sheet", () => {
    function TC({ off }) {
      useShortcuts("taskCompare", { diffOnly: () => {} }, { unavailable: off });
      return null;
    }
    const { rerender } = render(<TC off={{ diffOnly: "Needs two lanes" }} />);
    expect(unavailableFor("taskCompare")).toEqual({
      diffOnly: "Needs two lanes",
    });
    expect(unavailableFor("grid")).toEqual({});
    render(<ShortcutSheet open onClose={() => {}} surface="taskCompare" />);
    const row = document.querySelector('[data-shortcut="diffOnly"]');
    expect(row?.getAttribute("data-unavailable")).toBe("true");
    expect(row?.textContent).toContain("Needs two lanes");
    // R4 (D25): an action this screen has no handler for is hidden.
    expect(document.querySelector('[data-shortcut="nextDiff"]')).toBeNull();
    // Two lanes again → {} → nothing greyed (read when the sheet renders).
    rerender(<TC off={{}} />);
    expect(unavailableFor("taskCompare")).toEqual({});
  });
});
