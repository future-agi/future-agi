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

vi.mock("src/sections/develop-detail/Common/FieldSelection", () => ({
  default: ({ field, allColumns, control, handleCreateLabel }) => {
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
  },
}));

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
});
