import React from "react";
import PropTypes from "prop-types";
import { render, screen } from "@testing-library/react";
import { useForm } from "react-hook-form";
import { describe, expect, it, vi } from "vitest";
import TaskLivePreview, { previewValueText } from "../TaskLivePreview";

const PROJECT = "9b2f0c1e-8d7a-4c3b-9e6f-1a2b3c4d5e6f";
const STARTED = "2026-11-24T09:15:00Z";

const mocks = vi.hoisted(() => {
  const rows = [
    {
      trace_id: "trace-a",
      input: "What is the refund window?",
      project_id: "9b2f0c1e-8d7a-4c3b-9e6f-1a2b3c4d5e6f",
      start_time: "2026-11-24T09:15:00Z",
    },
    { trace_id: "trace-b", input: "second question" },
  ];
  return {
    rows,
    // Two rows loaded so far; at least five match the filters.
    list: { rows, total: 5, totalIsLowerBound: true, columns: [] },
    queryClient: { removeQueries: vi.fn() },
  };
});

vi.mock("@tanstack/react-query", () => ({
  useQueryClient: () => mocks.queryClient,
  useQuery: ({ queryKey }) => ({
    data:
      queryKey[0] === "task-preview-list"
        ? mocks.list
        : mocks.rows.find((row) => row.trace_id === queryKey[3]),
    isLoading: false,
    isFetching: false,
    isError: false,
  }),
}));
vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({
    isSuccess: true,
    data: { name: "Support bot" },
  }),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  readQuery: vi.fn(),
  endpoints: {},
}));
vi.mock("src/sections/evals/utils/evalExecution", () => ({
  executeEvalForRow: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/evals/components/DatasetTestMode", () => ({
  JsonValueTree: () => null,
}));
vi.mock("src/sections/evals/components/SpanRowList", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/EvalResultDisplay", () => {
  function Result({ result }) {
    return <pre data-testid="eval-result">{JSON.stringify(result)}</pre>;
  }
  Result.propTypes = { result: PropTypes.object.isRequired };
  return { default: Result };
});

function Harness({ projectId }) {
  const form = useForm({
    defaultValues: {
      filters: [],
      startDate: null,
      endDate: null,
      rowType: "traces",
      evalsDetails: [],
    },
  });
  return (
    <TaskLivePreview
      control={form.control}
      projectId={projectId}
      onTestStateChange={vi.fn()}
    />
  );
}
Harness.propTypes = { projectId: PropTypes.string.isRequired };

const ISO = /\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/;
const UUID = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i;

describe("Create task live preview shows plain values", () => {
  it("shows text without JSON quotes and timestamps as dates", () => {
    expect(previewValueText("hello")).toBe("hello");
    expect(previewValueText(STARTED)).not.toMatch(ISO);
    expect(previewValueText(STARTED)).toMatch(/Nov 2026/);
    expect(previewValueText(0.8)).toBe("0.8");
    expect(previewValueText(false)).toBe("false");
  });

  it("names the project instead of its ID and drops quotes and ISO text from the row", () => {
    const { container } = render(<Harness projectId={PROJECT} />);
    expect(screen.getByText("What is the refund window?")).toBeInTheDocument();
    expect(
      screen.queryByText('"What is the refund window?"'),
    ).not.toBeInTheDocument();
    expect(screen.getByText("Support bot")).toBeInTheDocument();
    expect(screen.getByText(/Nov 2026/)).toBeInTheDocument();
    expect(container.textContent).not.toContain(PROJECT);
    expect(container.textContent).not.toMatch(UUID);
    expect(container.textContent).not.toMatch(ISO);
  });

  it("says the row count is what has loaded, next to the total that matches", () => {
    render(<Harness projectId={PROJECT} />);
    expect(screen.getByText("Row 1 of 2")).toBeInTheDocument();
    const total = screen.getByText(/at least 5 rows match/);
    expect(total.textContent).toMatch(/^loaded · at least 5 rows match$/);
    expect(total.textContent).not.toMatch(/[()]/);
  });
});
