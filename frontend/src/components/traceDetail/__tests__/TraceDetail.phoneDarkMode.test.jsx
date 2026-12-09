import React from "react";
import merge from "lodash/merge";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createTheme, getContrastRatio } from "@mui/material/styles";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { palette } from "src/theme/palette";
import { defaultProps } from "src/theme/overrides/default-props";
import { tabs as tabsOverrides } from "src/theme/overrides/components/tabs";

import SpanDetailPane from "../SpanDetailPane";
import DrawerHeader from "../DrawerHeader";
import DrawerToolbar from "../DrawerToolbar";
import TraceDetailPanel from "../TraceDetailPanel";
import { cssAtWidth, setWindowWidth } from "./phoneWidth.helpers";

vi.mock("src/components/iconify", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ icon }) => <span data-icon={icon} />,
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false, isCloud: true, isEE: false }),
}));
vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({ data: undefined, isLoading: false }),
}));

// Match the app's dark palette and MuiTabs/MuiTab overrides (theme/overrides/
// index.js always merges default-props.jsx — including textColor: "inherit"
// and scrollable defaults — with components/tabs.js, which styles MuiTab
// directly at opacity 1 with text.primary / text.secondary), plus instant
// tooltip open so tests verify the full ID tooltip actually renders.
const darkAppTheme = (() => {
  const options = {
    palette: palette("dark"),
    spacing: (factor) => `${0.25 * factor}rem`,
  };
  const baseTheme = createTheme(options);
  const { MuiTabs: tabsDefaults, MuiTab: tabDefaults } =
    defaultProps(baseTheme);
  const { MuiTabs: tabsStyles, MuiTab: tabStyles } = tabsOverrides(baseTheme);
  return createTheme({
    ...options,
    components: {
      MuiTabs: merge({}, tabsDefaults, tabsStyles),
      MuiTab: merge({}, tabDefaults, tabStyles),
      MuiTooltip: {
        defaultProps: { enterDelay: 0, enterTouchDelay: 0 },
      },
    },
  });
})();

const normalizeColor = (value) => {
  const probe = document.createElement("span");
  probe.style.color = value.trim();
  return probe.style.color;
};

const SPAN_ID = "a1b2c3d4-e5f6-4789-abcd-ef0123456789";
const TRACE_ID = "34e7143f-b92d-49a3-b5c6-54137a9e0c11";
const START = "2026-11-27T04:48:39.000Z";
const TAB_NAMES = ["Preview", "Log View", "Evals", "Annotations", "Events"];

const originalMatchMedia = window.matchMedia;
const originalClipboard = Object.getOwnPropertyDescriptor(
  navigator,
  "clipboard",
);

const stubClipboard = () => {
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText },
    configurable: true,
  });
  return writeText;
};

const renderDarkSpanPane = () => {
  const span = {
    id: SPAN_ID,
    trace: TRACE_ID,
    name: "traced_run",
    observation_type: "chain",
    start_time: START,
    latency_ms: 55,
    input: "Check JSON payload",
    output: '{"ok": true}',
  };
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <SpanDetailPane
        entry={{ observation_span: span, children: [] }}
        allSpans={[{ observation_span: span, children: [] }]}
        traceStartTime={START}
        projectId="project-1"
        onClose={vi.fn()}
        readOnly
      />
    </QueryClientProvider>,
    { theme: darkAppTheme },
  );
};

describe("trace detail tabs and IDs at 390 px in dark mode", () => {
  beforeEach(() => {
    setWindowWidth(390);
  });

  afterEach(() => {
    window.matchMedia = originalMatchMedia;
    if (originalClipboard) {
      Object.defineProperty(navigator, "clipboard", originalClipboard);
    } else {
      delete navigator.clipboard;
    }
    vi.restoreAllMocks();
  });

  it("keeps every span detail tab label visible and unclipped at 390 px in dark mode", () => {
    renderDarkSpanPane();

    const previewTab = screen.getByRole("tab", { name: "Preview" });
    const tabs = previewTab.closest(".MuiTabs-root");
    expect(tabs).not.toBeNull();

    // Wrapped tab bar must not shrink and clip wrapped rows inside the column.
    expect(cssAtWidth(tabs, "flex-shrink", 390)).toBe("0");
    expect(tabs.querySelector(".MuiTabs-scroller")).toHaveClass("MuiTabs-fixed");
    expect(tabs.querySelector(".MuiTabs-scrollButtons")).toBeNull();

    const flexRow = tabs.querySelector(".MuiTabs-flexContainer");
    expect(cssAtWidth(flexRow, "flex-wrap", 390)).toBe("wrap");
    expect(cssAtWidth(flexRow, "padding-right", 390)).toBe("16px");

    for (const name of TAB_NAMES) {
      const tab = screen.getByRole("tab", { name });
      expect(tab).toBeVisible();
      expect(tab).toHaveTextContent(name);
      expect(tabs).toContainElement(tab);
    }

    // Dark-mode selected and unselected tab labels keep readable contrast.
    // default-props.jsx sets MuiTabs textColor="inherit", causing MUI's TabRoot
    // (styled(ButtonBase)) to inject a low-specificity `color: inherit` rule
    // after TabsRoot's `sx` rules in Emotion's stylesheet order. In the real
    // app, both CSS specificity (SpanDetailPane's `& .MuiTab-root(.Mui-selected)`)
    // and components/tabs.js's MuiTab styleOverrides resolve selected/unselected
    // tabs to text.primary / text.secondary at opacity 1; jsdom's
    // getComputedStyle ignores specificity, so darkAppTheme includes
    // components/tabs.js (matching theme/overrides/index.js) and we also verify
    // the specificity-aware cascade via cssAtWidth.
    const evalsTab = screen.getByRole("tab", { name: "Evals" });
    const previewColor = normalizeColor(cssAtWidth(previewTab, "color", 390));
    const evalsColor = normalizeColor(cssAtWidth(evalsTab, "color", 390));
    expect(previewTab).toHaveAttribute("aria-selected", "true");
    expect(previewTab).toHaveStyle({
      color: darkAppTheme.palette.text.primary,
      opacity: "1",
    });
    expect(previewColor).toBe(normalizeColor(darkAppTheme.palette.text.primary));
    expect(window.getComputedStyle(previewTab).boxShadow).toMatch(/inset/);
    expect(evalsTab).toHaveStyle({
      color: darkAppTheme.palette.text.secondary,
      opacity: "1",
    });
    expect(evalsColor).toBe(normalizeColor(darkAppTheme.palette.text.secondary));
    expect(
      getContrastRatio(darkAppTheme.palette.background.paper, previewColor),
    ).toBeGreaterThanOrEqual(4.5);
    expect(
      getContrastRatio(darkAppTheme.palette.background.paper, evalsColor),
    ).toBeGreaterThanOrEqual(4.5);
  });

  it("keeps drawer toolbar tabs bounded and horizontally scrollable at 390 px in dark mode", () => {
    render(
      <DrawerToolbar
        tabs={[
          {
            id: "trace",
            label: "Trace",
            icon: "solar:link-linear",
            isDefault: true,
          },
          { id: "view-1", label: "LLM spans only" },
          { id: "view-2", label: "Failed evals view" },
        ]}
        activeTabId="trace"
        onTabChange={vi.fn()}
        onCreateTab={vi.fn()}
        onFilterOpen={vi.fn()}
        onDisplayOpen={vi.fn()}
        rightSlot={<button type="button">Tree</button>}
      />,
      { theme: darkAppTheme },
    );

    const tabsGroup = screen.getByRole("button", {
      name: "Create new view",
    }).parentElement;
    const bar = tabsGroup.parentElement;

    expect(screen.getByText("Trace")).toBeVisible();
    expect(screen.getByText("LLM spans only")).toBeVisible();
    expect(screen.getByText("Failed evals view")).toBeVisible();
    expect(cssAtWidth(bar, "flex-wrap", 390)).toBe("wrap");
    expect(cssAtWidth(tabsGroup, "flex", 390)).toBe("1 1 auto");
    expect(cssAtWidth(tabsGroup, "max-width", 390)).toBe("100%");

    let scroller = screen.getByText("Failed evals view");
    while (
      scroller !== tabsGroup &&
      cssAtWidth(scroller, "overflow-x", 390) !== "auto"
    ) {
      scroller = scroller.parentElement;
    }
    expect(scroller).not.toBe(tabsGroup);
  });

  it("exposes the full span ID via tooltip and copy button at 390 px in dark mode", async () => {
    const writeText = stubClipboard();
    renderDarkSpanPane();

    const spanIdEl = screen.getByText(SPAN_ID);
    expect(screen.getByLabelText(SPAN_ID)).toBe(spanIdEl);
    expect(cssAtWidth(spanIdEl, "overflow", 390)).toBe("hidden");
    expect(cssAtWidth(spanIdEl, "text-overflow", 390)).toBe("ellipsis");
    expect(cssAtWidth(spanIdEl, "min-width", 390)).toBe("0");

    fireEvent.mouseOver(spanIdEl);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(SPAN_ID);

    const copyBtn = screen.getByRole("button", { name: "Copy Span ID" });
    expect(cssAtWidth(copyBtn, "flex-shrink", 390)).toBe("0");
    fireEvent.click(copyBtn);
    await vi.waitFor(() => expect(writeText).toHaveBeenCalledWith(SPAN_ID));
  });

  it("exposes the full trace ID via tooltip and copy button in DrawerHeader without adding a wrapper", async () => {
    const writeText = stubClipboard();
    render(
      <DrawerHeader
        open
        traceId={TRACE_ID}
        onClose={vi.fn()}
        onDownload={vi.fn()}
        onCompare={vi.fn()}
      />,
      { theme: darkAppTheme },
    );

    const idText = screen.getByTitle(TRACE_ID);
    expect(idText).toHaveTextContent(TRACE_ID);
    expect(cssAtWidth(idText, "display", 390)).toBe("inline-flex");
    // Tooltip clones Typography directly so parentElement remains the Trace ID group.
    const group = idText.parentElement;
    expect(group).toContainElement(screen.getByText("Trace ID:"));
    expect(group).toContainElement(
      screen.getByRole("button", { name: "Copy Trace ID" }),
    );

    fireEvent.mouseOver(idText);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(TRACE_ID);

    const head = screen.getByTestId("trace-id-head");
    const tail = screen.getByTestId("trace-id-tail");
    expect(cssAtWidth(head, "text-overflow", 390)).toBe("ellipsis");
    expect(cssAtWidth(tail, "flex-shrink", 390)).toBe("0");
    expect(tail).toHaveTextContent(TRACE_ID.slice(-8));

    const copyBtn = screen.getByRole("button", { name: "Copy Trace ID" });
    expect(cssAtWidth(copyBtn, "flex-shrink", 390)).toBe("0");
    fireEvent.click(copyBtn);
    await vi.waitFor(() => expect(writeText).toHaveBeenCalledWith(TRACE_ID));
  });

  it("exposes the full trace ID via tooltip and copy button in TraceDetailPanel at 390 px in dark mode", async () => {
    const writeText = stubClipboard();
    render(
      <QueryClientProvider client={new QueryClient()}>
        <TraceDetailPanel
          open
          traceId={TRACE_ID}
          projectId="project-1"
          onClose={vi.fn()}
        />
      </QueryClientProvider>,
      { theme: darkAppTheme },
    );

    const idEl = screen.getByText(TRACE_ID);
    expect(screen.getByLabelText(TRACE_ID)).toBe(idEl);
    expect(cssAtWidth(idEl, "text-overflow", 390)).toBe("ellipsis");

    fireEvent.mouseOver(idEl);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(TRACE_ID);

    const copyBtn = screen.getByRole("button", { name: "Copy Trace ID" });
    expect(cssAtWidth(copyBtn, "flex-shrink", 390)).toBe("0");
    fireEvent.click(copyBtn);
    await vi.waitFor(() => expect(writeText).toHaveBeenCalledWith(TRACE_ID));
  });
});
