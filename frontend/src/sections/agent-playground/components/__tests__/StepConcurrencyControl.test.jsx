import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { act } from "@testing-library/react";
import { render, screen, fireEvent } from "src/utils/test-utils";
import StepConcurrencyControl from "../StepConcurrencyControl";
import { useAgentPlaygroundStore } from "../../store";

const mockUpdateGraph = vi.fn();
let mockHookOptions;
let mockIsPending = false;
vi.mock("../../../../api/agent-playground/agent-playground", () => ({
  useUpdateGraph: (options) => {
    mockHookOptions = options;
    return { mutate: mockUpdateGraph, isPending: mockIsPending };
  },
}));

let mockCanEdit = true;
vi.mock("../../hooks/useCanEditAgent", () => ({
  default: () => ({ canEditAgent: mockCanEdit, isReadOnly: !mockCanEdit }),
}));

const mockEnqueueSnackbar = vi.fn();
vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => mockEnqueueSnackbar(...args),
}));

const field = () => screen.getByLabelText("Max parallel steps");
const enter = (value) => {
  fireEvent.change(field(), { target: { value } });
  fireEvent.blur(field());
};
const badRequest = (message) => ({
  statusCode: 400,
  code: "max_value",
  message,
  result: message,
  details: { max_concurrent_nodes: [message] },
});

describe("StepConcurrencyControl", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockCanEdit = true;
    mockIsPending = false;
    useAgentPlaygroundStore.getState().reset();
    useAgentPlaygroundStore.setState({
      currentAgent: { id: "g1", name: "Agent", max_concurrent_nodes: 10 },
    });
  });

  it("shows the saved value", () => {
    render(<StepConcurrencyControl />);
    expect(field()).toHaveValue(10);
  });

  it("renders nothing until the agent's value has loaded", () => {
    useAgentPlaygroundStore.setState({ currentAgent: { id: "g1" } });
    render(<StepConcurrencyControl />);
    expect(screen.queryByLabelText("Max parallel steps")).toBeNull();
  });

  it("handles its own errors instead of the global toast", () => {
    render(<StepConcurrencyControl />);
    expect(mockHookOptions.meta).toEqual({ errorHandled: true });
  });

  it("saves a new value with a graph PATCH on blur", () => {
    render(<StepConcurrencyControl />);
    enter("3");
    expect(mockUpdateGraph).toHaveBeenCalledWith({
      id: "g1",
      max_concurrent_nodes: 3,
    });
  });

  it("saves on Enter", () => {
    render(<StepConcurrencyControl />);
    fireEvent.change(field(), { target: { value: "5" } });
    fireEvent.keyDown(field(), { key: "Enter" });
    expect(mockUpdateGraph).toHaveBeenCalledWith({
      id: "g1",
      max_concurrent_nodes: 5,
    });
  });

  it("does not save an unchanged value", () => {
    render(<StepConcurrencyControl />);
    fireEvent.blur(field());
    expect(mockUpdateGraph).not.toHaveBeenCalled();
  });

  it("Escape discards the typed value and the blur after it does not save", () => {
    render(<StepConcurrencyControl />);
    fireEvent.change(field(), { target: { value: "5" } });
    fireEvent.keyDown(field(), { key: "Escape" });
    fireEvent.blur(field());
    expect(mockUpdateGraph).not.toHaveBeenCalled();
    expect(field()).toHaveValue(10);
  });

  it.each(["", "2.5"])("refuses %j without saving", (value) => {
    render(<StepConcurrencyControl />);
    enter(value);
    expect(mockUpdateGraph).not.toHaveBeenCalled();
    expect(screen.getByText("Enter a whole number.")).toBeInTheDocument();
  });

  it("shows the server's 400 inline", () => {
    render(<StepConcurrencyControl />);
    enter("51");
    const message = "Ensure this value is less than or equal to 50.";
    act(() => mockHookOptions.onError(badRequest(message)));
    expect(screen.getByText(message)).toBeInTheDocument();
    expect(mockEnqueueSnackbar).not.toHaveBeenCalled();
  });

  it("follows the store when the hook rolls the value back", () => {
    render(<StepConcurrencyControl />);
    enter("51");
    act(() =>
      useAgentPlaygroundStore.setState({
        currentAgent: { id: "g1", name: "Agent", max_concurrent_nodes: 51 },
      }),
    );
    act(() =>
      useAgentPlaygroundStore.setState({
        currentAgent: { id: "g1", name: "Agent", max_concurrent_nodes: 10 },
      }),
    );
    expect(field()).toHaveValue(10);
  });

  it("reports a failure as a toast once it has unmounted", () => {
    const { unmount } = render(<StepConcurrencyControl />);
    enter("51");
    unmount();
    const message = "Ensure this value is less than or equal to 50.";
    mockHookOptions.onError(badRequest(message));
    expect(mockEnqueueSnackbar).toHaveBeenCalledWith(message, {
      variant: "error",
    });
  });

  it("falls back to plain words when the error has no safe message", () => {
    render(<StepConcurrencyControl />);
    enter("4");
    act(() => mockHookOptions.onError({ statusCode: 500 }));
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
