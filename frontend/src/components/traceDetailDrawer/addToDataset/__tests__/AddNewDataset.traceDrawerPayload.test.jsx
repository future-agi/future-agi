import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import AddNewDataset from "../AddNewDataset";
import { LLM_TABS } from "../../../../sections/projects/LLMTracing/common";

const mockPost = vi.fn();
const mockParams = { projectId: "proj-from-route" };

vi.mock("src/utils/axios", () => ({
  default: {
    post: (...args) => mockPost(...args),
  },
  endpoints: {
    project: {
      addNewDataset: "/tracer/dataset/add_to_new_dataset/",
    },
  },
}));

vi.mock("react-router", () => ({
  useNavigate: () => vi.fn(),
  useParams: () => mockParams,
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

const theme = createTheme({
  palette: {
    green: { 500: "#22c55e" },
  },
});

function renderSubject(props = {}) {
  const qc = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <ThemeProvider theme={theme}>
        <AddNewDataset
          handleclose={vi.fn()}
          observationFields={[{ name: "input.value", type: "text" }]}
          {...props}
        />
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

describe("AddNewDataset trace drawer payload", () => {
  beforeEach(() => {
    mockPost.mockReset();
    mockPost.mockResolvedValue({
      data: { result: { dataset_id: "ds-1", status: "completed" } },
    });
  });

  it("sends span_ids from selectedNode even when currentTab is TRACE and falls back to projectId param", async () => {
    const { getByPlaceholderText, getByRole } = renderSubject({
      selectedNode: "span-123",
      currentTab: LLM_TABS.TRACE,
      selectedTraces: [],
    });

    fireEvent.change(getByPlaceholderText("Enter new dataset name"), {
      target: { value: "Drawer Dataset" },
    });
    fireEvent.click(getByRole("button", { name: /create|add|submit/i }));

    await waitFor(() => expect(mockPost).toHaveBeenCalledTimes(1));
    const [, payload] = mockPost.mock.calls[0];
    expect(payload.project).toBe("proj-from-route");
    expect(payload.span_ids).toEqual(["span-123"]);
    expect(payload.trace_ids).toBeUndefined();
  });
});
