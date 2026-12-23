import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

const mocks = vi.hoisted(() => ({
  navigate: vi.fn(),
  createHarnessAdaptation: vi.fn(),
  createHarnessHostedAgent: vi.fn(),
  agents: [
    {
      id: "agent-1",
      name: "Support Bot",
      platform: "vapi",
    },
  ],
  versions: [
    {
      id: "ver-1",
      version_name_display: "v1",
      status: "ready",
    },
  ],
}));

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return {
    ...actual,
    useNavigate: () => mocks.navigate,
  };
});

vi.mock("src/api/agents/connectedAgents", () => ({
  useConnectedAgents: () => ({
    data: { items: mocks.agents },
    isFetching: false,
    isPlaceholderData: false,
  }),
}));

vi.mock("src/api/agent-definition/agent-definition-version", () => ({
  useAgentDefinitionVersions: () => ({
    data: { pages: [{ results: mocks.versions }] },
    isLoading: false,
    hasNextPage: false,
    fetchNextPage: vi.fn(),
  }),
}));

vi.mock("src/api/harness/releases", () => ({
  createHarnessAdaptation: (...args) => mocks.createHarnessAdaptation(...args),
  createHarnessHostedAgent: (...args) => mocks.createHarnessHostedAgent(...args),
  useHarnessReleases: () => ({ data: [], isLoading: false, error: null }),
}));

vi.mock("src/components/ModalWrapper/ModalWrapper", () => ({
  default: ({ open, title, actionBtnTitle, onSubmit, children }) =>
    open ? (
      <div role="dialog" aria-label={title}>
        {children}
        <button type="button" onClick={onSubmit}>
          {actionBtnTitle}
        </button>
      </div>
    ) : null,
}));

const { HostedAgentDialog, UseReleaseDialog } = await import("../ReleaseGallery");

const RELEASE = {
  id: "rel-1",
  name: "Banking Support",
  suites: [{ id: "suite-1", name: "Core", scenario_count: 10 }],
};

describe("ReleaseGallery build dialogs double-click protection", () => {
  beforeEach(() => {
    mocks.navigate.mockReset();
    mocks.createHarnessAdaptation.mockReset();
    mocks.createHarnessHostedAgent.mockReset();
  });

  it("sends only one request when HostedAgentDialog submit is double-clicked in the same tick and allows retry after failure", async () => {
    let rejectFirst;
    mocks.createHarnessHostedAgent.mockImplementationOnce(
      () =>
        new Promise((_resolve, reject) => {
          rejectFirst = reject;
        }),
    );

    render(<HostedAgentDialog release={RELEASE} open onClose={vi.fn()} />);

    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Assist customers with account questions." },
    });

    const submitBtn = screen.getByRole("button", { name: "Create environment" });
    fireEvent.click(submitBtn);
    fireEvent.click(submitBtn);

    expect(mocks.createHarnessHostedAgent).toHaveBeenCalledTimes(1);

    rejectFirst(new Error("network timeout"));
    await waitFor(() => {
      expect(screen.getByRole("alert")).toBeInTheDocument();
    });

    mocks.createHarnessHostedAgent.mockResolvedValueOnce({ id: "job-2" });
    fireEvent.click(submitBtn);

    await waitFor(() => {
      expect(mocks.createHarnessHostedAgent).toHaveBeenCalledTimes(2);
    });
  });

  it("sends environment_id without suite_id, closes without navigating, and stays on the current page when attaching in place", async () => {
    const onClose = vi.fn();
    mocks.createHarnessHostedAgent.mockResolvedValueOnce({
      id: "env-design-1",
      agent_version_id: "ver-hosted-1",
    });

    render(
      <HostedAgentDialog
        release={RELEASE}
        environmentId="env-design-1"
        open
        onClose={onClose}
      />,
    );

    expect(screen.queryByLabelText("Scenario suite")).toBeNull();

    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Extract totals from every invoice." },
    });

    fireEvent.click(screen.getByRole("button", { name: "Attach agent" }));

    await waitFor(() => {
      expect(mocks.createHarnessHostedAgent).toHaveBeenCalledWith(
        expect.objectContaining({
          environment_id: "env-design-1",
          instructions: "Extract totals from every invoice.",
        }),
      );
    });
    const sentPayload = mocks.createHarnessHostedAgent.mock.calls[0][0];
    expect(sentPayload).not.toHaveProperty("suite_id");
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(mocks.navigate).not.toHaveBeenCalled();
  });

  it("sends only one request when UseReleaseDialog submit is double-clicked in the same tick", async () => {
    const user = userEvent.setup();
    mocks.createHarnessAdaptation.mockImplementation(() => new Promise(() => {}));

    render(<UseReleaseDialog release={RELEASE} open onClose={vi.fn()} />);

    await user.click(screen.getByLabelText("Agent"));
    await user.click(await screen.findByRole("option", { name: "Support Bot" }));
    await user.click(screen.getByLabelText("Agent version"));
    await user.click(await screen.findByRole("option", { name: "v1" }));

    const submitBtn = screen.getByRole("button", { name: "Adapt to my agent" });
    fireEvent.click(submitBtn);
    fireEvent.click(submitBtn);

    expect(mocks.createHarnessAdaptation).toHaveBeenCalledTimes(1);
  });
});
