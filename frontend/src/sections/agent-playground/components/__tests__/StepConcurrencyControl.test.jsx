import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, render, screen, fireEvent } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import StepConcurrencyControl from "../StepConcurrencyControl";
import { useAgentPlaygroundStore, useWorkflowRunStore } from "../../store";
import {
  MAX_CONCURRENT_NODES_ERROR,
  MAX_CONCURRENT_NODES_SAVE_FAILED,
  MAX_CONCURRENT_NODES_TOO_LARGE_ERROR,
} from "../../utils/constants";

const mockUpdateGraph = vi.fn();
vi.mock("../../../../api/agent-playground/agent-playground", () => ({
  useUpdateGraph: () => ({ mutate: mockUpdateGraph }),
}));

vi.mock("../../hooks/useCanEditAgent", () => ({
  default: () => ({ canEditAgent: true, isReadOnly: false }),
}));

vi.mock("src/components/tooltip/CustomTooltip", () => ({
  default: ({ children }) => children,
}));

const mockEnqueueSnackbar = vi.fn();
vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: (...args) => mockEnqueueSnackbar(...args),
}));

const theme = createTheme();
function renderControl() {
  return render(
    <ThemeProvider theme={theme}>
      <StepConcurrencyControl />
    </ThemeProvider>,
  );
}

describe("StepConcurrencyControl", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useAgentPlaygroundStore.getState().reset();
    useWorkflowRunStore.getState().reset();
    useAgentPlaygroundStore.setState({
      currentAgent: { id: "g1", name: "Agent", max_concurrent_nodes: 10 },
    });
  });

  it("renders the stored concurrency value", () => {
    renderControl();
    expect(screen.getByLabelText("Concurrent steps")).toHaveValue(10);
  });

  it("persists a valid value on blur", () => {
    renderControl();
    const input = screen.getByLabelText("Concurrent steps");
    fireEvent.change(input, { target: { value: "3" } });
    fireEvent.blur(input);

    expect(mockUpdateGraph).toHaveBeenCalledWith(
      { id: "g1", max_concurrent_nodes: 3 },
      expect.any(Object),
    );
    expect(
      useAgentPlaygroundStore.getState().currentAgent.max_concurrent_nodes,
    ).toBe(3);
  });

  it("refuses zero and restores the previous value", () => {
    renderControl();
    const input = screen.getByLabelText("Concurrent steps");
    fireEvent.change(input, { target: { value: "0" } });
    fireEvent.blur(input);

    expect(mockUpdateGraph).not.toHaveBeenCalled();
    expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
      MAX_CONCURRENT_NODES_ERROR,
      {
        variant: "error",
      },
    );
    expect(input).toHaveValue(10);
  });

  it("refuses a negative value", () => {
    renderControl();
    const input = screen.getByLabelText("Concurrent steps");
    fireEvent.change(input, { target: { value: "-2" } });
    fireEvent.blur(input);

    expect(mockUpdateGraph).not.toHaveBeenCalled();
    expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
      MAX_CONCURRENT_NODES_ERROR,
      {
        variant: "error",
      },
    );
  });

  it("refuses a value too large to store", () => {
    renderControl();
    const input = screen.getByLabelText("Concurrent steps");
    fireEvent.change(input, { target: { value: "2147483648" } });
    fireEvent.blur(input);

    expect(mockUpdateGraph).not.toHaveBeenCalled();
    expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
      MAX_CONCURRENT_NODES_TOO_LARGE_ERROR,
      { variant: "error" },
    );
    expect(input).toHaveValue(10);
  });

  it("shows the server's message and restores the value when saving fails", () => {
    renderControl();
    const input = screen.getByLabelText("Concurrent steps");
    fireEvent.change(input, { target: { value: "4" } });
    fireEvent.blur(input);

    const { onError } = mockUpdateGraph.mock.calls[0][1];
    act(() => {
      // src/utils/axios.js rejects with the response body plus statusCode.
      onError({
        statusCode: 403,
        message: "You do not have permission to edit this agent.",
      });
    });

    expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
      "You do not have permission to edit this agent.",
      { variant: "error" },
    );
    expect(input).toHaveValue(10);
    expect(
      useAgentPlaygroundStore.getState().currentAgent.max_concurrent_nodes,
    ).toBe(10);
  });

  it("keeps a rename made while the failing save was in flight", () => {
    renderControl();
    const input = screen.getByLabelText("Concurrent steps");
    fireEvent.change(input, { target: { value: "4" } });
    fireEvent.blur(input);

    act(() => {
      const store = useAgentPlaygroundStore.getState();
      store.setCurrentAgent({ ...store.currentAgent, name: "Renamed" });
    });
    act(() => mockUpdateGraph.mock.calls[0][1].onError(new Error("failed")));

    expect(useAgentPlaygroundStore.getState().currentAgent).toEqual({
      id: "g1",
      name: "Renamed",
      max_concurrent_nodes: 10,
    });
  });

  it("leaves another agent alone when a save fails late", () => {
    renderControl();
    const input = screen.getByLabelText("Concurrent steps");
    fireEvent.change(input, { target: { value: "4" } });
    fireEvent.blur(input);

    const otherAgent = { id: "g2", name: "Other", max_concurrent_nodes: 7 };
    act(() => {
      useAgentPlaygroundStore.getState().setCurrentAgent(otherAgent);
    });
    act(() => mockUpdateGraph.mock.calls[0][1].onError(new Error("failed")));

    expect(useAgentPlaygroundStore.getState().currentAgent).toEqual(otherAgent);
    expect(input).toHaveValue(7);
  });

  it("shows a generic save failure when the server did not answer", () => {
    renderControl();
    const input = screen.getByLabelText("Concurrent steps");
    fireEvent.change(input, { target: { value: "4" } });
    fireEvent.blur(input);

    const { onError } = mockUpdateGraph.mock.calls[0][1];
    act(() => {
      onError({ message: "Network Error", transportCode: "ERR_NETWORK" });
    });

    expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
      MAX_CONCURRENT_NODES_SAVE_FAILED,
      { variant: "error" },
    );
    expect(input).toHaveValue(10);
  });

  it("does not persist when the value is unchanged", () => {
    renderControl();
    const input = screen.getByLabelText("Concurrent steps");
    fireEvent.blur(input);
    expect(mockUpdateGraph).not.toHaveBeenCalled();
  });
});
