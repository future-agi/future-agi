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

  it("enables New dataset for sessions in mounted SheetBody, renders session IDs, and submits bulk_sync with session_ids", async () => {
    mocks.post.mockImplementation((url) => {
      if (url === "/tracer/dataset/preview_sources/") {
        return Promise.resolve({
          data: {
            result: {
              items: [
                {
                  span_id: "span-s1-a",
                  trace_id: "trace-s1-a",
                  session_id: "sess-alpha-101",
                  name: "support-agent",
                },
                {
                  span_id: "span-s2-a",
                  trace_id: "trace-s2-a",
                  session_id: "sess-beta-202",
                  name: "billing-agent",
                },
              ],
              limited: false,
            },
          },
        });
      }
      if (url === "/tracer/dataset/add_to_new_dataset/") {
        return Promise.resolve({
          data: {
            result: {
              dataset_id: "ds-new-sessions",
              dataset_name: "Support Prod · sessions",
              status: "completed",
              added: 2,
              skipped: 0,
              rows_created: 2,
            },
          },
        });
      }
      return Promise.resolve({ data: { result: {} } });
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

    // Wait for preview rows and confirm session IDs render on each row.
    const rowIds = await screen.findAllByTestId("add-data-preview-row-id");
    expect(rowIds.map((el) => el.textContent)).toEqual(
      expect.arrayContaining([
        expect.stringContaining("sess-alpha-101"),
        expect.stringContaining("sess-beta-202"),
      ]),
    );

    const commitBtn = screen.getByTestId("add-data-commit");
    await waitFor(() => expect(commitBtn).toBeEnabled());
    fireEvent.click(commitBtn);

    await waitFor(() => {
      expect(mocks.post).toHaveBeenCalledWith(
        "/tracer/dataset/add_to_new_dataset/",
        expect.objectContaining({
          project: "proj-1",
          new_dataset_name: "Support Prod · sessions",
          bulk_sync: true,
          source_kind: "session",
          session_ids: ["sess-alpha-101", "sess-beta-202"],
        }),
      );
    });
    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/develop/ds-new-sessions?tab=data",
    );
  });

  it("enables New dataset for traces in mounted SheetBody, renders trace IDs, and submits bulk_sync with span_ids", async () => {
    mocks.post.mockImplementation((url) => {
      if (url === "/tracer/dataset/preview_sources/") {
        return Promise.resolve({
          data: {
            result: {
              items: [
                {
                  span_id: "span-t1",
                  trace_id: "7e001122-3344-5566-7788-99aabbcc4006",
                  session_id: null,
                  name: "qa-root",
                },
              ],
              limited: false,
            },
          },
        });
      }
      if (url === "/tracer/dataset/add_to_new_dataset/") {
        return Promise.resolve({
          data: {
            result: {
              dataset_id: "ds-new-traces",
              dataset_name: "Trace Eval Set",
              status: "completed",
              added: 1,
              skipped: 0,
              rows_created: 1,
            },
          },
        });
      }
      return Promise.resolve({ data: { result: {} } });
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

    await waitFor(() => {
      expect(mocks.post).toHaveBeenCalledWith(
        "/tracer/dataset/add_to_new_dataset/",
        expect.objectContaining({
          project: "proj-1",
          new_dataset_name: "Trace Eval Set",
          bulk_sync: true,
          source_kind: "trace",
          span_ids: ["span-t1"],
        }),
      );
    });
    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/develop/ds-new-traces?tab=data",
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
