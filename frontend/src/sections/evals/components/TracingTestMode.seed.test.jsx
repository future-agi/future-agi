import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "src/utils/test-utils";

// Eval Detail seeds the Tracing tab with the project, row type and mapping
// saved with the viewed version. Unlike initialProjectId (the task flow's
// lock), a seeded project stays changeable.
const PROJECT_ID = "00000000-0000-4000-8000-000000000902";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  exactFields: [],
}));

vi.mock("src/utils/axios", () => ({
  readQuery: mocks.get,
  default: { get: mocks.get, post: mocks.post },
  endpoints: {
    project: {
      getProjectById: (id) => `/projects/${id}`,
      getSpansForObserveProject: () => "/spans/",
      getTracesForObserveProject: () => "/traces/",
      projectSessionList: () => "/sessions/",
      getTrace: (id) => `/traces/${id}/`,
      getObservationSpan: (id) => `/span-details/${id}/`,
      listProjects: () => "/projects/",
      traceSession: "/sessions/",
      getCallLogs: "/calls/",
      getVoiceCallDetail: "/calls/detail/",
      getEvalAttributeList: () => "/eval-attributes/",
    },
    develop: {
      eval: {
        evalPlayground: "/eval-playground/",
        executeCompositeEval: (id) => `/composite/${id}/execute/`,
        executeCompositeEvalAdhoc: "/composite/execute/",
      },
    },
  },
}));
vi.mock("./useExactEvalAttributeFields", async (importOriginal) => ({
  ...(await importOriginal()),
  useExactEvalAttributeFields: () => ({
    data: mocks.exactFields,
    queryReadState: "complete",
    isFetching: false,
    fetchNextPage: vi.fn(),
    hasNextPage: false,
    isFetchingNextPage: false,
    isFetchNextPageError: false,
  }),
}));
vi.mock(
  "src/sections/tasks/components/TaskLivePreview",
  async (importOriginal) => ({
    buildApiFilterArray: (await importOriginal()).buildApiFilterArray,
  }),
);
vi.mock("src/sections/tasks/components/TaskFilterBar", () => ({
  default: ({ toolbarStart }) => toolbarStart || null,
}));
vi.mock("./DatasetTestMode", () => ({ JsonValueTree: () => null }));
vi.mock("./SpanRowList", () => ({ default: () => null }));
vi.mock("./EvalResultDisplay", () => ({ default: () => null }));
vi.mock("src/components/draggable-col-resizer", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => children,
}));
vi.mock("src/components/inline-audio/inline-row-audio", () => ({
  InlineAudio: () => null,
  RecordingGroup: () => null,
}));
vi.mock("../hooks/useErrorLocalizerPoll", () => ({
  default: () => ({
    state: { status: null, details: null, message: null },
    start: vi.fn(),
  }),
}));
vi.mock("../hooks/useCompositeEval", () => ({
  useExecuteCompositeEvalAdhoc: () => ({ mutateAsync: vi.fn() }),
}));

import TracingTestMode from "./TracingTestMode";

beforeEach(() => {
  vi.clearAllMocks();
  mocks.exactFields = [];
  mocks.get.mockImplementation(async (url) => {
    if (url === "/projects/") {
      return {
        data: {
          result: { projects: [{ id: PROJECT_ID, name: "Support bot" }] },
        },
      };
    }
    if (url === `/projects/${PROJECT_ID}`) {
      return {
        data: {
          result: { id: PROJECT_ID, name: "Support bot", source: "api" },
        },
      };
    }
    // Row lists stay pending: these tests are about the seeded inputs.
    return new Promise(() => {});
  });
});

const renderTracing = (props) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <TracingTestMode
        templateId="eval-template-1"
        variables={["output"]}
        hostsFilter
        {...props}
      />
    </QueryClientProvider>,
  );
};

describe("Tracing tab seeded from a saved version", () => {
  it("preselects the saved project in a picker the user can still change", async () => {
    const { container } = renderTracing({ seedProjectId: PROJECT_ID });
    expect(await screen.findByDisplayValue("Support bot")).toBeInTheDocument();
    expect(screen.getByPlaceholderText("Search projects...")).toBeEnabled();
    // An evaluator's parameters follow this box in one scroll area.
    expect(container.firstChild).toHaveStyle({ flexDirection: "column" });
    expect(container.firstChild).not.toHaveStyle({ height: "100%" });
  });

  it("reports the seeded project, row type and mapping for Save Version", async () => {
    const onTestMappingChange = vi.fn();
    renderTracing({
      seedProjectId: PROJECT_ID,
      seedRowType: "Trace",
      initialMapping: { output: "trace.output" },
      onTestMappingChange,
    });
    await waitFor(() =>
      expect(onTestMappingChange).toHaveBeenCalledWith({
        mapping: { output: "trace.output" },
        projectId: PROJECT_ID,
        rowType: "Trace",
      }),
    );
  });

  it("keeps a cleared variable empty and maps the ones never touched", async () => {
    mocks.exactFields = ["input", "output"];
    const onTestMappingChange = vi.fn();
    renderTracing({
      seedProjectId: PROJECT_ID,
      variables: ["input", "output"],
      initialMapping: { input: "" },
      onTestMappingChange,
    });
    await waitFor(() =>
      expect(onTestMappingChange).toHaveBeenLastCalledWith({
        mapping: { input: "", output: "output" },
        projectId: PROJECT_ID,
        rowType: "Span",
      }),
    );
  });

  it("starts on spans with no project when nothing was saved", async () => {
    const onTestMappingChange = vi.fn();
    renderTracing({ onTestMappingChange });
    await waitFor(() =>
      expect(onTestMappingChange).toHaveBeenCalledWith({
        mapping: {},
        projectId: null,
        rowType: "Span",
      }),
    );
    expect(screen.getByPlaceholderText("Search projects...")).toHaveValue("");
  });
});
