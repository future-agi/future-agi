import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import BulkExportScheduleDialog from "../BulkExportScheduleDialog";

const { post, get } = vi.hoisted(() => ({ post: vi.fn(), get: vi.fn() }));
vi.mock("src/sections/settings/integrations/access", async (original) => ({
  ...(await original()),
  useCanManageIntegrations: () => true,
}));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { post, get },
}));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const columns = [{ id: "trace_id", name: "Trace Id" }];

describe("BulkExportScheduleDialog stale initialFields pruning", () => {
  it("drops missing field ids when the catalog loads and applies remaining fields", async () => {
    get.mockResolvedValueOnce({ data: { fields: columns } });
    const onApply = vi.fn();
    const onClose = vi.fn();

    render(
      <BulkExportScheduleDialog
        schedule={false}
        projectId="project"
        rowType="traces"
        filters={{ filters: [], attribute_keys: [] }}
        format="csv"
        initialFields={["trace_id", "gone"]}
        initialCompression="none"
        onApply={onApply}
        onClose={onClose}
      />,
    );

    await screen.findByLabelText("Trace Id");
    const applyBtn = screen.getByRole("button", { name: "Apply options" });
    expect(applyBtn).toBeEnabled();
    fireEvent.click(applyBtn);

    expect(onApply).toHaveBeenCalledWith(["trace_id"], "none");
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("disables Apply with a pick-again notice when every initial field is gone", async () => {
    get.mockResolvedValueOnce({ data: { fields: columns } });
    const onApply = vi.fn();
    const onClose = vi.fn();

    render(
      <BulkExportScheduleDialog
        schedule={false}
        projectId="project"
        rowType="traces"
        filters={{ filters: [], attribute_keys: [] }}
        format="csv"
        initialFields={["gone"]}
        initialCompression="none"
        onApply={onApply}
        onClose={onClose}
      />,
    );

    await screen.findByLabelText("Trace Id");
    expect(screen.getByRole("status")).toHaveTextContent(
      "The fields picked before are not in this view any more. Pick fields again.",
    );
    const applyBtn = screen.getByRole("button", { name: "Apply options" });
    expect(applyBtn).toBeDisabled();
    fireEvent.click(applyBtn);
    expect(onApply).not.toHaveBeenCalled();

    fireEvent.click(screen.getByLabelText("Trace Id"));
    expect(applyBtn).toBeEnabled();
    fireEvent.click(applyBtn);
    expect(onApply).toHaveBeenCalledWith(["trace_id"], "none");
  });
});
