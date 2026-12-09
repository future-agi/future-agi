import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createTheme } from "@mui/material/styles";
import { act, fireEvent, render, screen, within } from "src/utils/test-utils";
import { palette } from "src/theme/palette";
import SpanDetailPane from "../SpanDetailPane";
import { setWindowWidth } from "./phoneWidth.helpers";

const START = "2026-11-27T04:48:39Z";
const INPUT = `Write a haiku about autumn.\n${"unbroken".repeat(60)}`;
const OUTPUT = { result: "A quiet wind", reference: "unbroken".repeat(60) };
const entry = {
  observation_span: {
    id: "span-1",
    trace: "trace-1",
    name: "Chat completion",
    start_time: START,
    input: INPUT,
    output: OUTPUT,
  },
  children: [],
};
const matchMedia = window.matchMedia;

const renderPane = (width) => {
  setWindowWidth(width);
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SpanDetailPane
        entry={entry}
        allSpans={[entry]}
        traceStartTime={START}
        projectId="project-1"
        onClose={() => {}}
      />
    </QueryClientProvider>,
  );
};

const openRaw = (title) => {
  const header = screen.getByText(title, {
    selector: '[data-search-skip="true"] > *',
  }).parentElement;
  fireEvent.click(within(header).getByRole("button", { name: "Raw" }));
  return header.parentElement.querySelector("pre > code");
};

describe("raw span content", () => {
  afterEach(() => {
    window.matchMedia = matchMedia;
  });

  it.each([
    ["Input", INPUT],
    ["Output", JSON.stringify(OUTPUT, null, 2)],
  ])("wraps long lines in the Raw %s card on a phone", (title, text) => {
    renderPane(390);
    const code = openRaw(title);
    expect(code.textContent).toBe(text);
    expect(code).toHaveStyle({
      whiteSpace: "pre-wrap",
      overflowWrap: "anywhere",
    });
  });

  it("keeps the existing Raw formatting at 1440", () => {
    renderPane(1440);
    const code = openRaw("Input");
    expect(code).toHaveStyle({ whiteSpace: "pre" });
    expect(code.style.overflowWrap).toBe("");
  });
});

// ── L-36: wide-screen Raw cards say when a line runs past the edge ──────────
//
// jsdom has no layout, so the Raw viewport (the box whose child is Prism's
// PRE) reports a width we control and a scroll width from its longest line:
// unwrapped lines are 7px a character, wrapped (phone) lines always fit.

const CUE = "Scroll horizontally to read the full line →";
// The innermost element whose whole text is the cue (the arrow is its own
// span so it can be mirrored).
const isCue = (_, el) =>
  el?.textContent === CUE &&
  !Array.from(el.children).some((child) => child.textContent === CUE);
const SHORT = "Short note";
const layout = { viewport: 434 };
const widthGetters = {};
let observers = [];
const originalResizeObserver = globalThis.ResizeObserver;

const rawViewportPre = (el) =>
  el instanceof HTMLElement && el.firstElementChild?.tagName === "PRE"
    ? el.firstElementChild
    : null;

const installLayout = () => {
  for (const prop of ["clientWidth", "scrollWidth"]) {
    widthGetters[prop] = Object.getOwnPropertyDescriptor(
      HTMLElement.prototype,
      prop,
    );
  }
  Object.defineProperty(HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get() {
      return rawViewportPre(this) ? layout.viewport : 0;
    },
  });
  Object.defineProperty(HTMLElement.prototype, "scrollWidth", {
    configurable: true,
    get() {
      const pre = rawViewportPre(this);
      if (!pre) return 0;
      const code = pre.querySelector("code");
      if (code?.style.whiteSpace === "pre-wrap") return layout.viewport;
      const longest = Math.max(
        ...pre.textContent.split("\n").map((line) => line.length),
      );
      return Math.max(layout.viewport, longest * 7);
    },
  });
  observers = [];
  globalThis.ResizeObserver = class {
    constructor(callback) {
      this.callback = callback;
      this.targets = [];
      observers.push(this);
    }
    observe(target) {
      this.targets.push(target);
    }
    unobserve() {}
    disconnect() {
      this.targets = [];
    }
  };
};

const restoreLayout = () => {
  for (const [prop, descriptor] of Object.entries(widthGetters)) {
    if (descriptor)
      Object.defineProperty(HTMLElement.prototype, prop, descriptor);
    else delete HTMLElement.prototype[prop];
  }
  globalThis.ResizeObserver = originalResizeObserver;
  layout.viewport = 434;
};

// The Raw viewport changes size: only observers watching it are told.
const resizeRawViewport = (width) => {
  layout.viewport = width;
  act(() => {
    for (const observer of observers) {
      if (observer.targets.some((t) => rawViewportPre(t))) {
        observer.callback([], observer);
      }
    }
  });
};

const spanWith = (input, output) => ({
  observation_span: { ...entry.observation_span, input, output },
  children: [],
});

const renderSpan = (span, width = 1440, options) => {
  setWindowWidth(width);
  const client = new QueryClient();
  const ui = (s) => (
    <QueryClientProvider client={client}>
      <SpanDetailPane
        entry={s}
        allSpans={[s]}
        traceStartTime={START}
        projectId="project-1"
        onClose={() => {}}
      />
    </QueryClientProvider>
  );
  const view = render(ui(span), options);
  return { rerender: (next) => view.rerender(ui(next)) };
};

const cardOf = (title) =>
  screen.getByText(title, { selector: '[data-search-skip="true"] > *' })
    .parentElement.parentElement;

const selectMode = (title, mode) => {
  const header = cardOf(title).firstElementChild;
  fireEvent.click(within(header).getByRole("button", { name: mode }));
};

const rawViewportOf = (title) =>
  cardOf(title).querySelector("pre").parentElement;

describe("Raw cards at 1440 show a scroll cue only when a line overflows", () => {
  beforeEach(installLayout);
  afterEach(() => {
    restoreLayout();
    window.matchMedia = matchMedia;
  });

  it.each(["Input", "Output"])(
    "names one focusable Raw %s viewport and puts the cue right above it",
    (title) => {
      renderSpan(entry);
      selectMode(title, "Raw");
      const card = cardOf(title);
      const region = within(card).getByRole("region", {
        name: `Raw ${title}`,
      });
      const pre = card.querySelector("pre");
      expect(region).toBe(pre.parentElement);
      expect(region).toHaveAttribute("tabindex", "0");
      // One scrollport: the PRE itself is not a second horizontal scroller.
      expect(pre.style.overflow).not.toMatch(/auto|scroll/);
      expect(pre.style.overflowX).not.toMatch(/auto|scroll/);

      const cues = within(card).getAllByText(isCue);
      expect(cues).toHaveLength(1);
      const [cue] = cues;
      expect(region.previousElementSibling).toBe(cue);
      expect(region.contains(cue)).toBe(false);
      expect(cue.closest("[data-search-skip]")).not.toBeNull();
    },
  );

  it("keeps the Input and Output cues to their own cards", () => {
    renderSpan(entry);
    selectMode("Input", "Raw");
    expect(within(cardOf("Input")).getByText(isCue)).toBeInTheDocument();
    expect(within(cardOf("Output")).queryByText(isCue)).not.toBeInTheDocument();
    selectMode("Output", "Raw");
    expect(screen.getAllByText(isCue)).toHaveLength(2);
  });

  it("shows no cue or extra tab stop when every Raw line fits", () => {
    renderSpan(spanWith(SHORT, { result: "ok" }));
    selectMode("Input", "Raw");
    selectMode("Output", "Raw");
    expect(screen.queryByText(isCue)).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: /^Raw / })).toBeNull();
    expect(rawViewportOf("Input")).not.toHaveAttribute("tabindex");
    expect(rawViewportOf("Output")).not.toHaveAttribute("tabindex");
  });

  it("drops the cue and tab stop while the card is collapsed", () => {
    renderSpan(entry);
    selectMode("Input", "Raw");
    expect(screen.getByText(isCue)).toBeInTheDocument();
    fireEvent.click(cardOf("Input").firstElementChild);
    expect(screen.queryByText(isCue)).not.toBeInTheDocument();
    expect(rawViewportOf("Input")).not.toHaveAttribute("tabindex");
    fireEvent.click(cardOf("Input").firstElementChild);
    expect(screen.getByText(isCue)).toBeInTheDocument();
  });

  it("shows no cue for Markdown, YAML or Tree", () => {
    renderSpan(entry);
    expect(screen.queryByText(isCue)).not.toBeInTheDocument();
    selectMode("Output", "YAML");
    expect(screen.queryByText(isCue)).not.toBeInTheDocument();
    selectMode("Output", "Tree");
    expect(screen.queryByText(isCue)).not.toBeInTheDocument();
    selectMode("Output", "Raw");
    expect(screen.getByText(isCue)).toBeInTheDocument();
    selectMode("Output", "Markdown");
    expect(screen.queryByText(isCue)).not.toBeInTheDocument();
  });

  it("re-measures when the Raw viewport is resized", () => {
    layout.viewport = 8000;
    renderSpan(entry);
    selectMode("Input", "Raw");
    expect(screen.queryByText(isCue)).not.toBeInTheDocument();
    resizeRawViewport(434);
    expect(screen.getByText(isCue)).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Raw Input" })).toHaveAttribute(
      "tabindex",
      "0",
    );
    resizeRawViewport(8000);
    expect(screen.queryByText(isCue)).not.toBeInTheDocument();
  });

  it("re-measures when the content changes", () => {
    const view = renderSpan(spanWith(SHORT, { result: "ok" }));
    selectMode("Input", "Raw");
    expect(screen.queryByText(isCue)).not.toBeInTheDocument();
    view.rerender(spanWith(INPUT, { result: "ok" }));
    expect(screen.getByText(isCue)).toBeInTheDocument();
  });

  it("re-measures after web fonts finish loading", () => {
    const listeners = {};
    const fonts = {
      ready: new Promise(() => {}),
      addEventListener: (type, fn) => {
        listeners[type] = fn;
      },
      removeEventListener: (type) => {
        delete listeners[type];
      },
    };
    Object.defineProperty(document, "fonts", {
      configurable: true,
      value: fonts,
    });
    try {
      layout.viewport = 8000;
      renderSpan(entry);
      selectMode("Input", "Raw");
      expect(screen.queryByText(isCue)).not.toBeInTheDocument();
      layout.viewport = 434;
      act(() => listeners.loadingdone?.());
      expect(screen.getByText(isCue)).toBeInTheDocument();
    } finally {
      delete document.fonts;
    }
  });

  it("copies the true content, not the cue", async () => {
    // Never settles: the success toast is not what this checks.
    const writeText = vi.fn(() => new Promise(() => {}));
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    renderSpan(entry);
    selectMode("Input", "Raw");
    fireEvent.click(
      within(cardOf("Input").firstElementChild).getByRole("button", {
        name: "Copy",
      }),
    );
    fireEvent.click(
      await screen.findByRole("menuitem", { name: /Copy value/ }),
    );
    expect(writeText).toHaveBeenCalledWith(INPUT);
  });

  it("mirrors the cue arrow in right-to-left layouts", () => {
    renderSpan(entry, 1440, {
      theme: createTheme({ palette: palette("light"), direction: "rtl" }),
    });
    selectMode("Input", "Raw");
    const cue = screen.getByText(isCue);
    expect(within(cue).getByText("→")).toHaveStyle({
      transform: "scaleX(-1)",
    });
  });

  it("keeps the arrow unmirrored left-to-right", () => {
    renderSpan(entry);
    selectMode("Input", "Raw");
    expect(within(screen.getByText(isCue)).getByText("→")).not.toHaveStyle({
      transform: "scaleX(-1)",
    });
  });

  it.each([390, 360])(
    "wraps on a %ipx phone with no cue or extra tab stop",
    (width) => {
      renderSpan(entry, width);
      selectMode("Input", "Raw");
      selectMode("Output", "Raw");
      expect(screen.queryByText(isCue)).not.toBeInTheDocument();
      expect(screen.queryByRole("region", { name: /^Raw / })).toBeNull();
      expect(rawViewportOf("Input")).not.toHaveAttribute("tabindex");
    },
  );
});
