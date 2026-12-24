// A click on a label's row opens the label. A Viewer reads it there: the
// server refuses the save, so the fields and Save are off, with the reason.
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import AnnotationLabelsView from "../view/annotation-labels-view";

const REASON =
  "Viewers can't create or edit annotation labels. Ask a workspace admin for Member access.";
const update = vi.hoisted(() => vi.fn());

// A row of AnnotationsLabelsSerializer (GET /model-hub/annotations-labels/).
const LABEL = {
  id: "11111111-1111-4111-8111-111111111111",
  name: "Tone",
  type: "categorical",
  description: "How the reply sounds",
  settings: {
    rule_prompt: "",
    multi_choice: false,
    options: [{ label: "Kind" }, { label: "Curt" }],
    auto_annotate: false,
    strategy: null,
  },
  allow_notes: true,
  created_at: "2026-01-01T00:00:00Z",
  annotation_count: 2,
};

vi.mock("src/api/annotation-labels/annotation-labels", () => ({
  useAnnotationLabelsList: () => ({
    data: { results: [LABEL], count: 1 },
    isLoading: false,
  }),
  useRestoreAnnotationLabel: () => ({ mutate: vi.fn() }),
  useCreateAnnotationLabel: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateAnnotationLabel: () => ({ mutate: update, isPending: false }),
}));
vi.mock("../archive-label-dialog", () => ({ default: () => null }));
vi.mock("../../view/annotations-tabs", () => ({ default: () => null }));

function RowGrid({ rowData, onCellClicked }) {
  return rowData.map((row) => (
    <button
      key={row.id}
      type="button"
      onClick={() =>
        onCellClicked({ data: row, column: { getColId: () => "name" } })
      }
    >
      {`Row ${row.name}`}
    </button>
  ));
}
RowGrid.propTypes = {
  rowData: PropTypes.array,
  onCellClicked: PropTypes.func,
};
vi.mock("src/components/ag-grid/AgGridReact", () => ({ AgGridReact: RowGrid }));

const openRow = async (role) => {
  const user = userEvent.setup();
  render(
    <AuthContext.Provider value={{ authenticated: true, role }}>
      <AnnotationLabelsView />
    </AuthContext.Provider>,
  );
  await user.click(screen.getByRole("button", { name: "Row Tone" }));
  return user;
};

describe("opening a label from its row", () => {
  beforeEach(() => update.mockReset());

  it.each(["workspace_viewer", "Viewer"])(
    "lets %s read the label and change nothing",
    async (role) => {
      await openRow(role);
      expect(screen.getByText("View Label")).toBeInTheDocument();
      expect(screen.getByLabelText(/^Name/)).toHaveValue("Tone");
      expect(screen.getByLabelText(/^Name/)).toBeDisabled();
      expect(screen.getByLabelText("Description")).toBeDisabled();
      expect(screen.getByDisplayValue("Kind")).toBeDisabled();
      expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
      expect(screen.getAllByLabelText(REASON).length).toBeGreaterThan(0);
      expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
    },
  );

  // Undefined: the role has not loaded yet.
  it.each(["workspace_member", "Member", undefined])(
    "lets %s edit and save it",
    async (role) => {
      const user = await openRow(role);
      expect(screen.getByText("Edit Label")).toBeInTheDocument();
      expect(screen.queryByLabelText(REASON)).toBeNull();
      await user.type(screen.getByLabelText(/^Name/), "!");
      await user.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() => expect(update).toHaveBeenCalledTimes(1));
      expect(update.mock.calls[0][0]).toMatchObject({
        id: LABEL.id,
        name: "Tone!",
      });
    },
  );
});
