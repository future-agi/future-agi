import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { act } from "@testing-library/react";
import {
  render,
  screen,
  fireEvent,
  waitFor,
  waitForElementToBeRemoved,
} from "src/utils/test-utils";
import AgentSettingsButton from "../AgentSettingsButton";
import { useAgentPlaygroundStore } from "../../store";

// The real useUpdateGraph runs here; only the HTTP call is mocked.
const mockPatch = vi.fn();
vi.mock("src/utils/axios", () => ({
  default: { patch: (...args) => mockPatch(...args) },
  endpoints: { agentPlayground: { updateGraph: (id) => `/graphs/${id}/` } },
}));

vi.mock("../../hooks/useCanEditAgent", () => ({
  default: () => ({ canEditAgent: true, isReadOnly: false }),
}));

const mockEnqueueSnackbar = vi.fn();
vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => mockEnqueueSnackbar(...args),
}));

const field = () => screen.getByLabelText("Max parallel steps");
const open = () => fireEvent.click(screen.getByLabelText("Agent settings"));
const stored = () =>
  useAgentPlaygroundStore.getState().currentAgent.max_concurrent_nodes;

describe("AgentSettingsButton", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useAgentPlaygroundStore.getState().reset();
    useAgentPlaygroundStore.setState({
      currentAgent: { id: "g1", name: "Agent", max_concurrent_nodes: 10 },
    });
  });

  it("opens the settings with the parallel steps field", () => {
    render(<AgentSettingsButton />);
    open();
    expect(screen.getByText("Agent settings")).toBeInTheDocument();
    expect(field()).toHaveValue(10);
  });

  it("Escape closes without saving", async () => {
    render(<AgentSettingsButton />);
    open();
    fireEvent.change(field(), { target: { value: "5" } });
    fireEvent.keyDown(field(), { key: "Escape" });
    await waitForElementToBeRemoved(() =>
      screen.queryByLabelText("Max parallel steps"),
    );
    expect(mockPatch).not.toHaveBeenCalled();
    expect(stored()).toBe(10);
  });

  it("closes on the first click outside", async () => {
    render(<AgentSettingsButton />);
    open();
    fireEvent.click(document.querySelector(".MuiBackdrop-root"));
    await waitForElementToBeRemoved(() =>
      screen.queryByLabelText("Max parallel steps"),
    );
  });

  it("rolls back a refused save that ends after the popover closed, and still closes when reopened", async () => {
    let reject;
    mockPatch.mockReturnValue(
      new Promise((_, rej) => {
        reject = rej;
      }),
    );
    render(<AgentSettingsButton />);
    open();
    fireEvent.change(field(), { target: { value: "51" } });
    fireEvent.keyDown(field(), { key: "Enter" });
    await waitFor(() => expect(stored()).toBe(51));

    // The field is disabled while saving; Escape still closes the popover.
    fireEvent.keyDown(screen.getByText("Agent settings"), { key: "Escape" });
    await waitForElementToBeRemoved(() =>
      screen.queryByLabelText("Max parallel steps"),
    );

    const message = "Ensure this value is less than or equal to 50.";
    await act(async () =>
      reject({ statusCode: 400, message, result: message }),
    );

    await waitFor(() => expect(stored()).toBe(10));
    expect(mockEnqueueSnackbar).toHaveBeenCalledWith(message, {
      variant: "error",
    });
    expect(mockPatch).toHaveBeenCalledTimes(1);

    open();
    expect(field()).toHaveValue(10);
    fireEvent.keyDown(field(), { key: "Escape" });
    await waitForElementToBeRemoved(() =>
      screen.queryByLabelText("Max parallel steps"),
    );
  });
});
