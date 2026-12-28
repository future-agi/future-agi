import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import ExportToDatasetDialog from "../export-to-dataset-dialog";

const mocks = vi.hoisted(() => ({
  exportMutate: vi.fn(),
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

const exportFields = {
  fields: [
    {
      id: "source_type",
      label: "Source type",
      column: "source_type",
      data_type: "text",
      group: "Source",
      default: true,
    },
  ],
  default_mapping: [
    {
      field: "source_type",
      column: "source_type",
      enabled: true,
    },
  ],
};

vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useAnnotationQueueExportFields: () => ({
    data: exportFields,
    isLoading: false,
  }),
  useExportToDataset: () => ({
    mutate: mocks.exportMutate,
    isPending: false,
  }),
}));

vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({
    data: [],
    isLoading: false,
    isFetching: false,
  }),
  useGetDatasetColumns: () => ({
    data: [],
    isLoading: false,
  }),
}));

describe("ExportToDatasetDialog custom attribute path", () => {
  beforeEach(() => {
    mocks.exportMutate.mockReset();
  });

  it("keeps focus while typing and updates Dataset column to follow the typed path", async () => {
    const user = userEvent.setup();
    render(
      <ExportToDatasetDialog open onClose={vi.fn()} queueId="queue-1" />,
    );

    await user.click(screen.getByRole("button", { name: "Add Column" }));
    let rows = screen.getAllByTestId("export-mapping-row");
    const firstCustomRow = rows.at(-1);
    const firstPathInput = within(firstCustomRow).getByLabelText("Attribute path");
    const firstColInput = within(firstCustomRow).getByLabelText("Dataset column");

    await user.type(firstPathInput, "span_attributes.customer.tier");
    expect(firstPathInput).toHaveValue("span_attributes.customer.tier");
    expect(firstPathInput).toHaveFocus();
    expect(firstColInput).toHaveValue("customer.tier");

    // Add a second custom row: it should derive its own column without colliding on "s".
    await user.click(screen.getByRole("button", { name: "Add Column" }));
    rows = screen.getAllByTestId("export-mapping-row");
    const secondCustomRow = rows.at(-1);
    const secondPathInput = within(secondCustomRow).getByLabelText("Attribute path");
    const secondColInput = within(secondCustomRow).getByLabelText("Dataset column");

    await user.type(secondPathInput, "span_attributes.customer.plan");
    expect(secondPathInput).toHaveValue("span_attributes.customer.plan");
    expect(secondColInput).toHaveValue("customer.plan");
    expect(screen.queryByText(/Duplicate column/i)).not.toBeInTheDocument();
  });

  it("preserves a user-edited Dataset column name when the Attribute path changes later", async () => {
    const user = userEvent.setup();
    render(
      <ExportToDatasetDialog open onClose={vi.fn()} queueId="queue-1" />,
    );

    await user.click(screen.getByRole("button", { name: "Add Column" }));
    const customRow = screen.getAllByTestId("export-mapping-row").at(-1);
    const pathInput = within(customRow).getByLabelText("Attribute path");
    const colInput = within(customRow).getByLabelText("Dataset column");

    await user.type(pathInput, "span_attributes.customer.tier");
    expect(colInput).toHaveValue("customer.tier");

    await user.clear(colInput);
    await user.type(colInput, "account_tier");
    await user.type(pathInput, "_v2");

    expect(pathInput).toHaveValue("span_attributes.customer.tier_v2");
    expect(colInput).toHaveValue("account_tier");
  });
});
