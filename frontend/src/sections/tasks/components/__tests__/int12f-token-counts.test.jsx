import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import { useForm } from "react-hook-form";
import { expect, it, vi } from "vitest";
import TaskLivePreview from "../TaskLivePreview";

const read = vi.hoisted(() => vi.fn());
vi.mock("src/utils/axios", () => ({
  readQuery: read,
  default: { get: read },
  endpoints: {
    project: {
      getSpansForObserveProject: () => "/spans/",
      getObservationSpan: (id) => `/spans/${id}/`,
    },
  },
}));
vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({ data: { name: "Test project" } }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/evals/components/DatasetTestMode", () => ({
  JsonValueTree: () => null,
}));
vi.mock("src/sections/evals/components/EvalResultDisplay", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/SpanRowList", () => ({
  default: () => null,
}));

function Harness() {
  const { control } = useForm({
    defaultValues: { rowType: "spans", filters: [], evalsDetails: [] },
  });
  return <TaskLivePreview control={control} projectId="project-1" />;
}

it("groups standalone prompt and completion tokens and their attribute aliases", async () => {
  const row = {
    span_id: "span-1",
    trace_id: "trace-1",
    project_id: "project-1",
    start_time: "2026-01-01T12:00:00Z",
    observation_type: "LLM",
    service_name: "test-service",
    _version: "1",
  };
  read.mockImplementation(async (url) => {
    const result =
      url === "/spans/"
        ? {
            table: [row],
            config: [],
            metadata: { total_rows: 1, has_more: false, next_cursor: null },
          }
        : {
            observation_span: {
              ...row,
              id: row.span_id,
              prompt_tokens: 2345,
              completion_tokens: 10000,
              span_attributes: {
                "llm.token_count.prompt": "3456",
                "llm.token_count.completion": 22222,
                "gen_ai.usage.input_tokens": 4567,
                "gen_ai.usage.output_tokens": "33333",
              },
            },
          };
    return { data: { status: true, result } };
  });
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <Harness />
    </QueryClientProvider>,
  );
  await screen.findByText("Prompt tokens");
  const fields = [
    ["Prompt tokens", "2,345", "2345"],
    ["Completion tokens", "10,000", "10000"],
    ["llm.token_count.prompt", "3,456", "3456"],
    ["llm.token_count.completion", "22,222", "22222"],
    ["gen_ai.usage.input_tokens", "4,567", "4567"],
    ["gen_ai.usage.output_tokens", "33,333", "33333"],
  ];
  for (const [label, grouped, raw] of fields) {
    let field = screen.getByText(label);
    while (field && !field.querySelector('[data-testid="row-plain-value"]')) {
      field = field.parentElement;
    }
    const value = within(field).getByTestId("row-plain-value");
    expect(value).toHaveTextContent(grouped);
    expect(value).toHaveAttribute("title", raw);
  }
});
