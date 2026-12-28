import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import FilterPanel from "../FilterPanel";
import EvalFilterPanel from "src/sections/evals/components/EvalFilterPanel";

vi.mock("src/hooks/use-ai-filter", () => ({
  useAIFilter: () => ({ parseQuery: vi.fn(), loading: false, error: null }),
}));

const fields = [
  {
    id: "eval_type",
    label: "Eval Type",
    type: "enum",
    options: [
      { value: "llm", label: "LLM" },
      { value: "code", label: "Code" },
    ],
    operators: ["in"],
  },
  {
    id: "output_type",
    label: "Output Type",
    type: "enum",
    options: [
      { value: "pass_fail", label: "Pass/fail" },
      { value: "percentage", label: "Percentage" },
    ],
    operators: ["in"],
  },
  {
    id: "owner",
    label: "Owner",
    type: "enum",
    options: [
      { value: "user", label: "User" },
      { value: "system", label: "System" },
    ],
    operators: ["equals"],
  },
];

const wrap = (node) => (
  <QueryClientProvider
    client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
  >
    {node}
  </QueryClientProvider>
);

const anchor = () => document.createElement("button");

describe("FilterPanel AND/OR combinator toggle", () => {
  it("stays hidden when fewer than two filters exist", () => {
    render(
      wrap(
        <FilterPanel
          anchorEl={anchor()}
          open
          onClose={vi.fn()}
          fields={fields}
          value={[
            { field: "eval_type", fieldType: "string", operator: "in", value: ["llm"] },
          ]}
          onChange={vi.fn()}
          supportsOrCombinator
        />,
      ),
    );

    expect(screen.queryByTestId("filter-combinator-bar")).not.toBeInTheDocument();
  });

  it("renders disabled on AND with a short reason when OR is not supported", () => {
    const onCombinatorChange = vi.fn();
    render(
      wrap(
        <FilterPanel
          anchorEl={anchor()}
          open
          onClose={vi.fn()}
          fields={fields}
          value={[
            { field: "eval_type", fieldType: "string", operator: "in", value: ["llm"] },
            { field: "output_type", fieldType: "string", operator: "in", value: ["pass_fail"] },
          ]}
          onChange={vi.fn()}
          filterCombinator="or"
          onFilterCombinatorChange={onCombinatorChange}
        />,
      ),
    );

    expect(screen.getByTestId("filter-combinator-bar")).toBeInTheDocument();
    const andBtn = screen.getByRole("button", { name: /match all filters/i });
    const orBtn = screen.getByRole("button", { name: /match any filter/i });
    expect(andBtn).toBeDisabled();
    expect(orBtn).toBeDisabled();
    expect(andBtn).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByTestId("filter-combinator-reason")).toHaveTextContent(
      /not supported/i,
    );
    fireEvent.click(orBtn);
    expect(onCombinatorChange).not.toHaveBeenCalled();
  });

  it("enables switching between AND and OR when supported", () => {
    const onCombinatorChange = vi.fn();
    render(
      wrap(
        <FilterPanel
          anchorEl={anchor()}
          open
          onClose={vi.fn()}
          fields={fields}
          value={[
            { field: "eval_type", fieldType: "string", operator: "in", value: ["llm"] },
            { field: "output_type", fieldType: "string", operator: "in", value: ["pass_fail"] },
          ]}
          onChange={vi.fn()}
          supportsOrCombinator
          filterCombinator="and"
          onFilterCombinatorChange={onCombinatorChange}
        />,
      ),
    );

    const orBtn = screen.getByRole("button", { name: /match any filter/i });
    expect(orBtn).not.toBeDisabled();
    fireEvent.click(orBtn);
    expect(onCombinatorChange).toHaveBeenCalledWith("or");
  });

  it("locks EvalFilterPanel combinator to AND when owner or name filter is active", () => {
    const onCombinatorChange = vi.fn();
    render(
      wrap(
        <EvalFilterPanel
          anchorEl={anchor()}
          open
          onClose={vi.fn()}
          onApply={vi.fn()}
          currentFilters={{ eval_type: ["llm"], owner: "user" }}
          supportsOrCombinator
          filterCombinator="or"
          onFilterCombinatorChange={onCombinatorChange}
        />,
      ),
    );

    const andBtn = screen.getByRole("button", { name: /match all filters/i });
    const orBtn = screen.getByRole("button", { name: /match any filter/i });
    expect(andBtn).toBeDisabled();
    expect(orBtn).toBeDisabled();
    expect(andBtn).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByTestId("filter-combinator-reason")).toHaveTextContent(
      /owner and name filters always apply with and/i,
    );
  });
});
