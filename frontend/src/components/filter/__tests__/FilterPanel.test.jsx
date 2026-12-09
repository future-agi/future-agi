import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import FilterButton from "../FilterButton";
import FilterPanel from "../FilterPanel";
import { fieldsToCategories, fieldsToProperties } from "../fieldSchema";

vi.mock("src/hooks/use-ai-filter", () => ({
  useAIFilter: () => ({ parseQuery: vi.fn(), loading: false, error: null }),
}));

const filterValuesSpy = vi.hoisted(() => vi.fn());

vi.mock("src/hooks/useDashboards", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useDashboardFilterValues: (args) => {
      filterValuesSpy(args);
      return actual.useDashboardFilterValues(args);
    },
  };
});

const fields = [
  {
    id: "status",
    label: "Status",
    type: "enum",
    options: [
      { value: "running", label: "Running" },
      { value: "failed", label: "Failed" },
    ],
    operators: ["equals"],
  },
  { id: "name", label: "Name", type: "text", operators: ["contains"] },
  { id: "rate", label: "Rate", type: "number" },
];

const wrap = (node) => (
  <QueryClientProvider
    client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
  >
    {node}
  </QueryClientProvider>
);

describe("fieldSchema", () => {
  it("turns the schema into panel properties", () => {
    const properties = fieldsToProperties(fields);
    expect(properties[0]).toMatchObject({
      id: "status",
      name: "Status",
      type: "categorical",
      operators: ["equals"],
    });
    expect(properties[0].choices).toHaveLength(2);
    expect(properties[1]).toMatchObject({ type: "string" });
    expect(properties[2]).toMatchObject({ type: "number" });
    expect(properties[2].operators).toBeUndefined();
  });

  it("lists several choices as a pick-many string field", () => {
    const [property] = fieldsToProperties([
      {
        id: "t",
        label: "T",
        type: "enum",
        multiple: true,
        options: ["a", "b"],
      },
    ]);
    expect(property.type).toBe("string");
  });

  it("keeps fixed choices to their own options unless the field opts in", () => {
    const [single, several, suggested, empty, text] = fieldsToProperties([
      { id: "a", label: "A", type: "enum", options: ["x", "y"] },
      {
        id: "b",
        label: "B",
        type: "enum",
        multiple: true,
        options: [{ value: "x", label: "X" }],
      },
      {
        id: "c",
        label: "C",
        type: "enum",
        multiple: true,
        options: ["x"],
        allowCustomValue: true,
      },
      { id: "d", label: "D", type: "enum", options: [] },
      { id: "e", label: "E", type: "text" },
    ]);
    expect(single.allowCustomValue).toBe(false);
    expect(several.allowCustomValue).toBe(false);
    expect(suggested.allowCustomValue).toBe(true);
    expect(empty.allowCustomValue).toBeUndefined();
    expect(text.allowCustomValue).toBeUndefined();
  });

  it("adds a category sidebar only when fields come from several groups", () => {
    expect(fieldsToCategories(fields)).toEqual([]);
    const grouped = fieldsToCategories(
      [
        { id: "a", label: "A", category: "one" },
        { id: "b", label: "B", category: "two" },
      ],
      { one: "First" },
    );
    expect(grouped.map((c) => c.label)).toEqual(["All", "First", "two"]);
  });
});

describe("FilterPanel", () => {
  it("hides Ask AI unless the screen asks for it", () => {
    const anchorEl = document.createElement("button");
    document.body.appendChild(anchorEl);
    const { rerender } = render(
      wrap(
        <FilterPanel
          anchorEl={anchorEl}
          open
          onClose={vi.fn()}
          fields={fields}
          value={[]}
          onChange={vi.fn()}
        />,
      ),
    );
    expect(screen.queryByPlaceholderText(/Ask AI/i)).not.toBeInTheDocument();

    rerender(
      wrap(
        <FilterPanel
          anchorEl={anchorEl}
          open
          onClose={vi.fn()}
          fields={fields}
          value={[]}
          onChange={vi.fn()}
          showAi
        />,
      ),
    );
    expect(screen.getByPlaceholderText(/Ask AI/i)).toBeInTheDocument();
    document.body.removeChild(anchorEl);
  });

  it("hydrates rows from the value and clears with null", async () => {
    const anchorEl = document.createElement("button");
    document.body.appendChild(anchorEl);
    const onChange = vi.fn();
    render(
      wrap(
        <FilterPanel
          anchorEl={anchorEl}
          open
          onClose={vi.fn()}
          fields={fields}
          value={[
            {
              field: "status",
              fieldType: "categorical",
              operator: "equals",
              value: ["failed"],
            },
          ]}
          onChange={onChange}
        />,
      ),
    );
    expect(await screen.findByText("Status")).toBeInTheDocument();
    expect(screen.getByText("Failed")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /clear all/i }));
    await waitFor(() => expect(onChange).toHaveBeenCalledWith(null));
    document.body.removeChild(anchorEl);
  });

  it("starts a picked field on its first operator when it has no equals", async () => {
    const anchorEl = document.createElement("button");
    document.body.appendChild(anchorEl);
    const onChange = vi.fn();
    render(
      wrap(
        <FilterPanel
          anchorEl={anchorEl}
          open
          onClose={vi.fn()}
          fields={[
            {
              id: "latency",
              label: "Latency (ms)",
              type: "number",
              operators: [
                "between",
                "greater_than_or_equal",
                "less_than_or_equal",
              ],
            },
          ]}
          value={[]}
          onChange={onChange}
        />,
      ),
    );

    fireEvent.click(screen.getByRole("button", { name: "Property" }));
    fireEvent.click(
      document.querySelector('[data-filter-property-option="latency"]'),
    );

    expect(screen.getByRole("combobox")).toHaveTextContent("between");
    expect(onChange).not.toHaveBeenCalled();
    fireEvent.change(screen.getByPlaceholderText("Min"), {
      target: { value: "100" },
    });
    fireEvent.change(screen.getByPlaceholderText("Max"), {
      target: { value: "500" },
    });
    await waitFor(() =>
      expect(onChange).toHaveBeenLastCalledWith([
        expect.objectContaining({
          field: "latency",
          operator: "between",
          value: ["100", "500"],
        }),
      ]),
    );
    document.body.removeChild(anchorEl);
  });
});

describe("FilterPanel values for schema fields", () => {
  const errorFeedFields = [
    { id: "project", label: "Project", type: "enum", options: [] },
    {
      id: "severity",
      label: "Severity",
      type: "enum",
      options: ["critical", "high"],
    },
  ];

  const renderErrorFeedPanel = () => {
    const anchorEl = document.createElement("button");
    document.body.appendChild(anchorEl);
    const utils = render(
      wrap(
        <FilterPanel
          anchorEl={anchorEl}
          open
          onClose={vi.fn()}
          fields={errorFeedFields}
          value={[]}
          onChange={vi.fn()}
        />,
      ),
    );
    return { anchorEl, ...utils };
  };

  const pickQueryOption = async (typed, nextPlaceholder) => {
    const input = screen.getByRole("combobox");
    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: typed } });
    fireEvent.keyDown(input, { key: "ArrowDown" });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() =>
      expect(input).toHaveAttribute("placeholder", nextPlaceholder),
    );
    return input;
  };

  it("never asks filter_values for source 'filter' and keeps static choices", async () => {
    filterValuesSpy.mockClear();
    const first = renderErrorFeedPanel();

    fireEvent.click(screen.getByRole("tab", { name: "Query" }));
    await pickQueryOption("Project", "pick operator...");

    const projectCalls = filterValuesSpy.mock.calls.filter(
      ([request]) => request.metricName === "project",
    );
    expect(projectCalls.length).toBeGreaterThan(0);
    expect(
      filterValuesSpy.mock.calls.some(
        ([request]) => request.source === "filter" && request.enabled === true,
      ),
    ).toBe(false);
    first.unmount();
    document.body.removeChild(first.anchorEl);

    const second = renderErrorFeedPanel();
    fireEvent.click(screen.getByRole("tab", { name: "Query" }));
    const input = await pickQueryOption("Severity", "pick operator...");
    fireEvent.change(input, { target: { value: "is" } });
    fireEvent.click(await screen.findByRole("option", { name: /^is$/i }));
    await waitFor(() =>
      expect(input).toHaveAttribute("placeholder", "pick value..."),
    );
    fireEvent.focus(input);

    expect(
      await screen.findByRole("option", { name: "critical" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "high" })).toBeInTheDocument();
    expect(
      filterValuesSpy.mock.calls.some(
        ([request]) => request.source === "filter" && request.enabled === true,
      ),
    ).toBe(false);
    document.body.removeChild(second.anchorEl);
  });
});

describe("FilterButton", () => {
  it("shows the active count and opens the panel", async () => {
    render(
      wrap(
        <FilterButton
          fields={fields}
          value={[
            {
              field: "name",
              fieldType: "string",
              operator: "contains",
              value: ["x"],
            },
          ]}
          onChange={vi.fn()}
        />,
      ),
    );
    const button = screen.getByRole("button", { name: /filter/i });
    expect(button).toHaveTextContent("Filter1");
    expect(button).toHaveAttribute("aria-expanded", "false");

    fireEvent.click(button);
    await waitFor(() =>
      expect(button).toHaveAttribute("aria-expanded", "true"),
    );
    expect(await screen.findByText("Name")).toBeInTheDocument();
  });

  it("can be driven from outside", async () => {
    const onOpenChange = vi.fn();
    render(
      wrap(
        <FilterButton
          fields={fields}
          value={[]}
          onChange={vi.fn()}
          open={false}
          onOpenChange={onOpenChange}
        />,
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: /filter/i }));
    expect(onOpenChange).toHaveBeenCalledWith(true);
  });
});
