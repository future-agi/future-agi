import PropTypes from "prop-types";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import { ROW_HEIGHT } from "src/theme/sizes";
import AutomationRulesTab from "../view/automation-rules-tab";
import { SOURCE_OPTIONS } from "../constants";

const {
  mockUseAutomationRules,
  mockUseUpdateAutomationRule,
  mockUseDeleteAutomationRule,
  mockUseEvaluateRule,
  mockEvaluateRule,
} = vi.hoisted(() => ({
  mockUseAutomationRules: vi.fn(),
  mockUseUpdateAutomationRule: vi.fn(() => ({ mutate: vi.fn() })),
  mockUseDeleteAutomationRule: vi.fn(() => ({ mutate: vi.fn() })),
  mockUseEvaluateRule: vi.fn(),
  mockEvaluateRule: vi.fn(),
}));

// Renders the parts of AG Grid's DOM the tab relies on: the rows area
// (viewport > container), each row at its height, and the no-rows overlay.
function MockAgGridReact({
  rowData,
  columnDefs,
  context,
  rowHeight,
  getRowHeight,
  noRowsOverlayComponent: NoRowsOverlay,
}) {
  const rows = rowData || [];
  return (
    <div data-testid="ag-grid">
      <div className="ag-center-cols-viewport">
        <div className="ag-center-cols-container">
          {rows.map((row) => (
            <div
              key={row.id}
              data-testid="ag-grid-row"
              style={{ height: getRowHeight?.({ data: row }) ?? rowHeight }}
            >
              {columnDefs.map((col) => {
                const Renderer = col.cellRenderer;
                return Renderer ? (
                  <div key={col.field}>
                    <Renderer data={row} context={context} />
                  </div>
                ) : null;
              })}
            </div>
          ))}
        </div>
      </div>
      {rows.length === 0 && NoRowsOverlay ? <NoRowsOverlay /> : null}
    </div>
  );
}

MockAgGridReact.propTypes = {
  rowData: PropTypes.array,
  columnDefs: PropTypes.array.isRequired,
  context: PropTypes.object,
  rowHeight: PropTypes.number,
  getRowHeight: PropTypes.func,
  noRowsOverlayComponent: PropTypes.elementType,
};

vi.mock("ag-grid-react", () => ({
  AgGridReact: MockAgGridReact,
}));

// Stands in for the confirm dialog: while open it shows its title, text and
// confirm action, so a test can follow the delete flow.
function MockConfirmDialog({ open, title, content, action }) {
  if (!open) return null;
  return (
    <div role="dialog" aria-label={title}>
      <p>{content}</p>
      {action}
    </div>
  );
}

MockConfirmDialog.propTypes = {
  open: PropTypes.bool,
  title: PropTypes.string,
  content: PropTypes.node,
  action: PropTypes.node,
};

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

vi.mock("src/hooks/use-ag-theme", () => ({
  useAgThemeWith: () => ({}),
}));

vi.mock("src/styles/clean-data-table.css", () => ({}));

vi.mock("src/components/custom-dialog", () => ({
  ConfirmDialog: MockConfirmDialog,
}));

vi.mock("../view/create-rule-dialog", () => ({
  default: () => null,
}));

vi.mock("../view/edit-rule-dialog", () => ({
  default: () => null,
}));

vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useAutomationRules: mockUseAutomationRules,
  useUpdateAutomationRule: mockUseUpdateAutomationRule,
  useDeleteAutomationRule: mockUseDeleteAutomationRule,
  useEvaluateRule: mockUseEvaluateRule,
}));

describe("AutomationRulesTab", () => {
  it("only disables the rule that is currently evaluating", async () => {
    const user = userEvent.setup();
    mockUseAutomationRules.mockReturnValue({
      isLoading: false,
      data: {
        results: [
          {
            id: "rule-1",
            name: "Rule One",
            source_type: "trace",
            enabled: true,
            trigger_frequency: "manual",
            trigger_count: 0,
          },
          {
            id: "rule-2",
            name: "Rule Two",
            source_type: "trace",
            enabled: true,
            trigger_frequency: "manual",
            trigger_count: 0,
          },
        ],
      },
      hasNextPage: false,
      fetchNextPage: vi.fn(),
      isFetchingNextPage: false,
    });
    const pendingByRow = [true, false];
    let call = 0;
    mockUseEvaluateRule.mockImplementation(() => ({
      mutate: mockEvaluateRule,
      isPending: pendingByRow[call++ % pendingByRow.length],
    }));

    render(<AutomationRulesTab queueId="queue-1" queue={{ id: "queue-1" }} />);

    expect(screen.getByRole("button", { name: /running/i })).toBeDisabled();
    expect(screen.getByText("Rule Two")).toBeInTheDocument();

    const runNow = screen.getByRole("button", { name: /^run now$/i });
    expect(runNow).toBeEnabled();

    await user.click(runNow);

    expect(mockEvaluateRule).toHaveBeenCalledWith(
      expect.objectContaining({
        queueId: "queue-1",
        ruleId: "rule-2",
      }),
    );
  });

  it("passes the rule's destination metadata when running a dataset rule", async () => {
    const user = userEvent.setup();
    mockEvaluateRule.mockClear();
    mockUseAutomationRules.mockReturnValue({
      isLoading: false,
      data: {
        results: [
          {
            id: "rule-d",
            name: "Dataset Rule",
            source_type: "observation_span",
            enabled: true,
            destination: "dataset",
            dataset: "dataset-1",
            queue: "queue-1",
            trigger_frequency: "manual",
            trigger_count: 0,
          },
        ],
      },
      hasNextPage: false,
      fetchNextPage: vi.fn(),
      isFetchingNextPage: false,
    });
    mockUseEvaluateRule.mockImplementation(() => ({
      mutate: mockEvaluateRule,
      isPending: false,
    }));

    render(<AutomationRulesTab queueId="queue-1" queue={{ id: "queue-1" }} />);

    await user.click(screen.getByRole("button", { name: /^run now$/i }));

    expect(mockEvaluateRule).toHaveBeenCalledWith({
      queueId: "queue-1",
      ruleId: "rule-d",
      rule: expect.objectContaining({
        destination: "dataset",
        dataset: "dataset-1",
      }),
    });
  });

  it("shows an explicit bounded Load more control", async () => {
    const user = userEvent.setup();
    const fetchNextPage = vi.fn();
    mockUseAutomationRules.mockReturnValue({
      isLoading: false,
      data: {
        results: [
          {
            id: "rule-1",
            name: "Rule One",
            source_type: "trace",
            enabled: true,
            trigger_frequency: "manual",
            trigger_count: 0,
          },
        ],
      },
      hasNextPage: true,
      fetchNextPage,
      isFetchingNextPage: false,
    });
    mockUseEvaluateRule.mockReturnValue({
      mutate: mockEvaluateRule,
      isPending: false,
    });

    render(<AutomationRulesTab queueId="queue-1" queue={{ id: "queue-1" }} />);

    await user.click(screen.getByRole("button", { name: "Load more" }));

    expect(fetchNextPage).toHaveBeenCalledTimes(1);
  });

  it("shows an initial failure instead of the no-rules state and retries explicitly", async () => {
    const user = userEvent.setup();
    const refetch = vi.fn();
    mockUseAutomationRules.mockReturnValue({
      isLoading: false,
      data: undefined,
      hasNextPage: false,
      fetchNextPage: vi.fn(),
      isFetchingNextPage: false,
      isError: true,
      isFetchNextPageError: false,
      refetch,
    });
    mockUseEvaluateRule.mockReturnValue({
      mutate: mockEvaluateRule,
      isPending: false,
    });

    render(<AutomationRulesTab queueId="queue-1" queue={{ id: "queue-1" }} />);

    expect(screen.getByRole("alert")).toHaveTextContent(
      "We couldn't load automation rules",
    );
    expect(
      screen.queryByText("No automation rules configured."),
    ).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it("keeps prior rows and retries only the failed next page", async () => {
    const user = userEvent.setup();
    const fetchNextPage = vi.fn();
    const refetch = vi.fn();
    mockUseAutomationRules.mockReturnValue({
      isLoading: false,
      data: {
        results: [
          {
            id: "rule-1",
            name: "Rule One",
            source_type: "trace",
            enabled: true,
            trigger_frequency: "manual",
            trigger_count: 0,
          },
        ],
      },
      hasNextPage: true,
      fetchNextPage,
      isFetchingNextPage: false,
      isError: true,
      isFetchNextPageError: true,
      refetch,
    });
    mockUseEvaluateRule.mockReturnValue({
      mutate: mockEvaluateRule,
      isPending: false,
    });

    render(<AutomationRulesTab queueId="queue-1" queue={{ id: "queue-1" }} />);

    expect(screen.getByText("Rule One")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(fetchNextPage).toHaveBeenCalledTimes(1);
    expect(refetch).not.toHaveBeenCalled();
  });

  it("shows each rule's source with the label the Add Rule dialog uses", () => {
    // One rule per Source type option in the Add Rule dialog, then one whose
    // stored value has no label.
    const unlabelledSource = "future_source";
    const sources = [
      ...SOURCE_OPTIONS.map((option) => option.value),
      unlabelledSource,
    ];
    mockUseAutomationRules.mockReturnValue({
      isLoading: false,
      data: {
        results: sources.map((source, index) => ({
          id: `rule-${index}`,
          name: `Rule ${index}`,
          source_type: source,
          enabled: true,
          trigger_frequency: "manual",
          trigger_count: 0,
        })),
      },
      hasNextPage: false,
      fetchNextPage: vi.fn(),
      isFetchingNextPage: false,
    });
    mockUseEvaluateRule.mockReturnValue({
      mutate: mockEvaluateRule,
      isPending: false,
    });

    render(<AutomationRulesTab queueId="queue-1" queue={{ id: "queue-1" }} />);

    const rows = screen.getAllByTestId("ag-grid-row");
    expect(rows).toHaveLength(sources.length);
    SOURCE_OPTIONS.forEach((option, index) => {
      expect(within(rows[index]).getByText(option.label)).toBeInTheDocument();
      expect(
        within(rows[index]).queryByText(option.value),
      ).not.toBeInTheDocument();
    });
    expect(
      within(rows[sources.length - 1]).getByText(unlabelledSource),
    ).toBeInTheDocument();
  });

  it("names each row's delete button and opens the delete confirmation for that rule", async () => {
    const user = userEvent.setup();
    const deleteRule = vi.fn();
    mockUseDeleteAutomationRule.mockReturnValue({ mutate: deleteRule });
    mockUseAutomationRules.mockReturnValue({
      isLoading: false,
      data: {
        results: [
          {
            id: "rule-1",
            name: "Rule One",
            source_type: "trace",
            enabled: true,
            trigger_frequency: "manual",
            trigger_count: 0,
          },
          {
            id: "rule-2",
            name: "Rule Two",
            source_type: "dataset_row",
            enabled: true,
            trigger_frequency: "manual",
            trigger_count: 0,
          },
        ],
      },
      hasNextPage: false,
      fetchNextPage: vi.fn(),
      isFetchingNextPage: false,
    });
    mockUseEvaluateRule.mockReturnValue({
      mutate: mockEvaluateRule,
      isPending: false,
    });

    render(<AutomationRulesTab queueId="queue-1" queue={{ id: "queue-1" }} />);

    const rows = screen.getAllByTestId("ag-grid-row");
    const deleteButtons = screen.getAllByRole("button", {
      name: "Delete rule",
    });
    expect(deleteButtons).toHaveLength(rows.length);
    expect(
      within(rows[1]).getByRole("button", { name: "Delete rule" }),
    ).toBe(deleteButtons[1]);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    await user.click(deleteButtons[1]);

    const dialog = screen.getByRole("dialog", {
      name: "Delete Automation Rule",
    });
    expect(dialog).toHaveTextContent('delete the rule "Rule Two"');
    await user.click(within(dialog).getByRole("button", { name: "Delete" }));
    expect(deleteRule).toHaveBeenCalledWith(
      { queueId: "queue-1", ruleId: "rule-2" },
      expect.objectContaining({ onSettled: expect.any(Function) }),
    );
  });

  describe("row heights", () => {
    const rowPx = `${ROW_HEIGHT.default}px`;
    const tab = () => (
      <AutomationRulesTab queueId="queue-1" queue={{ id: "queue-1" }} />
    );

    const rulesState = (overrides) => ({
      isLoading: false,
      data: { results: [] },
      hasNextPage: false,
      fetchNextPage: vi.fn(),
      isFetchingNextPage: false,
      isError: false,
      isFetchNextPageError: false,
      refetch: vi.fn(),
      ...overrides,
    });

    const oneRule = {
      results: [
        {
          id: "rule-1",
          name: "Rule One",
          source_type: "trace",
          enabled: true,
          trigger_frequency: "manual",
          trigger_count: 0,
        },
      ],
    };

    const rowsAreaMinHeights = () => {
      const grid = screen.getByTestId("ag-grid");
      return [".ag-center-cols-viewport", ".ag-center-cols-container"].map(
        (selector) => getComputedStyle(grid.querySelector(selector)).minHeight,
      );
    };

    it("keeps skeleton and rule rows at one height and ends the grid at its last row", () => {
      mockUseEvaluateRule.mockReturnValue({
        mutate: mockEvaluateRule,
        isPending: false,
      });
      mockUseAutomationRules.mockReturnValue(
        rulesState({ isLoading: true, data: undefined }),
      );

      const { rerender } = render(tab());

      const skeletonRows = screen.getAllByTestId("ag-grid-row");
      expect(skeletonRows).toHaveLength(3);
      skeletonRows.forEach((row) => expect(row).toHaveStyle({ height: rowPx }));
      expect(rowsAreaMinHeights()).toEqual([rowPx, rowPx]);

      mockUseAutomationRules.mockReturnValue(rulesState({ data: oneRule }));
      rerender(tab());

      expect(screen.getByText("Rule One")).toBeInTheDocument();
      const ruleRows = screen.getAllByTestId("ag-grid-row");
      expect(ruleRows).toHaveLength(1);
      expect(ruleRows[0]).toHaveStyle({ height: rowPx });
      expect(rowsAreaMinHeights()).toEqual([rowPx, rowPx]);
    });

    it("keeps AG Grid's default minimum when there are no rules so the empty state fits", () => {
      mockUseEvaluateRule.mockReturnValue({
        mutate: mockEvaluateRule,
        isPending: false,
      });
      mockUseAutomationRules.mockReturnValue(rulesState({ data: oneRule }));

      const { rerender } = render(tab());

      expect(rowsAreaMinHeights()).toEqual([rowPx, rowPx]);

      mockUseAutomationRules.mockReturnValue(
        rulesState({ data: { results: [] } }),
      );
      rerender(tab());

      expect(screen.queryAllByTestId("ag-grid-row")).toHaveLength(0);
      expect(
        screen.getByText("No automation rules configured."),
      ).toBeInTheDocument();
      expect(rowsAreaMinHeights()).not.toContain(rowPx);
    });
  });
});
