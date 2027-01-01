import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { setRealBackendForTests } from "src/sections/develop/realBackendCaps";
import { openAddData, closeAddData } from "../addDataStore";
import AddDataSheet from "../AddDataSheet";
import PreviewPane from "../PreviewPane";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  navigate: vi.fn(),
  snackbar: vi.fn(),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      get: (...args) => mocks.get(...args),
      post: (...args) => mocks.post(...args),
      put: vi.fn(),
      patch: vi.fn(),
      delete: vi.fn(),
    },
  };
});

vi.mock("react-router-dom", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useNavigate: () => mocks.navigate,
  };
});

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    enqueueSnackbar: (...args) => mocks.snackbar(...args),
    closeSnackbar: vi.fn(),
  };
});

vi.mock("src/sections/develop/realBackendCaps", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    gridWritesClassic: () => false,
  };
});

vi.mock("src/api/develop/develop-detail", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useDevelopDatasetList: () => ({
      data: [{ datasetId: "ds-1", name: "Existing Dataset" }],
    }),
    useGetDatasetColumns: () => ({ data: [] }),
  };
});

describe("AddDataSheet new dataset creation and preview row IDs", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    setRealBackendForTests(true);
    mocks.get.mockResolvedValue({
      data: {
        result: {
          projects: [{ id: "proj-1", name: "Support Prod" }],
        },
      },
    });
  });

  afterEach(() => {
    closeAddData();
    setRealBackendForTests(null);
    cleanup();
  });

  // The served imports route (`model-hub/datasets/imports/`): one reply per op.
  const IMPORTS = "/model-hub/datasets/imports/";
  const servedImports = ({ preview, done }) =>
    mocks.post.mockImplementation((url, body) => {
      if (url !== IMPORTS) return Promise.resolve({ data: { result: {} } });
      return Promise.resolve({
        data: { result: body.op === "commit" ? done : preview },
      });
    });
  const calls = (op) =>
    mocks.post.mock.calls.filter(
      ([url, body]) => url === IMPORTS && body.op === op,
    );

  it("creates a New dataset from sessions through the imports route: one row per session, with its turns previewed", async () => {
    servedImports({
      preview: {
        preview_id: "preview-sessions",
        columns: [
          { name: "input", data_type: "text" },
          { name: "output", data_type: "text" },
          { name: "session_id", data_type: "text" },
          { name: "conversation", data_type: "json" },
        ],
        items: [
          {
            temp_id: "0",
            status: "new",
            session_id: "sess-alpha-101",
            cells: {
              input: "Where is my refund?",
              output: "It was sent on Monday.",
              session_id: "sess-alpha-101",
              conversation: {
                turns: [
                  { input: "Where is my refund?", output: "Let me check." },
                  { input: "Any news?", output: "It was sent on Monday." },
                ],
              },
            },
          },
          {
            temp_id: "1",
            status: "new",
            session_id: "sess-beta-202",
            cells: {
              input: "Cancel my plan",
              output: "Done.",
              session_id: "sess-beta-202",
              conversation: {
                turns: [{ input: "Cancel my plan", output: "Done." }],
              },
            },
          },
        ],
        total: 2,
        summary: { add: 2, skip_duplicates: 0, needs_review: 2, rejected: 0 },
      },
      done: {
        job_id: "job-1",
        state: "done",
        dataset_id: "ds-new-sessions",
        done: 2,
        total: 2,
        error: null,
        result: {
          dataset_id: "ds-new-sessions",
          dataset_name: "Support Prod · sessions",
          rows_created: 2,
          added: 2,
        },
      },
    });

    openAddData({
      source: {
        kind: "sessions",
        project_id: "proj-1",
        session_ids: ["sess-alpha-101", "sess-beta-202"],
      },
      target: { dataset_id: "ds-1" },
    });

    render(<AddDataSheet />);

    // Verify "New dataset" option is enabled in the target dropdown.
    const targetInput = await screen.findByTestId("add-data-target");
    fireEvent.mouseDown(
      targetInput.parentElement.querySelector('[role="combobox"]'),
    );
    const listbox = await screen.findByRole("listbox");
    const newOption = within(listbox).getByRole("option", {
      name: /New dataset/i,
    });
    expect(newOption).not.toHaveAttribute("aria-disabled", "true");
    expect(newOption).not.toHaveTextContent(/not available here yet/i);
    fireEvent.click(newOption);

    // One preview row per session, with what was said, never an empty card.
    const rowIds = await screen.findAllByTestId("add-data-preview-row-id");
    expect(rowIds).toHaveLength(2);
    expect(rowIds.map((el) => el.textContent)).toEqual(
      expect.arrayContaining([
        expect.stringContaining("sess-alpha-101"),
        expect.stringContaining("sess-beta-202"),
      ]),
    );
    expect(screen.getByText("Where is my refund?")).toBeInTheDocument();
    expect(screen.getByText(/^2 turns/)).toBeInTheDocument();
    expect(screen.queryByText("No conversation recorded")).toBeNull();
    expect(screen.queryByText("Untitled conversation")).toBeNull();

    const commitBtn = screen.getByTestId("add-data-commit");
    await waitFor(() => expect(commitBtn).toBeEnabled());
    // The button promises what the preview lists: two rows, one per session.
    expect(commitBtn).toHaveTextContent("Create dataset with 2 rows");
    fireEvent.click(commitBtn);

    await waitFor(() => expect(calls("commit")).toHaveLength(1));
    const [, committed] = calls("commit")[0];
    expect(committed).toEqual(
      expect.objectContaining({
        op: "commit",
        preview_id: "preview-sessions",
        temp_ids: ["0", "1"],
        source: {
          kind: "sessions",
          project_id: "proj-1",
          session_ids: ["sess-alpha-101", "sess-beta-202"],
        },
        target: {
          new: { name: "Support Prod · sessions", kind: "conversations" },
        },
        dedupe: "source_session_id",
      }),
    );
    // The same route previewed it; the tracer routes are not used.
    expect(calls("preview").length).toBeGreaterThan(0);
    expect(
      mocks.post.mock.calls.some(([url]) => url.includes("add_to_new_dataset")),
    ).toBe(false);
    await waitFor(() =>
      expect(mocks.navigate).toHaveBeenCalledWith(
        "/dashboard/develop/ds-new-sessions?tab=data",
      ),
    );
    expect(mocks.snackbar).toHaveBeenCalledWith(
      'Created "Support Prod · sessions" with 2 rows',
      { variant: "success" },
    );
  });

  it("creates a New dataset from traces through the imports route, and renders trace IDs", async () => {
    servedImports({
      preview: {
        preview_id: "preview-traces",
        columns: [
          { name: "input", data_type: "text" },
          { name: "output", data_type: "text" },
          { name: "trace_id", data_type: "text" },
          { name: "session_id", data_type: "text" },
        ],
        items: [
          {
            temp_id: "0",
            status: "new",
            trace_id: "7e001122-3344-5566-7788-99aabbcc4006",
            cells: {
              input: "Hello",
              output: "Hi there",
              trace_id: "7e001122-3344-5566-7788-99aabbcc4006",
              session_id: null,
            },
          },
        ],
        total: 1,
        summary: { add: 1, skip_duplicates: 0, needs_review: 1, rejected: 0 },
      },
      done: {
        job_id: "job-2",
        state: "done",
        dataset_id: "ds-new-traces",
        done: 1,
        total: 1,
        error: null,
        result: {
          dataset_id: "ds-new-traces",
          dataset_name: "Trace Eval Set",
          rows_created: 1,
          added: 1,
        },
      },
    });

    openAddData({
      source: {
        kind: "traces",
        project_id: "proj-1",
        trace_ids: ["7e001122-3344-5566-7788-99aabbcc4006"],
      },
      target: { new: { name: "Trace Eval Set", kind: "rows" } },
    });

    render(<AddDataSheet />);

    const rowIds = await screen.findAllByTestId("add-data-preview-row-id");
    expect(rowIds[0]).toHaveTextContent("Trace 7e00…4006");

    const commitBtn = screen.getByTestId("add-data-commit");
    await waitFor(() => expect(commitBtn).toBeEnabled());
    fireEvent.click(commitBtn);

    await waitFor(() => expect(calls("commit")).toHaveLength(1));
    expect(calls("commit")[0][1]).toEqual(
      expect.objectContaining({
        preview_id: "preview-traces",
        temp_ids: ["0"],
        source: {
          kind: "traces",
          project_id: "proj-1",
          trace_ids: ["7e001122-3344-5566-7788-99aabbcc4006"],
        },
        target: { new: { name: "Trace Eval Set", kind: "rows" } },
        dedupe: "source_trace_id",
      }),
    );
    await waitFor(() =>
      expect(mocks.navigate).toHaveBeenCalledWith(
        "/dashboard/develop/ds-new-traces?tab=data",
      ),
    );
  });

  it("does not preview again while the new dataset is being named, and creates it under the typed name", async () => {
    servedImports({
      preview: {
        preview_id: "preview-rename",
        columns: [{ name: "input", data_type: "text" }],
        items: [
          {
            temp_id: "0",
            status: "new",
            trace_id: "7e001122-3344-5566-7788-99aabbcc4006",
            cells: { input: "Hello" },
          },
        ],
        total: 1,
        summary: { add: 1, skip_duplicates: 0, needs_review: 1, rejected: 0 },
      },
      done: {
        job_id: "job-3",
        state: "done",
        dataset_id: "ds-renamed",
        done: 1,
        total: 1,
        error: null,
        result: { dataset_id: "ds-renamed", rows_created: 1, added: 1 },
      },
    });

    openAddData({
      source: {
        kind: "traces",
        project_id: "proj-1",
        trace_ids: ["7e001122-3344-5566-7788-99aabbcc4006"],
      },
      target: { new: { name: "First name", kind: "rows" } },
    });

    render(<AddDataSheet />);

    await screen.findAllByTestId("add-data-preview-row-id");
    const previews = calls("preview").length;
    fireEvent.change(screen.getByDisplayValue("First name"), {
      target: { value: "Second name" },
    });
    const commitBtn = screen.getByTestId("add-data-commit");
    await waitFor(() => expect(commitBtn).toBeEnabled());
    // Longer than the preview debounce: a rename would have read again by now.
    await new Promise((resolve) => setTimeout(resolve, 400));
    expect(calls("preview")).toHaveLength(previews);
    fireEvent.click(commitBtn);

    await waitFor(() => expect(calls("commit")).toHaveLength(1));
    expect(calls("commit")[0][1].target).toEqual({
      new: { name: "Second name", kind: "rows" },
    });
  });

  it("offers the served windows and reads the one picked, for the count and the preview", async () => {
    servedImports({
      preview: {
        preview_id: "preview-window",
        columns: [{ name: "input", data_type: "text" }],
        items: [],
        total: 0,
        summary: { add: 0, skip_duplicates: 0, needs_review: 0, rejected: 0 },
      },
      done: {},
    });

    openAddData({
      source: { kind: "sessions", project_id: "proj-1" },
      target: { dataset_id: "ds-1" },
    });

    render(<AddDataSheet />);

    await waitFor(() => expect(calls("preview").length).toBeGreaterThan(0));
    // The default week is the route's own default: no window is sent.
    expect(calls("preview")[0][1].source).toEqual({
      kind: "sessions",
      project_id: "proj-1",
    });

    fireEvent.click(await screen.findByTestId("add-data-filter-window"));
    const menu = await screen.findByRole("menu");
    expect(within(menu).queryByText(/Custom range/)).toBeNull();
    fireEvent.click(within(menu).getByText("Last 30 days"));

    await waitFor(() =>
      expect(calls("preview").at(-1)[1].source).toEqual({
        kind: "sessions",
        project_id: "proj-1",
        window: "30d",
      }),
    );
    await waitFor(() =>
      expect(mocks.post).toHaveBeenCalledWith(
        "/tracer/dataset/preview_sources/",
        {
          project: "proj-1",
          source_kind: "sessions",
          failures_only: false,
          window: "30d",
        },
      ),
    );
  });

  it("keeps the page visible behind the sheet (transparent backdrop, like the other dataset drawers)", async () => {
    mocks.post.mockResolvedValue({ data: { result: { items: [] } } });
    openAddData({
      source: { kind: "sessions" },
      target: { dataset_id: "ds-1" },
    });

    render(<AddDataSheet />);

    const backdrop = await screen.findByTestId("add-data-sheet-backdrop");
    expect(backdrop.style.backgroundColor).toBe("transparent");
  });

  it("renders session and trace IDs on PreviewPane rows from source or cell metadata", () => {
    render(
      <PreviewPane
        items={[
          {
            temp_id: "0",
            status: "new",
            kind: "conversation",
            source: { kind: "session", session_id: "sess-preview-99" },
            cells: { input: "Hi" },
          },
          {
            temp_id: "1",
            status: "new",
            kind: "trace",
            cells: { trace_id: "tr-short-42", input: "Hello" },
          },
        ]}
        counts={{ add: 2, skip: 0, review: 0, rejected: 0 }}
        unchecked={new Set()}
        edits={{}}
        onToggle={vi.fn()}
      />,
    );

    const ids = screen.getAllByTestId("add-data-preview-row-id");
    expect(ids).toHaveLength(2);
    expect(ids[0]).toHaveTextContent("Session sess-preview-99");
    expect(ids[1]).toHaveTextContent("Trace tr-short-42");
  });
});
