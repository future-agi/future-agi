import { describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  FILTER_VALUE_FIXED_UNAVAILABLE_MESSAGE,
  FILTER_VALUE_UNAVAILABLE_MESSAGE,
} from "src/utils/queryReadState";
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

  it("makes a field's values fixed only when the field sets allowCustomValue: false", () => {
    const [closed, fixed, open] = fieldsToProperties([
      { id: "a", label: "A", type: "enum", options: ["x"] },
      { id: "b", label: "B", type: "enum", options: [], allowCustomValue: false },
      { id: "c", label: "C", type: "enum", options: ["x"], allowCustomValue: true },
    ]);
    // A list closed by default keeps the Query tab as it was.
    expect(closed).toMatchObject({ allowCustomValue: false });
    expect(closed).not.toHaveProperty("fixedValues");
    expect(fixed).toMatchObject({ allowCustomValue: false, fixedValues: true });
    expect(open).not.toHaveProperty("fixedValues");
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

  it("marks only a pick-several enum as multiValue", () => {
    const [several, typed, one, plain, text, selectable] = fieldsToProperties([
      { id: "a", label: "A", type: "enum", multiple: true, options: ["x"] },
      {
        id: "b",
        label: "B",
        type: "enum",
        multiple: true,
        options: [],
        allowCustomValue: true,
      },
      { id: "c", label: "C", type: "enum", multiple: false, options: ["x"] },
      { id: "d", label: "D", type: "enum", options: ["x"] },
      { id: "e", label: "E", type: "text", multiple: true },
      {
        id: "f",
        label: "F",
        type: "enum",
        multiple: true,
        typeSelectable: true,
      },
    ]);
    expect(several).toMatchObject({ multiValue: true, allowCustomValue: false });
    expect(typed).toMatchObject({ multiValue: true, allowCustomValue: true });
    for (const property of [one, plain, text, selectable])
      expect(property).not.toHaveProperty("multiValue");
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

  const twoGroups = [
    { id: "a", label: "A", category: "one" },
    { id: "b", label: "B", category: "two" },
  ];

  it("gives every category the one icon unless the screen names icons", () => {
    expect(fieldsToCategories(twoGroups, { one: "First" })).toEqual([
      { key: "all", label: "All", icon: "solar:widget-4-linear" },
      { key: "one", label: "First", icon: "solar:tuning-2-linear" },
      { key: "two", label: "two", icon: "solar:tuning-2-linear" },
    ]);
    expect(fieldsToCategories(twoGroups, { one: "First" }, {})).toEqual(
      fieldsToCategories(twoGroups, { one: "First" }),
    );
  });

  it("uses the screen's icon for each category it names", () => {
    expect(
      fieldsToCategories(twoGroups, undefined, {
        all: "solar:list-linear",
        one: "solar:book-bookmark-linear",
      }),
    ).toEqual([
      { key: "all", label: "All", icon: "solar:list-linear" },
      { key: "one", label: "one", icon: "solar:book-bookmark-linear" },
      { key: "two", label: "two", icon: "solar:tuning-2-linear" },
    ]);
    // One category still gets no sidebar, icons or not.
    expect(
      fieldsToCategories([twoGroups[0]], {}, { one: "solar:list-linear" }),
    ).toEqual([]);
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

  it("never enables filter_values for source 'observe'", async () => {
    filterValuesSpy.mockClear();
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
          source="observe"
        />,
      ),
    );

    fireEvent.click(screen.getByRole("tab", { name: "Query" }));
    await pickQueryOption("Project", "pick operator...");

    expect(
      filterValuesSpy.mock.calls.some(
        ([request]) => request.source === "observe" && request.enabled === true,
      ),
    ).toBe(false);
    utils.unmount();
    document.body.removeChild(anchorEl);
  });
});

// Each opt-in below changes nothing unless a screen sets it, so every test
// also renders the panel without it.
describe("FilterPanel opt-ins", () => {
  const renderPanel = (props) => {
    const anchorEl = document.createElement("button");
    document.body.appendChild(anchorEl);
    const onChange = props.onChange ?? vi.fn();
    const utils = render(
      wrap(
        <FilterPanel
          anchorEl={anchorEl}
          open
          onClose={vi.fn()}
          value={[]}
          {...props}
          onChange={onChange}
        />,
      ),
    );
    return {
      onChange,
      unmount: () => {
        utils.unmount();
        document.body.removeChild(anchorEl);
      },
    };
  };
  const openProperties = (text) => {
    fireEvent.click(screen.getByRole("button", { name: "Property" }));
    if (text)
      fireEvent.change(screen.getByPlaceholderText("Search properties..."), {
        target: { value: text },
      });
  };
  const propertyOption = (id) =>
    document.querySelector(`[data-filter-property-option="${id}"]`);
  const keyFields = [
    { id: "key:owner", label: "Owner", type: "text", rowGroup: "key" },
    { id: "kind", label: "Kind", type: "text" },
  ];
  // Any typed word names a key field of its own, as a screen's customField would.
  const customField = {
    label: "Use key",
    fromSearch: (text) =>
      /^[a-z.]+$/.test(text)
        ? { id: `key:${text}`, label: `Key: ${text}`, type: "text", rowGroup: "key" }
        : null,
  };

  it("offers a typed field from customField, as Tracing offers an exact attribute", async () => {
    const without = renderPanel({ fields: keyFields });
    openProperties("team.lead");
    expect(document.querySelector("[data-filter-property-typed]")).toBeNull();
    expect(screen.getByText("No properties found")).toBeInTheDocument();
    without.unmount();

    const { onChange } = renderPanel({ fields: keyFields, customField });
    openProperties("team.lead");
    const typed = propertyOption("key:team.lead");
    expect(typed).toHaveAttribute("data-filter-property-typed");
    expect(typed).toHaveTextContent("Use key: team.lead");
    // A text the builder names nothing for, or a field already listed, adds no row.
    fireEvent.change(screen.getByPlaceholderText("Search properties..."), {
      target: { value: "Bad Key" },
    });
    expect(document.querySelector("[data-filter-property-typed]")).toBeNull();
    fireEvent.change(screen.getByPlaceholderText("Search properties..."), {
      target: { value: "owner" },
    });
    expect(document.querySelector("[data-filter-property-typed]")).toBeNull();
    fireEvent.change(screen.getByPlaceholderText("Search properties..."), {
      target: { value: "team.lead" },
    });
    fireEvent.click(propertyOption("key:team.lead"));
    expect(screen.getByText("Key: team.lead")).toBeInTheDocument();
    fireEvent.change(screen.getByPlaceholderText("Enter text..."), {
      target: { value: "ops" },
    });
    await waitFor(() =>
      expect(onChange).toHaveBeenLastCalledWith([
        expect.objectContaining({ field: "key:team.lead", value: "ops" }),
      ]),
    );
  });

  it("keeps the fields of one rowGroup to one row at a time", () => {
    const heldOwner = [
      { field: "key:owner", fieldType: "string", operator: "contains", value: "a" },
    ];
    const ungrouped = keyFields.map((field) => ({ ...field, rowGroup: undefined }));
    const without = renderPanel({ fields: ungrouped, value: heldOwner });
    fireEvent.click(screen.getByRole("button", { name: "Add filter" }));
    openProperties();
    expect(propertyOption("key:owner")).not.toBeNull();
    without.unmount();

    renderPanel({ fields: keyFields, value: heldOwner, customField });
    fireEvent.click(screen.getByRole("button", { name: "Add filter" }));
    openProperties();
    // The second row offers nothing of the held group, typed fields included.
    expect(propertyOption("key:owner")).toBeNull();
    expect(propertyOption("kind")).not.toBeNull();
    fireEvent.change(screen.getByPlaceholderText("Search properties..."), {
      target: { value: "team.lead" },
    });
    expect(document.querySelector("[data-filter-property-typed]")).toBeNull();
  });

  it("asks the screen for a searched field's values, with its loading and empty words", async () => {
    const pickRow = (field) => [
      { field, fieldType: "categorical", operator: "equals", value: [] },
    ];
    const without = renderPanel({
      fields: [{ id: "agent", label: "Agent", type: "enum", options: [] }],
      value: pickRow("agent"),
    });
    expect(
      document.querySelector('[data-filter-value-trigger="agent"]'),
    ).toHaveTextContent("Search or enter an exact value");
    without.unmount();

    const onSearch = vi.fn();
    const searched = (more) => [
      {
        id: "agent",
        label: "Agent",
        type: "enum",
        options: [],
        multiple: false,
        allowCustomValue: false,
        onSearch,
        noOptionsText: "No matching agents",
        ...more,
      },
    ];
    const loading = renderPanel({
      fields: searched({ loading: true }),
      value: pickRow("agent"),
    });
    const trigger = () =>
      document.querySelector('[data-filter-value-trigger="agent"]');
    expect(trigger()).toHaveTextContent("Loading...");
    loading.unmount();

    renderPanel({ fields: searched(), value: pickRow("agent") });
    expect(trigger()).toHaveTextContent("No matching agents");
    fireEvent.click(trigger());
    fireEvent.change(screen.getByPlaceholderText("Search values..."), {
      target: { value: "rea" },
    });
    // The settled search goes to the screen; the list shows its answer.
    await waitFor(() => expect(onSearch).toHaveBeenLastCalledWith("rea"), {
      timeout: 2000,
    });
    expect(
      document.querySelector("[data-filter-value-options-list]"),
    ).toHaveTextContent("No matching agents");
  });

  it("takes a value that differs from an option only in case when the field is caseSensitive", () => {
    const tagRow = [
      { field: "tag", fieldType: "categorical", operator: "equals", value: [] },
    ];
    const tagField = (more) => [
      {
        id: "tag",
        label: "Tag",
        type: "enum",
        options: ["Finance"],
        multiple: false,
        allowCustomValue: true,
        ...more,
      },
    ];
    const typeTag = () => {
      fireEvent.click(document.querySelector('[data-filter-value-trigger="tag"]'));
      fireEvent.change(screen.getByPlaceholderText("Search values..."), {
        target: { value: "finance" },
      });
    };
    const without = renderPanel({ fields: tagField(), value: tagRow });
    typeTag();
    expect(
      document.querySelector('[data-filter-value-option="finance"]'),
    ).toBeNull();
    without.unmount();

    renderPanel({ fields: tagField({ caseSensitive: true }), value: tagRow });
    typeTag();
    expect(
      document.querySelector('[data-filter-value-option="finance"]'),
    ).toHaveTextContent("+ Specify: finance");
  });

  it("blocks session replay of a blockReplay field's text box, and of no other", async () => {
    const blocked = "[data-sentry-block], .ph-no-capture";
    const textRow = (field) => [
      { field, fieldType: "string", operator: "contains", value: "x" },
    ];
    const without = renderPanel({
      fields: [{ id: "phrase", label: "Phrase", type: "text" }],
      value: textRow("phrase"),
    });
    expect((await screen.findByDisplayValue("x")).closest(blocked)).toBeNull();
    without.unmount();

    renderPanel({
      fields: [{ id: "phrase", label: "Phrase", type: "text", blockReplay: true }],
      value: textRow("phrase"),
    });
    const box = await screen.findByDisplayValue("x");
    expect(box.closest("[data-sentry-block]")).not.toBeNull();
    expect(box.closest(".ph-no-capture")).not.toBeNull();
  });

  // The Query tab's field list, opened by focusing its input.
  const queryFieldOptions = () =>
    [...document.querySelectorAll("[data-query-field-options-list] li")].map(
      (item) => item.textContent,
    );
  const openQueryFields = async () => {
    fireEvent.click(screen.getByRole("tab", { name: "Query" }));
    fireEvent.focus(screen.getByRole("combobox"));
    await waitFor(() => expect(queryFieldOptions().length).toBeGreaterThan(0));
  };
  const offered = (name) =>
    queryFieldOptions().some((text) => text.startsWith(name));
  // The tokens in the Query input; each one's × removes it.
  const queryTokens = () =>
    [...document.querySelectorAll(".MuiAutocomplete-root .MuiChip-root")];
  const ungroup = (list) =>
    list.map((field) => ({ ...field, rowGroup: undefined }));

  it("keeps the fields of one rowGroup to one token in the Query tab", async () => {
    const heldOwner = [
      { field: "key:owner", fieldType: "string", operator: "contains", value: "a" },
    ];
    const without = renderPanel({ fields: ungroup(keyFields), value: heldOwner });
    await openQueryFields();
    expect(offered("Owner")).toBe(true);
    without.unmount();

    renderPanel({ fields: keyFields, value: heldOwner });
    await openQueryFields();
    // The owner token holds the group, so the list leaves the group out.
    expect(offered("Owner")).toBe(false);
    expect(offered("Kind")).toBe(true);
  });

  it("turns only the first token of a rowGroup into a row, and says which one it left out", async () => {
    const groupFields = [
      ...keyFields,
      { id: "key:lead", label: "Lead", type: "text", rowGroup: "key" },
    ];
    // Two rows of one group can only come from outside the panel.
    const textRow = (field, value) => ({
      field,
      fieldType: "string",
      operator: "contains",
      value,
    });
    const value = [
      textRow("key:owner", "a"),
      textRow("key:lead", "b"),
      textRow("kind", "c"),
    ];
    const removeKindToken = () => {
      fireEvent.click(screen.getByRole("tab", { name: "Query" }));
      const tokens = queryTokens();
      expect(tokens).toHaveLength(3);
      fireEvent.click(tokens[2].querySelector(".MuiChip-deleteIcon"));
    };
    const without = renderPanel({ fields: ungroup(groupFields), value });
    removeKindToken();
    await waitFor(() =>
      expect(without.onChange).toHaveBeenLastCalledWith([
        expect.objectContaining({ field: "key:owner", value: ["a"] }),
        expect.objectContaining({ field: "key:lead", value: ["b"] }),
      ]),
    );
    expect(screen.queryByText(/was not added/)).toBeNull();
    without.unmount();

    const { onChange } = renderPanel({ fields: groupFields, value });
    removeKindToken();
    await waitFor(() =>
      expect(onChange).toHaveBeenLastCalledWith([
        expect.objectContaining({ field: "key:owner", value: ["a"] }),
      ]),
    );
    expect(
      screen.getByText(
        "Lead was not added: it can't be combined with a filter already set.",
      ),
    ).toBeInTheDocument();
    // The left-out token leaves the input, which shows the rows it made.
    expect(queryTokens()).toHaveLength(1);
    // The notice is about that Query edit; another tab ends it.
    fireEvent.click(screen.getByRole("tab", { name: "Basic" }));
    fireEvent.click(screen.getByRole("tab", { name: "Query" }));
    expect(screen.queryByText(/was not added/)).toBeNull();
  });

  it("leaves out the group of a typed field's row in the Query tab", async () => {
    // A row on a field the list does not carry, as a typed field makes.
    const typedRow = (more = {}) => [
      {
        field: "key:team.lead",
        fieldType: "string",
        operator: "contains",
        value: "a",
        ...more,
      },
    ];
    const without = renderPanel({ fields: keyFields, value: typedRow() });
    await openQueryFields();
    expect(offered("Owner")).toBe(true);
    without.unmount();

    renderPanel({ fields: keyFields, value: typedRow({ rowGroup: "key" }) });
    await openQueryFields();
    expect(offered("Owner")).toBe(false);
    expect(offered("Kind")).toBe(true);
  });

  it("opens a token's group to it again in the Query tab while that token is edited", async () => {
    renderPanel({
      fields: keyFields,
      value: [
        {
          field: "key:owner",
          fieldType: "string",
          operator: "contains",
          value: "a",
          rowGroup: "key",
        },
      ],
    });
    await openQueryFields();
    expect(offered("Owner")).toBe(false);
    fireEvent.click(queryTokens()[0]);
    // Back to the field: clear the value, then undo the operator and field.
    const input = screen.getByRole("combobox");
    fireEvent.change(input, { target: { value: "" } });
    fireEvent.keyDown(input, { key: "Backspace" });
    fireEvent.keyDown(input, { key: "Backspace" });
    await waitFor(() =>
      expect(input).toHaveAttribute(
        "placeholder",
        "type to filter — e.g. field → operator → value",
      ),
    );
    fireEvent.focus(input);
    await waitFor(() => expect(offered("Owner")).toBe(true));
  });

  it("blocks session replay of the Query input when a field has blockReplay, and not otherwise", () => {
    const without = renderPanel({
      fields: [{ id: "phrase", label: "Phrase", type: "text" }],
    });
    fireEvent.click(screen.getByRole("tab", { name: "Query" }));
    expect(
      screen
        .getByRole("combobox")
        .closest("[data-sentry-block], .ph-no-capture"),
    ).toBeNull();
    without.unmount();

    renderPanel({
      fields: [{ id: "phrase", label: "Phrase", type: "text", blockReplay: true }],
    });
    fireEvent.click(screen.getByRole("tab", { name: "Query" }));
    const input = screen.getByRole("combobox");
    expect(input.closest("[data-sentry-block]")).not.toBeNull();
    expect(input.closest(".ph-no-capture")).not.toBeNull();
  });

  // A field whose values the screen reads itself, on a row with no value yet.
  const agentRow = (value = []) => [
    { field: "agent", fieldType: "categorical", operator: "equals", value },
  ];
  const agentField = (more) => [
    {
      id: "agent",
      label: "Agent",
      type: "enum",
      options: [],
      multiple: false,
      allowCustomValue: false,
      onSearch: vi.fn(),
      ...more,
    },
  ];
  const agentTrigger = () =>
    document.querySelector('[data-filter-value-trigger="agent"]');
  const agentList = () =>
    document.querySelector("[data-filter-value-options-list]");

  it("shows a failed read of a searched field's values as the panel does, with Retry through the screen", () => {
    const without = renderPanel({
      fields: agentField({ noOptionsText: "Couldn't load agents." }),
      value: agentRow(),
    });
    fireEvent.click(agentTrigger());
    expect(agentList()).toHaveTextContent("Couldn't load agents.");
    expect(within(agentList()).queryByRole("button", { name: "Retry" })).toBeNull();
    without.unmount();

    // A field that takes typed values keeps the panel's own read message.
    const typedValues = renderPanel({
      fields: agentField({ allowCustomValue: true, failed: true, onRetry: vi.fn() }),
      value: agentRow(),
    });
    fireEvent.click(agentTrigger());
    expect(agentList()).toHaveTextContent(FILTER_VALUE_UNAVAILABLE_MESSAGE);
    typedValues.unmount();

    const onRetry = vi.fn();
    renderPanel({
      fields: agentField({
        failed: true,
        onRetry,
        noOptionsText: "Couldn't load agents.",
      }),
      value: agentRow(),
    });
    expect(agentTrigger()).toHaveTextContent("Couldn't load agents.");
    fireEvent.click(agentTrigger());
    // allowCustomValue: false takes no typed value, so no "exact value".
    expect(agentList()).toHaveTextContent(FILTER_VALUE_FIXED_UNAVAILABLE_MESSAGE);
    expect(agentList()).not.toHaveTextContent(/exact value/);
    fireEvent.click(within(agentList()).getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledOnce();
  });

  it("shows a searched field's empty words above a value it still lists", () => {
    const reader = [{ value: "a1", label: "Reader" }];
    // A plain list shows its options and no empty words.
    const without = renderPanel({
      fields: [
        {
          id: "agent",
          label: "Agent",
          type: "enum",
          options: reader,
          multiple: false,
          noOptionsText: "No agents yet",
        },
      ],
      value: agentRow(["a1"]),
    });
    fireEvent.click(agentTrigger());
    expect(agentList()).not.toHaveTextContent("No agents yet");
    without.unmount();

    renderPanel({
      fields: agentField({ options: reader, noOptionsText: "No agents yet" }),
      value: agentRow(["a1"]),
    });
    fireEvent.click(agentTrigger());
    expect(agentList()).toHaveTextContent("No agents yet");
    expect(
      document.querySelector('[data-filter-value-option="a1"]'),
    ).toHaveAttribute("aria-checked", "true");
  });

  it("names a selected value its options leave out from valueLabels", () => {
    const without = renderPanel({
      fields: agentField(),
      value: agentRow(["a1"]),
    });
    expect(agentTrigger()).toHaveTextContent("a1");
    without.unmount();

    renderPanel({
      fields: agentField({ valueLabels: { a1: "Reader" } }),
      value: agentRow(["a1"]),
    });
    expect(agentTrigger()).toHaveTextContent("Reader");
    expect(agentTrigger()).not.toHaveTextContent("a1");
  });

  // One Query-tab step: type, take the highlighted option, wait for the next phase.
  const queryStep = async (typed, nextPlaceholder) => {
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
  // Agent, then "is", in the Query tab.
  const toAgentValue = async (nextPlaceholder) => {
    fireEvent.click(screen.getByRole("tab", { name: "Query" }));
    const input = await queryStep("Agent", "pick operator...");
    fireEvent.change(input, { target: { value: "is" } });
    fireEvent.click(await screen.findByRole("option", { name: /^is$/i }));
    await waitFor(() =>
      expect(input).toHaveAttribute("placeholder", nextPlaceholder),
    );
    return input;
  };
  const queryValueStatus = () =>
    document.querySelector("[data-query-value-status]");

  it("takes no typed value in the Query tab for an allowCustomValue: false field, and says why there", async () => {
    // Without it, a field with no options takes the typed text.
    const without = renderPanel({
      fields: agentField({
        allowCustomValue: undefined,
        noOptionsText: "No agents yet",
      }),
    });
    let input = await toAgentValue("type or pick value...");
    fireEvent.change(input, { target: { value: "Reader" } });
    expect(queryValueStatus()).toBeNull();
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() =>
      expect(without.onChange).toHaveBeenLastCalledWith([
        expect.objectContaining({ field: "agent", value: ["Reader"] }),
      ]),
    );
    without.unmount();

    const { onChange } = renderPanel({
      fields: agentField({ noOptionsText: "No agents yet" }),
    });
    input = await toAgentValue("pick value...");
    fireEvent.change(input, { target: { value: "Reader" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(queryTokens()).toHaveLength(0);
    expect(input).toHaveValue("Reader");
    expect(queryValueStatus()).toHaveTextContent("No agents yet");
    expect(onChange).not.toHaveBeenCalled();
  });

  it("shows a failed or loading read under the Query input, with Retry through the screen", async () => {
    const onRetry = vi.fn();
    const failed = renderPanel({
      fields: agentField({
        failed: true,
        onRetry,
        noOptionsText: "Couldn't load agents.",
      }),
    });
    await toAgentValue("pick value...");
    expect(queryValueStatus()).toHaveTextContent(
      FILTER_VALUE_FIXED_UNAVAILABLE_MESSAGE,
    );
    fireEvent.click(
      within(queryValueStatus()).getByRole("button", { name: "Retry" }),
    );
    expect(onRetry).toHaveBeenCalledOnce();
    failed.unmount();

    renderPanel({ fields: agentField({ loading: true }) });
    await toAgentValue("loading values...");
    expect(queryValueStatus()).toHaveTextContent("Loading values…");
  });

  // A pick-several field that takes typed values, with a row group of its
  // own, as a Tag field is; and its one row, holding `value`.
  const tagFields = (more = {}) => [
    {
      id: "tag",
      label: "Tag",
      type: "enum",
      multiple: true,
      options: ["billing"],
      allowCustomValue: true,
      operators: ["in"],
      rowGroup: "tag",
      ...more,
    },
    { id: "kind", label: "Kind", type: "text" },
  ];
  // The same field as one typed value, as before it took several.
  const oneTextTag = () =>
    tagFields({ type: "text", multiple: undefined, options: undefined });
  const tagRow = (value) => [
    { field: "tag", fieldType: "string", operator: "in", value },
  ];

  it("keeps a pick-several field's value list for typed values while it has no options", async () => {
    const without = renderPanel({ fields: oneTextTag(), value: tagRow([]) });
    expect(screen.getByPlaceholderText("Enter text...")).toBeInTheDocument();
    without.unmount();

    const { onChange } = renderPanel({
      fields: tagFields({ options: [] }),
      value: tagRow([]),
    });
    expect(screen.queryByPlaceholderText("Enter text...")).toBeNull();
    fireEvent.click(
      document.querySelector('[data-filter-value-trigger="tag"]'),
    );
    // "+ Specify" takes each typed value, and the list stays open between them.
    for (const typed of ["billing", "ops"]) {
      fireEvent.change(screen.getByPlaceholderText("Search values..."), {
        target: { value: typed },
      });
      fireEvent.click(
        document.querySelector(`[data-filter-value-option="${typed}"]`),
      );
    }
    await waitFor(() =>
      expect(onChange).toHaveBeenLastCalledWith([
        expect.objectContaining({ field: "tag", value: ["billing", "ops"] }),
      ]),
    );
  });

  it("adds a Query token's value for a pick-several field to its row's list, and × takes the row", async () => {
    // A field that takes one value: its token holds the group, as before.
    const without = renderPanel({
      fields: oneTextTag(),
      value: tagRow(["billing"]),
    });
    await openQueryFields();
    expect(offered("Tag")).toBe(false);
    without.unmount();

    const { onChange } = renderPanel({
      fields: tagFields(),
      value: tagRow(["billing"]),
    });
    await openQueryFields();
    expect(offered("Tag")).toBe(true);
    await queryStep("Tag", "pick operator...");
    const input = await queryStep("equals", "type or pick value...");
    fireEvent.change(input, { target: { value: "ops" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() =>
      expect(onChange).toHaveBeenLastCalledWith([
        expect.objectContaining({
          field: "tag",
          operator: "in",
          value: ["billing", "ops"],
        }),
      ]),
    );
    // One token for the one row, its values joined; nothing was refused.
    expect(queryTokens()).toHaveLength(1);
    expect(queryTokens()[0]).toHaveTextContent("Tag equals billing – ops");
    expect(screen.queryByText(/was not added/)).toBeNull();
    fireEvent.click(queryTokens()[0].querySelector(".MuiChip-deleteIcon"));
    await waitFor(() => expect(onChange.mock.lastCall[0] ?? []).toEqual([]));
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

  it("draws Tracing's pill when asked, with the count in its name", async () => {
    const { rerender } = render(
      wrap(
        <FilterButton
          appearance="pill"
          fields={fields}
          value={[]}
          onChange={vi.fn()}
        />,
      ),
    );
    const empty = screen.getByRole("button", { name: "Filter" });
    expect(empty.textContent).toBe("Filter");
    expect(empty.querySelector(".MuiBadge-dot")).toBeNull();

    rerender(
      wrap(
        <FilterButton
          appearance="pill"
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
    const button = screen.getByRole("button", { name: "Filter, 1 active" });
    expect(button.textContent).toBe("Filter");
    expect(button.querySelector(".MuiBadge-dot")).not.toBeNull();
    expect(button).toHaveAttribute("aria-expanded", "false");

    fireEvent.click(button);
    await waitFor(() =>
      expect(button).toHaveAttribute("aria-expanded", "true"),
    );
    expect(await screen.findByText("Name")).toBeInTheDocument();
  });

  it("shows the screen's categories in the property picker's sidebar", async () => {
    const grouped = [
      { ...fields[0], category: "run" },
      { ...fields[1], category: "meta" },
    ];
    render(
      wrap(
        <FilterButton
          appearance="pill"
          fields={grouped}
          value={[]}
          onChange={vi.fn()}
          categoryLabels={{ run: "Run", meta: "Meta" }}
          categoryIcons={{ run: "solar:play-linear" }}
        />,
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    fireEvent.click(await screen.findByRole("button", { name: "Property" }));
    expect(await screen.findByText("Run")).toBeInTheDocument();
    expect(screen.getByText("Meta")).toBeInTheDocument();
    expect(screen.getByLabelText("Run property count")).toHaveTextContent(
      "1",
    );
    expect(screen.getByLabelText("All property count")).toHaveTextContent(
      "2",
    );
  });

  it("lets the keyboard choose a sidebar category, and says which is chosen", async () => {
    const grouped = [
      { ...fields[0], category: "run" },
      { ...fields[1], category: "meta" },
    ];
    render(
      wrap(
        <FilterButton
          fields={grouped}
          value={[]}
          onChange={vi.fn()}
          categoryLabels={{ run: "Run", meta: "Meta" }}
        />,
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    fireEvent.click(await screen.findByRole("button", { name: "Property" }));
    // A sidebar entry is the parent of its count.
    const entry = (label) =>
      screen.getByLabelText(`${label} property count`).parentElement;
    const listed = () =>
      [...document.querySelectorAll("[data-filter-property-option]")].map(
        (option) => option.getAttribute("data-filter-property-option"),
      );
    await screen.findByLabelText("Run property count");
    const run = entry("Run");
    expect(run).toHaveAttribute("role", "button");
    expect(run).toHaveAttribute("tabindex", "0");
    expect(run).toHaveAccessibleName("Run, 1 property");
    expect(run).toHaveAttribute("aria-pressed", "false");
    expect(entry("All")).toHaveAccessibleName("All, 2 properties");
    expect(entry("All")).toHaveAttribute("aria-pressed", "true");
    expect(listed()).toHaveLength(2);

    fireEvent.keyDown(run, { key: "Enter" });
    expect(run).toHaveAttribute("aria-pressed", "true");
    expect(entry("All")).toHaveAttribute("aria-pressed", "false");
    expect(listed()).toEqual(["status"]);
  });

  it("hands its trigger to triggerRef, so a screen can move focus to it", () => {
    const triggerRef = { current: null };
    render(
      wrap(
        <FilterButton
          fields={fields}
          value={[]}
          onChange={vi.fn()}
          triggerRef={triggerRef}
        />,
      ),
    );
    expect(triggerRef.current).toBe(
      screen.getByRole("button", { name: "Filter" }),
    );
  });
});
