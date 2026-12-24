/* eslint-disable react/prop-types */
import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useController, useWatch } from "react-hook-form";
import ExistingDatasetModal from "../ExistingDatasetModal";

const h = vi.hoisted(() => ({
  datasets: [
    { datasetId: "target-ds", name: "Target dataset" },
    { datasetId: "source-ds", name: "Source dataset" },
    { datasetId: "source-ds-b", name: "Source dataset B" },
  ],
  columns: {
    "target-ds": [
      { id: "t-1", name: "Prompt" },
      { id: "t-2", name: "Custom Target" },
    ],
    "source-ds": [
      { id: "s-1", name: "Prompt" },
      { id: "s-2", name: "Notes" },
    ],
  },
  refetchTarget: vi.fn(),
  refetchSource: vi.fn(),
  postMock: vi.fn(),
}));

vi.mock("react-router", () => ({
  useNavigate: () => vi.fn(),
  useParams: () => ({}),
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));

vi.mock("src/launch/launchSwitch", () => ({
  isSurfaceShown: () => false,
}));

vi.mock("src/sections/common/Collab/routeOffer", () => ({
  prototypeImportOperationOffered: () => false,
}));

vi.mock("src/utils/axios", () => ({
  default: { post: (...args) => h.postMock(...args) },
  endpoints: {
    develop: {
      addDatasetColumn: (id) => `/add-col/${id}`,
      addRowFromExistingDataset: (id) => `/add-rows/${id}`,
      createFromExistingDataset: "/create-from-existing",
    },
  },
}));

vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({ data: h.datasets }),
  useGetDatasetColumns: (dataset, options) => ({
    data: options?.enabled ? h.columns[dataset] : undefined,
    isLoading: false,
    refetch: dataset === "target-ds" ? h.refetchTarget : h.refetchSource,
  }),
}));

vi.mock("src/components/FromSearchSelectField", () => ({
  FormSearchSelectFieldControl: ({ fieldName, name, options = [], control }) => {
    const resolvedName = fieldName || name;
    const { field } = useController({ name: resolvedName, control });
    return (
      <select
        data-testid={`select-${resolvedName}`}
        value={field.value || ""}
        onChange={(e) => field.onChange(e.target.value)}
      >
        <option value="">Select</option>
        {options.map((opt) => (
          <option key={opt.value} value={opt.value}>
            {opt.label}
          </option>
        ))}
      </select>
    );
  },
}));

vi.mock("src/sections/develop-detail/Common/FieldSelection", () => {
  function MockFieldSelection({
    field,
    allColumns,
    control,
    handleCreateLabel,
  }) {
    const { field: ctrl } = useController({
      name: `config.mapping.${field}`,
      control,
    });
    const val = useWatch({ name: `config.mapping.${field}`, control });
    return (
      <div data-testid={`field-${field}`}>
        <span data-testid={`value-${field}`}>{val || ""}</span>
        <span data-testid={`options-${field}`}>
          {allColumns.map((c) => c.headerName).join("|")}
        </span>
        <button
          type="button"
          data-testid={`map-${field}-to-t2`}
          onClick={() => ctrl.onChange("t-2")}
        >
          Map
        </button>
        {handleCreateLabel && (
          <button
            type="button"
            data-testid={`create-for-${field}`}
            onClick={handleCreateLabel}
          >
            Create
          </button>
        )}
      </div>
    );
  }
  return { default: MockFieldSelection };
});

function renderModal(props = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ExistingDatasetModal
        open={true}
        onClose={vi.fn()}
        refreshGrid={vi.fn()}
        datasetId="target-ds"
        {...props}
      />
    </QueryClientProvider>,
  );
}

describe("ExistingDatasetModal fresh columns and preserved mappings", () => {
  beforeEach(() => {
    h.refetchTarget.mockReset();
    h.refetchSource.mockReset();
    h.postMock.mockReset();
    h.columns["target-ds"] = [
      { id: "t-1", name: "Prompt" },
      { id: "t-2", name: "Custom Target" },
    ];
    h.columns["source-ds"] = [
      { id: "s-1", name: "Prompt" },
      { id: "s-2", name: "Notes" },
    ];
    delete h.columns["source-ds-b"];
  });

  it("refetches target columns on reopen and displays renamed column headerName", async () => {
    const { rerender, getByTestId } = renderModal({ open: false });
    expect(h.refetchTarget).not.toHaveBeenCalled();

    h.columns["target-ds"] = [
      { id: "t-1", name: "Renamed Prompt" },
      { id: "t-2", name: "Custom Target" },
    ];

    const client = new QueryClient();
    rerender(
      <QueryClientProvider client={client}>
        <ExistingDatasetModal
          open={true}
          onClose={vi.fn()}
          refreshGrid={vi.fn()}
          datasetId="target-ds"
        />
      </QueryClientProvider>,
    );

    await waitFor(() => {
      expect(h.refetchTarget).toHaveBeenCalled();
    });

    fireEvent.change(getByTestId("select-value"), {
      target: { value: "source-ds" },
    });

    await waitFor(() => {
      expect(getByTestId("options-Prompt").textContent).toContain(
        "Renamed Prompt",
      );
      expect(getByTestId("options-Prompt").textContent).not.toContain(
        "|Prompt|",
      );
    });
  });

  it("preserves manual mappings when target columns refresh after creating a column", async () => {
    const { getByTestId, rerender } = renderModal({ open: true });

    fireEvent.change(getByTestId("select-value"), {
      target: { value: "source-ds" },
    });

    await waitFor(() => {
      expect(getByTestId("value-Prompt").textContent).toBe("t-1");
    });

    // User manually remaps "Prompt" -> "t-2"
    fireEvent.click(getByTestId("map-Prompt-to-t2"));
    await waitFor(() => {
      expect(getByTestId("value-Prompt").textContent).toBe("t-2");
    });

    // Target columns array updates (simulating refetch after creating a column)
    h.columns["target-ds"] = [
      { id: "t-1", name: "Prompt" },
      { id: "t-2", name: "Custom Target" },
      { id: "t-3", name: "Brand New" },
    ];
    const client = new QueryClient();
    rerender(
      <QueryClientProvider client={client}>
        <ExistingDatasetModal
          open={true}
          onClose={vi.fn()}
          refreshGrid={vi.fn()}
          datasetId="target-ds"
        />
      </QueryClientProvider>,
    );

    await waitFor(() => {
      expect(getByTestId("options-Prompt").textContent).toContain("Brand New");
      expect(getByTestId("value-Prompt").textContent).toBe("t-2");
    });
  });

  it("resets to name-match defaults when switching to an uncached source dataset whose columns arrive later", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const { getByTestId, rerender } = render(
      <QueryClientProvider client={client}>
        <ExistingDatasetModal
          open={true}
          onClose={vi.fn()}
          refreshGrid={vi.fn()}
          datasetId="target-ds"
        />
      </QueryClientProvider>,
    );

    fireEvent.change(getByTestId("select-value"), {
      target: { value: "source-ds" },
    });
    await waitFor(() => {
      expect(getByTestId("value-Prompt").textContent).toBe("t-1");
    });

    // Manually remap Prompt -> t-2 on source-ds.
    fireEvent.click(getByTestId("map-Prompt-to-t2"));
    await waitFor(() => {
      expect(getByTestId("value-Prompt").textContent).toBe("t-2");
    });

    // Switch to uncached source-ds-b (data is undefined on render 1).
    h.columns["source-ds-b"] = undefined;
    fireEvent.change(getByTestId("select-value"), {
      target: { value: "source-ds-b" },
    });

    // Deliver source-ds-b columns on a subsequent render.
    h.columns["source-ds-b"] = [{ id: "sb-1", name: "Prompt" }];
    rerender(
      <QueryClientProvider client={client}>
        <ExistingDatasetModal
          open={true}
          onClose={vi.fn()}
          refreshGrid={vi.fn()}
          datasetId="target-ds"
        />
      </QueryClientProvider>,
    );

    await waitFor(() => {
      expect(getByTestId("value-Prompt").textContent).toBe("t-1");
    });
  });

  it("creates a target column, refetches target columns, prefers the server name, and clears newColumnData on close", async () => {
    const onClose = vi.fn();
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const {
      getByTestId,
      getByPlaceholderText,
      queryByPlaceholderText,
      getByRole,
      findByRole,
      rerender,
    } = render(
      <QueryClientProvider client={client}>
        <ExistingDatasetModal
          open={true}
          onClose={onClose}
          refreshGrid={vi.fn()}
          datasetId="target-ds"
        />
      </QueryClientProvider>,
    );

    fireEvent.change(getByTestId("select-value"), {
      target: { value: "source-ds" },
    });
    await waitFor(() => {
      expect(getByTestId("create-for-Notes")).toBeInTheDocument();
    });

    h.refetchTarget.mockClear();
    h.postMock.mockResolvedValueOnce({
      data: {
        result: {
          data: [{ id: "t-created", name: "Created Notes" }],
        },
      },
    });

    fireEvent.click(getByTestId("create-for-Notes"));
    fireEvent.change(getByPlaceholderText("Enter column name"), {
      target: { value: "Created Notes" },
    });
    fireEvent.click(getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(h.refetchTarget).toHaveBeenCalled();
      expect(getByTestId("value-Notes").textContent).toBe("t-created");
      expect(getByTestId("options-Notes").textContent).toContain("Created Notes");
      expect(queryByPlaceholderText("Enter column name")).not.toBeInTheDocument();
    });

    // Server returns the created column id under a renamed name; server name wins.
    h.columns["target-ds"] = [
      { id: "t-1", name: "Prompt" },
      { id: "t-2", name: "Custom Target" },
      { id: "t-created", name: "Server Renamed Notes" },
    ];
    rerender(
      <QueryClientProvider client={client}>
        <ExistingDatasetModal
          open={true}
          onClose={onClose}
          refreshGrid={vi.fn()}
          datasetId="target-ds"
        />
      </QueryClientProvider>,
    );

    await waitFor(() => {
      expect(getByTestId("options-Notes").textContent).toContain(
        "Server Renamed Notes",
      );
      expect(getByTestId("options-Notes").textContent).not.toContain(
        "Created Notes",
      );
    });

    // Close modal (confirming dirty close) and reopen without t-created on server:
    // newColumnData must have been cleared on close.
    h.columns["target-ds"] = [
      { id: "t-1", name: "Prompt" },
      { id: "t-2", name: "Custom Target" },
    ];
    fireEvent.click(getByRole("button", { name: "Cancel" }));
    fireEvent.click(await findByRole("button", { name: "Confirm" }));
    expect(onClose).toHaveBeenCalled();

    rerender(
      <QueryClientProvider client={client}>
        <ExistingDatasetModal
          open={false}
          onClose={onClose}
          refreshGrid={vi.fn()}
          datasetId="target-ds"
        />
      </QueryClientProvider>,
    );
    rerender(
      <QueryClientProvider client={client}>
        <ExistingDatasetModal
          open={true}
          onClose={onClose}
          refreshGrid={vi.fn()}
          datasetId="target-ds"
        />
      </QueryClientProvider>,
    );

    fireEvent.change(getByTestId("select-value"), {
      target: { value: "source-ds" },
    });
    await waitFor(() => {
      expect(getByTestId("options-Notes").textContent).not.toContain(
        "Created Notes",
      );
      expect(getByTestId("options-Notes").textContent).not.toContain(
        "Server Renamed Notes",
      );
    });
  });
});
