import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import LinkTracingProjectPanel, {
  TracingAgentSummary,
} from "../LinkTracingProjectPanel";

const mockLink = vi.hoisted(() => ({ mutate: vi.fn(), isPending: false }));

vi.mock("src/api/agents/agentDetail", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useLinkObserveProject: () => mockLink,
}));

vi.mock("src/api/project/observe-project-list", () => ({
  fetchAllObserveProjects: () => Promise.resolve([]),
}));

const enqueueSnackbar = vi.fn();
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useSnackbar: () => ({ enqueueSnackbar }),
}));

const LINKED: TracingAgentSummary = {
  id: "a-1",
  name: "Refund bot",
  agentKind: "source",
  source: "github",
  observeProject: { id: "p-1", name: "refund-bot" },
};

const renderPanel = (
  agent: TracingAgentSummary,
  onClose = vi.fn(),
  mode: "link" | "setup" = "link",
) => {
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <LinkTracingProjectPanel
        agent={agent}
        mode={mode}
        canEdit
        onModeChange={vi.fn()}
        onClose={onClose}
      />
    </QueryClientProvider>,
  );
  return onClose;
};

const noneOption = () => screen.getByRole("radio", { name: /^None/ });
const unlinkButton = () =>
  screen.getByRole("button", { name: "Unlink project" });

beforeEach(() => {
  mockLink.mutate = vi.fn();
  enqueueSnackbar.mockReset();
});

describe("LinkTracingProjectPanel None", () => {
  it("unlinks the tracing project through the edit endpoint", () => {
    const onClose = renderPanel(LINKED);

    fireEvent.click(noneOption());
    fireEvent.click(unlinkButton());

    expect(mockLink.mutate).toHaveBeenCalledWith(
      { projectId: null },
      expect.any(Object),
    );
    act(() => mockLink.mutate.mock.calls[0][1].onSuccess());
    expect(enqueueSnackbar).toHaveBeenCalledWith("Tracing project unlinked", {
      variant: "success",
    });
    expect(onClose).toHaveBeenCalled();
  });

  it("shows why the unlink was refused", () => {
    renderPanel(LINKED);

    fireEvent.click(noneOption());
    fireEvent.click(unlinkButton());
    act(() =>
      mockLink.mutate.mock.calls[0][1].onError({
        message:
          "Turn off observability before unlinking this agent's tracing project.",
      }),
    );

    expect(
      screen.getByText(
        "Turn off observability before unlinking this agent's tracing project.",
      ),
    ).toBeInTheDocument();
  });

  it("can't unlink a hosted agent while observability pulls its calls", () => {
    renderPanel({
      ...LINKED,
      source: "vapi",
      provider: "vapi",
      observabilityEnabled: true,
    });

    expect(noneOption()).toBeDisabled();
    expect(
      screen.getByText(
        "Turn off observability first. It pulls calls into this project.",
      ),
    ).toBeInTheDocument();
  });

  it("offers None only when a project is linked", () => {
    renderPanel({ ...LINKED, observeProject: null });

    expect(screen.queryByRole("radio", { name: /^None/ })).toBeNull();
  });

  it("disables Change project in setup mode for environment-managed agents", () => {
    renderPanel({ ...LINKED, managedByEnvironment: true }, vi.fn(), "setup");

    expect(
      screen.getByRole("button", { name: "Change project" }),
    ).toBeDisabled();
  });
});
