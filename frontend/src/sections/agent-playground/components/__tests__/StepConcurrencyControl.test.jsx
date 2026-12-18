import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { act } from "@testing-library/react";
import { render, screen, fireEvent } from "src/utils/test-utils";
import StepConcurrencyControl from "../StepConcurrencyControl";
import AgentSettingsButton from "../AgentSettingsButton";
import { useAgentPlaygroundStore } from "../../store";

const mockUpdateGraph = vi.fn();
const mockUseUpdateGraph = vi.fn();
let mockIsPending = false;
vi.mock("../../../../api/agent-playground/agent-playground", () => ({
  useUpdateGraph: (options) => {
    mockUseUpdateGraph(options);
    return { mutate: mockUpdateGraph, isPending: mockIsPending };
  },
}));

let mockCanEdit = true;
vi.mock("../../hooks/useCanEditAgent", () => ({
  default: () => ({ canEditAgent: mockCanEdit, isReadOnly: !mockCanEdit }),
}));

const agent = { id: "g1", name: "Agent", max_concurrent_nodes: 10 };
const field = () => screen.getByLabelText("Max parallel steps");
const enter = (value) => {
  fireEvent.change(field(), { target: { value } });
  fireEvent.blur(field());
};

describe("StepConcurrencyControl", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockCanEdit = true;
    mockIsPending = false;
    useAgentPlaygroundStore.getState().reset();
    useAgentPlaygroundStore.setState({ currentAgent: { ...agent } });
  });

  it("shows the saved value", () => {
    render(<StepConcurrencyControl />);
    expect(field()).toHaveValue(10);
  });

  it("shows the default when the agent has no value", () => {
    useAgentPlaygroundStore.setState({ currentAgent: { id: "g1" } });
    render(<StepConcurrencyControl />);
    expect(field()).toHaveValue(10);
  });

  it("handles its own errors instead of the global toast", () => {
    render(<StepConcurrencyControl />);
    expect(mockUseUpdateGraph).toHaveBeenCalledWith({
      meta: { errorHandled: true },
    });
  });

  it("saves a new value with a graph PATCH and updates the agent", () => {
    const onBusyChange = vi.fn();
    render(<StepConcurrencyControl onBusyChange={onBusyChange} />);
    enter("3");
    expect(mockUpdateGraph).toHaveBeenCalledWith(
      { id: "g1", max_concurrent_nodes: 3 },
      expect.any(Object),
    );
    expect(
      useAgentPlaygroundStore.getState().currentAgent.max_concurrent_nodes,
    ).toBe(3);
    expect(onBusyChange).toHaveBeenCalledWith(true);
    mockUpdateGraph.mock.calls[0][1].onSettled();
    expect(onBusyChange).toHaveBeenLastCalledWith(false);
  });

  it("saves on Enter", () => {
    render(<StepConcurrencyControl />);
    fireEvent.change(field(), { target: { value: "5" } });
    fireEvent.keyDown(field(), { key: "Enter" });
    expect(mockUpdateGraph).toHaveBeenCalledWith(
      { id: "g1", max_concurrent_nodes: 5 },
      expect.any(Object),
    );
  });

  it("does not save an unchanged value", () => {
    render(<StepConcurrencyControl />);
    fireEvent.blur(field());
    expect(mockUpdateGraph).not.toHaveBeenCalled();
  });

  it.each(["", "2.5"])("refuses %j without saving", (value) => {
    render(<StepConcurrencyControl />);
    enter(value);
    expect(mockUpdateGraph).not.toHaveBeenCalled();
    expect(screen.getByText("Enter a whole number.")).toBeInTheDocument();
  });

  it("shows the server's 400 inline and rolls back", () => {
    render(<StepConcurrencyControl />);
    enter("51");
    expect(mockUpdateGraph).toHaveBeenCalledWith(
      { id: "g1", max_concurrent_nodes: 51 },
      expect.any(Object),
    );
    // Another field changed while the request was in flight.
    useAgentPlaygroundStore.setState({
      currentAgent: {
        ...useAgentPlaygroundStore.getState().currentAgent,
        name: "Renamed",
      },
    });
    const message = "Ensure this value is less than or equal to 50.";
    const { onError } = mockUpdateGraph.mock.calls[0][1];
    // The axios interceptor rejects with the response body plus statusCode.
    act(() =>
      onError({
        statusCode: 400,
        code: "max_value",
        message,
        result: message,
        details: { max_concurrent_nodes: [message] },
      }),
    );
    expect(screen.getByText(message)).toBeInTheDocument();
    expect(field()).toHaveValue(10);
    expect(useAgentPlaygroundStore.getState().currentAgent).toMatchObject({
      max_concurrent_nodes: 10,
      name: "Renamed",
    });
  });

  it("falls back to plain words when the error has no safe message", () => {
    render(<StepConcurrencyControl />);
    enter("4");
    act(() => mockUpdateGraph.mock.calls[0][1].onError({ statusCode: 500 }));
    expect(screen.getByText("Couldn't save the setting.")).toBeInTheDocument();
  });

  it("is disabled for read-only members", () => {
    mockCanEdit = false;
    render(<StepConcurrencyControl />);
    expect(field()).toBeDisabled();
  });

  it("is disabled while a save is pending", () => {
    mockIsPending = true;
    render(<StepConcurrencyControl />);
    expect(field()).toBeDisabled();
  });
});

describe("AgentSettingsButton", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockCanEdit = true;
    mockIsPending = false;
    useAgentPlaygroundStore.getState().reset();
    useAgentPlaygroundStore.setState({ currentAgent: { ...agent } });
  });

  it("opens the settings with the parallel steps field", () => {
    render(<AgentSettingsButton />);
    fireEvent.click(screen.getByLabelText("Agent settings"));
    expect(screen.getByText("Agent settings")).toBeInTheDocument();
    expect(field()).toHaveValue(10);
  });

  it("stays open while a save is in flight", () => {
    render(<AgentSettingsButton />);
    fireEvent.click(screen.getByLabelText("Agent settings"));
    enter("3");
    fireEvent.keyDown(field(), { key: "Escape" });
    expect(field()).toBeInTheDocument();
  });
});
