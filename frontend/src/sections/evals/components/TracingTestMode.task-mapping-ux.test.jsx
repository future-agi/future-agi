import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";

const PROJECT_ID = "00000000-0000-4000-8000-000000000903";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  isFetchingExact: false,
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
    data: [...mocks.exactFields],
    queryReadState: "complete",
    isFetching: mocks.isFetchingExact,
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
  mocks.isFetchingExact = false;
  mocks.exactFields = ["attributes.input.value", "attributes.output.value"];
  mocks.get.mockImplementation(async (url) => {
    if (url === `/projects/${PROJECT_ID}`) {
      return {
        data: {
          result: { id: PROJECT_ID, name: "Support bot", source: "api" },
        },
      };
    }
    if (url === "/spans/") {
      return {
        data: {
          status: true,
          result: {
            config: [],
            table: [],
            metadata: { total_rows: 0, has_more: false, next_cursor: null },
          },
        },
      };
    }
    return { data: { result: {} } };
  });
});

const renderTaskMapping = (props = {}) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const ui = () => (
    <QueryClientProvider client={queryClient}>
      <TracingTestMode
        templateId="eval-template-1"
        variables={["input", "output"]}
        initialProjectId={PROJECT_ID}
        initialRowType="spans"
        taskMapping
        allowCustomFieldPath
        {...props}
      />
    </QueryClientProvider>
  );
  const view = render(ui());
  return { ...view, refresh: () => view.rerender(ui()) };
};

const mappingInputs = async () => {
  const section = await screen.findByTestId("task-variable-mapping-section");
  return within(section).findAllByPlaceholderText(
    "Search or type a path (e.g. attributes.input.value)",
  );
};

describe("TracingTestMode task variable mapping UX", () => {
  it("pins the Variable Mapping section sticky at the bottom in taskMapping mode", async () => {
    renderTaskMapping();

    const section = await screen.findByTestId("task-variable-mapping-section");
    const style = window.getComputedStyle(section);
    expect(style.position).toBe("sticky");
    expect(style.bottom).toBe("0px");
  });

  it("scopes attribute-search loading spinner to the active variable row without flashing sibling rows", async () => {
    mocks.isFetchingExact = true;
    renderTaskMapping();

    const section = await screen.findByTestId("task-variable-mapping-section");
    await waitFor(() => {
      const inputs = within(section).getAllByPlaceholderText(
        "Search or type a path (e.g. attributes.input.value)",
      );
      expect(inputs).toHaveLength(2);
      expect(inputs[0]).not.toBeDisabled();
    });

    // Neither row shows a spinner before a row is actively opened/edited,
    // and neither flashes the disabled "Loading columns..." placeholder.
    expect(within(section).queryAllByRole("progressbar")).toHaveLength(0);
    expect(
      within(section).queryByPlaceholderText("Loading columns..."),
    ).not.toBeInTheDocument();

    const inputs = within(section).getAllByPlaceholderText(
      "Search or type a path (e.g. attributes.input.value)",
    );
    // Autocomplete uses openOnFocus; a follow-up mouseDown on an already-focused
    // input toggles the popup back closed and fires onClose.
    fireEvent.focus(inputs[0]);

    // Only the actively edited row renders the attribute-search spinner.
    await waitFor(() => {
      expect(within(section).getAllByRole("progressbar")).toHaveLength(1);
    });
    expect(
      within(section).queryByPlaceholderText("Loading columns..."),
    ).not.toBeInTheDocument();
  });

  it("keeps a variable empty after its last character is deleted and the column list refreshes", async () => {
    mocks.exactFields = ["input", "output"];
    const onReadyChange = vi.fn();
    const { refresh } = renderTaskMapping({ onReadyChange });

    const [input, output] = await mappingInputs();
    await waitFor(() => expect(input).toHaveValue("input"));
    expect(output).toHaveValue("output");

    for (const value of ["inpu", "inp", "in", "i", ""]) {
      fireEvent.change(input, { target: { value } });
      expect(input).toHaveValue(value);
    }
    await waitFor(() =>
      expect(onReadyChange).toHaveBeenCalledWith(expect.any(Boolean), {
        input: "",
        output: "output",
      }),
    );
    mocks.exactFields = ["input", "output", "gen_ai.usage.input_tokens"];
    refresh();

    expect(input).toHaveValue("");
    expect(onReadyChange).toHaveBeenLastCalledWith(expect.any(Boolean), {
      input: "",
      output: "output",
    });
  });

  it("leaves a variable the saved eval has no mapping for empty when autoMapVariables is off", async () => {
    mocks.exactFields = ["input", "output"];
    renderTaskMapping({
      initialMapping: { output: "attributes.output.value" },
      autoMapVariables: false,
    });

    const [input, output] = await mappingInputs();
    await waitFor(() => expect(input).toBeEnabled());
    expect(input).toHaveValue("");
    expect(output).toHaveValue("attributes.output.value");
  });
});
