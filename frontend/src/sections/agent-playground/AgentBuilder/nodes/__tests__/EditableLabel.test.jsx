import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { enqueueSnackbar } from "notistack";
import EditableLabel from "../EditableLabel";
import { useAgentPlaygroundStore } from "../../../store";

// ---- Mocks ----
const mockEnsureDraft = vi.fn();
vi.mock("../../saveDraftContext", () => ({
  useSaveDraftContext: () => ({ ensureDraft: mockEnsureDraft }),
}));

const mockMutateAsync = vi.fn();
vi.mock("src/api/agent-playground/agent-playground", () => ({
  useUpdatePort: () => ({ mutateAsync: mockMutateAsync }),
}));

vi.mock("@tanstack/react-query", () => ({
  useQueryClient: () => ({ invalidateQueries: vi.fn() }),
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/components/tooltip/CustomTooltip", () => ({
  default: ({ children }) => <>{children}</>,
}));

// ---- Helpers ----
const theme = createTheme();
const mockRenameOutputPort = vi.fn();

function renderLabel(props = {}) {
  const defaultProps = {
    nodeId: "node-1",
    portId: "port-1",
    label: "response",
    sx: {},
    ...props,
  };
  return render(
    <ThemeProvider theme={theme}>
      <EditableLabel {...defaultProps} />
    </ThemeProvider>,
  );
}

function startEditing() {
  fireEvent.click(screen.getByText("response"));
  return screen.getByRole("textbox");
}

// ---- Tests ----
describe("EditableLabel", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useAgentPlaygroundStore.getState().reset();
    useAgentPlaygroundStore.setState({
      renameOutputPort: mockRenameOutputPort,
      currentAgent: { id: "graph-1", version_id: "version-1", is_draft: true },
    });
    mockEnsureDraft.mockResolvedValue(true);
    mockMutateAsync.mockResolvedValue({});
  });

  it("strips braces as well as [ ] and . while typing", () => {
    renderLabel();
    const input = startEditing();

    fireEvent.change(input, { target: { value: "out{put}" } });
    expect(input).toHaveValue("output");

    fireEvent.change(input, { target: { value: "a[b].c{d}" } });
    expect(input).toHaveValue("abcd");
  });

  it("lists every reserved character in the error caption", () => {
    renderLabel();
    const input = startEditing();

    fireEvent.change(input, { target: { value: "out{put" } });

    const caption = screen.getByText(/are not allowed/);
    expect(caption.textContent).toBe("Characters [ ] { } . are not allowed");
  });

  it("does not show the caption for a name without reserved characters", () => {
    renderLabel();
    const input = startEditing();

    fireEvent.change(input, { target: { value: "output_text" } });

    expect(screen.queryByText(/are not allowed/)).not.toBeInTheDocument();
  });

  it("sends the name without braces to the server", async () => {
    renderLabel();
    const input = startEditing();

    fireEvent.change(input, { target: { value: "{output}" } });
    fireEvent.keyDown(input, { key: "Enter" });

    expect(mockRenameOutputPort).toHaveBeenCalledWith("node-1", "output");
    await waitFor(() =>
      expect(mockMutateAsync).toHaveBeenCalledWith({
        graphId: "graph-1",
        versionId: "version-1",
        portId: "port-1",
        data: { display_name: "output" },
      }),
    );
  });

  it("shows the server's reason and rolls back when the rename is rejected", async () => {
    mockMutateAsync.mockRejectedValue({
      status: false,
      result: "A port with this display_name already exists on this node.",
      message: "A port with this display_name already exists on this node.",
      statusCode: 400,
    });
    renderLabel();
    const input = startEditing();

    fireEvent.change(input, { target: { value: "taken" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "A port with this display_name already exists on this node.",
        { variant: "error" },
      ),
    );
    expect(mockRenameOutputPort).toHaveBeenNthCalledWith(1, "node-1", "taken");
    expect(mockRenameOutputPort).toHaveBeenLastCalledWith("node-1", "response");
  });

  it("falls back to a generic message for a server error", async () => {
    mockMutateAsync.mockRejectedValue({
      status: false,
      result: "Failed to update port.",
      statusCode: 500,
    });
    renderLabel();
    const input = startEditing();

    fireEvent.change(input, { target: { value: "renamed" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith("Failed to rename port", {
        variant: "error",
      }),
    );
    expect(mockRenameOutputPort).toHaveBeenLastCalledWith("node-1", "response");
  });
});
