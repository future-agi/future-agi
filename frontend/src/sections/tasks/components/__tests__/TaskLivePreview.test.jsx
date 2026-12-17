import { createTheme } from "@mui/material/styles";
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { useForm } from "react-hook-form";
import { ErrorBoundary } from "react-error-boundary";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { INVALID_MAPPING_LABEL } from "src/sections/evals/utils/evalMappingPath";
import TaskLivePreview from "../TaskLivePreview";
import { narrowPreviewStatus } from "../previewCounts";

const axiosGetMock = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", () => ({
  readQuery: axiosGetMock,
  default: { get: axiosGetMock },
  endpoints: {
    project: {
      getSpansForObserveProject: () => "/tracer/observe-project-spans/",
      getTracesForObserveProject: () => "/tracer/observe-project-traces/",
      projectSessionList: () => "/tracer/project-session-list/",
      getTrace: (id) => `/tracer/trace/${id}/`,
      getObservationSpan: (id) => `/tracer/span/${id}/`,
      traceSession: "/tracer/trace-session/",
      getCallLogs: "/tracer/call-logs/",
      getVoiceCallDetail: "/tracer/voice-call-detail/",
    },
  },
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid="icon">{icon}</span>,
}));

vi.mock("src/sections/evals/components/DatasetTestMode", () => ({
  JsonValueTree: () => <span>json value</span>,
}));

vi.mock("src/sections/evals/components/EvalResultDisplay", () => ({
  default: () => <div>eval result</div>,
}));

vi.mock("src/sections/evals/components/SpanRowList", () => ({
  default: () => <div>span rows</div>,
}));

const renderPreview = (evalsDetails, onTestStateChange) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  const Harness = () => {
    const { control } = useForm({
      defaultValues: {
        filters: [],
        startDate: null,
        endDate: null,
        rowType: "spans",
        evalsDetails,
      },
    });
    return (
      <TaskLivePreview
        control={control}
        projectId="project-1"
        onTestStateChange={onTestStateChange}
      />
    );
  };

  return render(
    <QueryClientProvider client={queryClient}>
      <Harness />
    </QueryClientProvider>,
  );
};

// The saved value that crashed production was an object. Its inner shape was
// never recoverable from the report, so these tests assert on the value being a
// non-string — which is the whole gate — and never on a particular inner shape.
const OBJECT_MAPPING_VALUE = { value: "output.value" };
const SPAN_ROW = {
  span_id: "span-1",
  trace_id: "trace-1",
  project_id: "project-1",
  start_time: "2026-09-01T12:01:02.123456Z",
  observation_type: "SPAN",
  service_name: "test-service",
  _version: "1",
  output: { value: "hi" },
};
const SPAN_LIST_RESPONSE = {
  data: {
    status: true,
    result: {
      table: [SPAN_ROW],
      metadata: { total_rows: 1, has_more: false, next_cursor: null },
      config: [],
    },
  },
};

const previewRead = async (url) => {
  if (url === "/tracer/observe-project-spans/") return SPAN_LIST_RESPONSE;
  if (url === "/tracer/span/span-1/")
    return {
      data: {
        status: true,
        result: { observation_span: { ...SPAN_ROW, id: SPAN_ROW.span_id } },
      },
    };
  throw new Error(`Unexpected GET ${url}`);
};

it("does not report a final no-match phone status until the search is exhausted", async () => {
  let searchesRemain = true;
  let nextCursor = 0;
  axiosGetMock.mockReset();
  axiosGetMock.mockImplementation(async () => ({
    data: {
      status: true,
      result: {
        table: [],
        metadata: {
          total_rows: 0,
          has_more: searchesRemain,
          next_cursor: searchesRemain ? `checkpoint-${++nextCursor}` : null,
        },
        config: [],
      },
    },
  }));
  const onTestStateChange = vi.fn();
  renderPreview([], onTestStateChange);

  const continueSearch = await screen.findByRole("button", {
    name: "Continue search",
  });
  const status = () =>
    narrowPreviewStatus("project-1", onTestStateChange.mock.lastCall[0]);
  expect(status()).toBe(
    "No matching rows found so far. Continue in Matching row.",
  );

  searchesRemain = false;
  fireEvent.click(continueSearch);
  await screen.findByText("No matching rows in this window yet");
  expect(status()).toBe("No rows match in this time window");
});

describe("TaskLivePreview — variable mapping", () => {
  beforeEach(() => {
    axiosGetMock.mockReset();
    axiosGetMock.mockImplementation(previewRead);
  });

  it("renders a mapping whose value is an object instead of tearing down the page", async () => {
    renderPreview([
      {
        id: "eval-1",
        name: "Groundedness",
        mapping: { context: OBJECT_MAPPING_VALUE, answer: "output.value" },
      },
    ]);

    expect(await screen.findByText("Variable Mapping")).toBeInTheDocument();
    expect(screen.getByText("context")).toBeInTheDocument();
    expect(screen.getByText("answer")).toBeInTheDocument();
    expect(screen.getByText(INVALID_MAPPING_LABEL)).toBeInTheDocument();
    expect(screen.queryByText("[object Object]")).not.toBeInTheDocument();
  });

  it("flags the object value as invalid while the path value stays resolved", async () => {
    renderPreview([
      {
        id: "eval-1",
        name: "Groundedness",
        mapping: {
          context: OBJECT_MAPPING_VALUE,
          answer: "output.value",
          absent: "nope.not.here",
        },
      },
    ]);

    // Every hit is forced to "unknown" until spanDetail resolves, which also
    // suppresses "(not in row)". Awaiting it therefore pins the assertions
    // below to the post-resolution render — asserting its absence would have
    // passed mid-fetch and proved nothing about resolution.
    expect(await screen.findByText("(not in row)")).toBeInTheDocument();
    expect(screen.getByText("output.value")).toBeInTheDocument();
    expect(screen.getByText(INVALID_MAPPING_LABEL)).toBeInTheDocument();
    // Only the absent path warns, so output.value genuinely resolved.
    expect(screen.getAllByText("(not in row)")).toHaveLength(1);
  });
});

describe("TaskLivePreview — app error boundary", () => {
  beforeEach(() => {
    axiosGetMock.mockReset();
    axiosGetMock.mockImplementation(previewRead);
  });

  it("does not trip the boundary that wraps the whole app", async () => {
    // app.jsx wraps <Router /> in this same react-error-boundary with no reset
    // on navigation, so anything thrown while rendering a mapping takes the
    // whole application down until a reload — that was the reported symptom.
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    const Harness = () => {
      const { control } = useForm({
        defaultValues: {
          filters: [],
          startDate: null,
          endDate: null,
          rowType: "spans",
          evalsDetails: [
            {
              id: "eval-1",
              name: "Groundedness",
              mapping: { context: OBJECT_MAPPING_VALUE },
            },
          ],
        },
      });
      return <TaskLivePreview control={control} projectId="project-1" />;
    };

    render(
      <QueryClientProvider client={queryClient}>
        <ErrorBoundary
          FallbackComponent={() => <div>application error boundary</div>}
        >
          <Harness />
        </ErrorBoundary>
      </QueryClientProvider>,
    );

    expect(await screen.findByText("Variable Mapping")).toBeInTheDocument();
    expect(
      screen.queryByText("application error boundary"),
    ).not.toBeInTheDocument();
  });
});

const LONG_NAME = "very-long-span-name-".repeat(10);
const SHORT_NAME = "short-span-name-in-a-narrow-column";
const namedSpanRead = (name) => async (url) => {
  if (url === "/tracer/span/span-1/")
    return {
      data: {
        status: true,
        result: {
          observation_span: {
            ...SPAN_ROW,
            id: SPAN_ROW.span_id,
            name,
          },
        },
      },
    };
  return previewRead(url);
};
const longNameRead = namedSpanRead(LONG_NAME);

// jsdom has no layout: a plain value cell whose text is listed here reports
// more content than its two-line clamp shows; every other element fits.
const reportClipped = (texts) => {
  Object.defineProperty(HTMLElement.prototype, "scrollHeight", {
    configurable: true,
    get() {
      const clipped =
        this.dataset?.testid === "row-plain-value" &&
        texts.includes(this.textContent);
      return clipped ? 64 : 32;
    },
  });
  Object.defineProperty(HTMLElement.prototype, "clientHeight", {
    configurable: true,
    get: () => 32,
  });
};

describe("TaskLivePreview — row values", () => {
  beforeEach(() => {
    axiosGetMock.mockReset();
    axiosGetMock.mockImplementation(previewRead);
  });

  afterEach(() => {
    delete HTMLElement.prototype.scrollHeight;
    delete HTMLElement.prototype.clientHeight;
  });

  it("shows plain values in the normal text colour, not a link colour", async () => {
    renderPreview([]);

    const value = await screen.findByText("test-service");
    const { palette } = createTheme();
    expect(value).toHaveStyle({ color: palette.text.primary });
    expect(value).not.toHaveStyle({ color: palette.primary.main });
    expect(value).not.toHaveStyle({ cursor: "pointer" });
  });

  it("offers a named button only for a value its clamp cuts off", async () => {
    axiosGetMock.mockImplementation(longNameRead);
    reportClipped([LONG_NAME]);
    renderPreview([]);

    fireEvent.click(await screen.findByRole("button", { name: /Details/ }));
    const toggle = await screen.findByRole("button", {
      name: "Show whole value",
    });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    const toggles = screen.getAllByRole("button", {
      name: /show (whole value|less)/i,
    });
    expect(toggles).toHaveLength(1);

    fireEvent.click(toggle);

    expect(screen.getByRole("button", { name: "Show less" })).toHaveAttribute(
      "aria-expanded",
      "true",
    );
  });

  // Walk review: a value under 120 characters in a narrow column was cut at
  // two lines with no way to read the rest.
  it("offers Show whole value for a short value that a narrow column cuts off", async () => {
    axiosGetMock.mockImplementation(namedSpanRead(SHORT_NAME));
    reportClipped([SHORT_NAME]);
    renderPreview([]);

    fireEvent.click(await screen.findByRole("button", { name: /Details/ }));
    const toggle = await screen.findByRole("button", {
      name: "Show whole value",
    });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(toggle);
    expect(screen.getByRole("button", { name: "Show less" })).toHaveAttribute(
      "aria-expanded",
      "true",
    );
  });

  it("offers no Show whole value for a long value that fits its two lines", async () => {
    axiosGetMock.mockImplementation(longNameRead);
    reportClipped([]);
    renderPreview([]);

    // The raw span name sits behind the Matching row's Details toggle.
    fireEvent.click(await screen.findByRole("button", { name: /Details/ }));
    expect(await screen.findAllByText(LONG_NAME)).not.toHaveLength(0);
    expect(
      screen.queryByRole("button", { name: /show (whole value|less)/i }),
    ).not.toBeInTheDocument();
  });
});

describe("TaskLivePreview — row table scroll cue", () => {
  let scrollTopValue;

  beforeEach(() => {
    scrollTopValue = 0;
    axiosGetMock.mockReset();
    axiosGetMock.mockImplementation(previewRead);
    // jsdom has no layout, so give every element a 400px tall content area in
    // a 200px tall box.
    Object.defineProperty(HTMLElement.prototype, "scrollHeight", {
      configurable: true,
      get: () => 400,
    });
    Object.defineProperty(HTMLElement.prototype, "clientHeight", {
      configurable: true,
      get: () => 200,
    });
    Object.defineProperty(HTMLElement.prototype, "scrollTop", {
      configurable: true,
      get: () => scrollTopValue,
      set: () => {},
    });
  });

  afterEach(() => {
    delete HTMLElement.prototype.scrollHeight;
    delete HTMLElement.prototype.clientHeight;
    delete HTMLElement.prototype.scrollTop;
  });

  it("labels the bottom edge while more rows are below and clears it at the end", async () => {
    renderPreview([]);

    const cue = await screen.findByTestId("row-table-scroll-cue");
    expect(cue).toHaveAttribute("aria-hidden", "true");
    // Walk grade: a bare fade over a half-cut row did not read as "scroll";
    // the cue says so in words.
    expect(cue).toHaveTextContent("More fields below");

    scrollTopValue = 200;
    fireEvent.scroll(screen.getByTestId("row-table-scroll"));

    expect(
      screen.queryByTestId("row-table-scroll-cue"),
    ).not.toBeInTheDocument();

    scrollTopValue = 50;
    fireEvent.scroll(screen.getByTestId("row-table-scroll"));

    expect(screen.getByTestId("row-table-scroll-cue")).toBeInTheDocument();
  });

  // Grade: laid over the rows' bottom edge, the "More fields below" chip sat
  // on the end_time row. It is now a row of its own right under the rows, not
  // a child of the scrolled list, so it never covers a field.
  it("puts the rows cue in a row of its own under the rows", async () => {
    renderPreview([]);

    const cue = await screen.findByTestId("row-table-scroll-cue");
    const scroller = screen.getByTestId("row-table-scroll");
    expect(scroller).not.toContainElement(cue);
    expect(cue.previousElementSibling).toBe(scroller);
    expect(cue).not.toHaveStyle({ position: "absolute" });
  });

  // Walk grade: the preview ran past the panel's bottom edge, cutting a row
  // there with no cue, because only the table inside it had one.
  it("labels the panel's bottom edge while more of the preview is below", async () => {
    renderPreview([]);

    const cue = await screen.findByTestId("row-preview-scroll-cue");
    const scroller = screen.getByTestId("row-preview-scroll");
    expect(cue).toHaveTextContent("More below");
    expect(cue).toHaveAttribute("aria-hidden", "true");
    expect(cue).not.toHaveStyle({ position: "absolute" });
    expect(scroller.nextElementSibling).toBe(cue);
    expect(scroller).not.toContainElement(cue);
    expect(scroller).toContainElement(
      await screen.findByTestId("row-table-scroll"),
    );

    scrollTopValue = 200;
    fireEvent.scroll(scroller);
    expect(
      screen.queryByTestId("row-preview-scroll-cue"),
    ).not.toBeInTheDocument();
  });
});
