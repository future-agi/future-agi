import PropTypes from "prop-types";
import { describe, it, expect, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import QueueItemsTable from "../queue-items-table";

// Capture the column definitions so the Preview cell renderer can be
// rendered on its own, without a real grid.
let capturedProps = {};

function MockAgGridReact({ rowData, columnDefs, defaultColDef, ...rest }) {
  capturedProps = { rowData, columnDefs, defaultColDef, ...rest };
  return <div data-testid="ag-grid" />;
}

MockAgGridReact.propTypes = {
  rowData: PropTypes.array,
  columnDefs: PropTypes.array,
  defaultColDef: PropTypes.object,
};

vi.mock("ag-grid-react", () => ({
  AgGridReact: MockAgGridReact,
}));

vi.mock("src/hooks/use-ag-theme", () => ({
  useAgThemeWith: () => () => ({}),
}));

vi.mock("src/styles/clean-data-table.css", () => ({}));

vi.mock("src/utils/format-time", () => ({
  fToNow: () => "2 days ago",
}));

vi.mock("../annotation-queue-table", () => ({
  getInitials: (name) => (name || "?").slice(0, 2).toUpperCase(),
}));

vi.mock("../constants", () => ({
  isQueueAnnotatorRole: () => false,
}));

function renderPreviewCell(sourcePreview) {
  const table = render(
    <QueueItemsTable data={[]} annotators={[]} selectedIds={new Set()} />,
  );
  const PreviewCell = capturedProps.columnDefs.find(
    (col) => col.field === "preview",
  ).cellRenderer;
  table.unmount();
  return render(
    <PreviewCell data={{ id: "item-1", source_preview: sourcePreview }} />,
  );
}

// A trace queue item from an items_v1 root whose input could not be rebuilt
// carries `content_unavailable` in its live preview payload.
describe("QueueItemsTable preview content_unavailable marker", () => {
  it("unit: marks a trace input_preview that is only the stored preview", () => {
    renderPreviewCell({
      type: "trace",
      name: "",
      input_preview: "What is the refund pol",
      content_unavailable: ["input"],
    });
    expect(screen.getByText("What is the refund pol")).toBeInTheDocument();
    expect(screen.getByTestId("content-unavailable-chip")).toHaveAttribute(
      "aria-label",
      "Full content unavailable — preview shown",
    );
  });

  it("unit: shows no marker when the trace name is shown instead", () => {
    renderPreviewCell({
      type: "trace",
      name: "refund-agent",
      input_preview: "What is the refund pol",
      content_unavailable: ["input"],
    });
    expect(screen.getByText("refund-agent")).toBeInTheDocument();
    expect(
      screen.queryByTestId("content-unavailable-chip"),
    ).not.toBeInTheDocument();
  });

  it("unit: shows no marker for an inline trace with its full input", () => {
    renderPreviewCell({
      type: "trace",
      name: "",
      input_preview: "What is the refund policy?",
    });
    expect(screen.getByText("What is the refund policy?")).toBeInTheDocument();
    expect(
      screen.queryByTestId("content-unavailable-chip"),
    ).not.toBeInTheDocument();
  });
});
