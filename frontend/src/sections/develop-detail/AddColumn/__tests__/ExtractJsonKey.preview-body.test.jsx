import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import axios from "src/utils/axios";

// The Test call (POST .../preview/extract_json/) answers 400 to any field
// its request contract does not declare. Those are the only ones it takes.
const PREVIEW_FIELDS = [
  "column_id",
  "json_key",
  "labels",
  "instruction",
  "language_model_id",
  "config",
  "code",
];

const COLUMN_ID = "6f1c2a7e-3b4d-4e5f-8a9b-0c1d2e3f4a5b";
const SAVED_CONFIG = {
  column_id: COLUMN_ID,
  json_key: "answer",
  new_column_name: "Answer",
  concurrency: 5,
};

// `open` is the store value: true for a new column, { editId } to edit one.
const store = vi.hoisted(() => ({ open: true }));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    develop: {
      addColumns: {
        getColumnConfig: (id) => `/config/${id}`,
        preview: (dataset, type) => `/preview/${dataset}/${type}/`,
        extractJsonKey: (dataset) => `/extract/${dataset}/`,
        updateDynamicColumn: (id) => `/update/${id}/`,
      },
    },
  },
}));
vi.mock("../../states", () => ({
  useExtractJsonKeyStore: () => ({
    openExtractJsonKey: store.open,
    setOpenExtractJsonKey: () => {},
  }),
  // The drawer offers to rerun dependent columns after an edit (#10628).
  useRerunDependentColumnsStore: (selector) =>
    selector({ setRerunDependentColumns: () => {} }),
}));
vi.mock("../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: () => {} }),
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDatasetColumnConfig: () => [],
  useGetJsonColumnSchema: () => ({ data: {} }),
}));
vi.mock("../PreviewAddColumn", () => ({
  default: ({ open }) =>
    open ? <div data-testid="test-output-pane">Test output</div> : null,
}));
vi.mock("../RerunScopeField", () => ({ default: () => null }));
vi.mock("../DynamicColumnSkeleton", () => ({
  default: () => <div data-testid="column-skeleton" />,
}));
vi.mock("src/components/FormTextField/FormTextFieldV2", () => ({
  default: () => null,
}));
vi.mock("src/components/FromSearchSelectField", () => ({
  FormSearchSelectFieldControl: () => null,
}));

const { default: ExtractJsonKey } = await import(
  "../ExtractJsonKey/ExtractJsonKey"
);

const previewCalls = () =>
  axios.post.mock.calls.filter(([url]) => url.startsWith("/preview/"));

function renderDrawer(props = {}) {
  render(
    <QueryClientProvider
      client={
        new QueryClient({
          defaultOptions: { queries: { retry: false } },
        })
      }
    >
      <ExtractJsonKey {...props} />
    </QueryClientProvider>,
  );
}

function expectPreviewBody(body) {
  expect(body).not.toHaveProperty("concurrency");
  expect(body).not.toHaveProperty("new_column_name");
  Object.keys(body).forEach((key) => expect(PREVIEW_FIELDS).toContain(key));
  expect(body).toEqual({ column_id: COLUMN_ID, json_key: "answer" });
}

beforeEach(() => {
  axios.get.mockResolvedValue({
    data: { result: { metadata: SAVED_CONFIG } },
  });
  axios.post.mockResolvedValue({
    data: { result: { preview_results: [], sample_size: 0 } },
  });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  store.open = true;
});

describe("extract JSON key Test sends only the fields the preview takes", () => {
  it("edit drawer: Test posts column and key, not the saved concurrency, and shows the Test output", async () => {
    store.open = { editId: "col-1" };
    renderDrawer();

    const test = await screen.findByRole("button", { name: "Test" });
    await screen.findByText("Edit Extract JSON Key");
    fireEvent.click(test);

    await waitFor(() => expect(previewCalls()).toHaveLength(1));
    const [url, body] = previewCalls()[0];
    expect(url).toMatch(/\/extract_json\/$/);
    expectPreviewBody(body);
    expect(await screen.findByTestId("test-output-pane")).toBeInTheDocument();
  });

  it("new column drawer: Test leaves out the name and concurrency", async () => {
    renderDrawer({ initialData: SAVED_CONFIG });

    fireEvent.click(await screen.findByRole("button", { name: "Test" }));

    await waitFor(() => expect(previewCalls()).toHaveLength(1));
    expectPreviewBody(previewCalls()[0][1]);
  });
});
