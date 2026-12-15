import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import SkillAgentsTab from "./SkillAgentsTab";

const mocks = vi.hoisted(() => ({
  connectedAgents: vi.fn(),
  post: vi.fn(),
  snackbar: vi.fn(),
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: (...args: unknown[]) => mocks.snackbar(...args),
}));

vi.mock("src/auth/hooks", async () => {
  const { ROLES } = await import("src/utils/rolePermissionMapping");
  return { useAuthContext: () => ({ role: ROLES.OWNER }) };
});

vi.mock("src/api/agents/connectedAgents", () => ({
  useConnectedAgents: (...args: unknown[]) => mocks.connectedAgents(...args),
}));

vi.mock("src/utils/axios", () => ({
  default: { post: (...args: unknown[]) => mocks.post(...args) },
  endpoints: {
    agentDefinitions: {
      changeVersion: (id: string) =>
        `/simulate/agent-definitions/${id}/versions/change/`,
    },
  },
}));

function renderAgentsTab(skillOverrides: Record<string, unknown> = {}) {
  const client = new QueryClient();
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <SkillAgentsTab
          skill={{
            id: "skill-1",
            name: "refund-policy",
            latestVersion: 2,
            latest: { id: "sv-2", number: 2 },
            labels: [{ name: "production", version: 1, versionId: "sv-1" }],
            agents: [
              {
                agentId: "agent-code",
                agentName: "support-agent",
                agentVersionId: "av-2",
                agentVersionNumber: 2,
                source: "github",
                observeProject: { id: "proj-1", name: "Support Prod" },
                selector: { label: "production" },
                selectorKind: "label",
                label: "production",
                resolvedVersionId: "sv-1",
                resolvedVersionNumber: 1,
                display: "Follows production · v1",
                attachedAt: "2026-12-04T00:00:00Z",
              },
            ],
            ...skillOverrides,
          }}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("SkillAgentsTab", () => {
  beforeEach(() => {
    cleanup();
    vi.clearAllMocks();
    mocks.connectedAgents.mockReturnValue({
      isPending: false,
      data: {
        items: [
          {
            id: "agent-code",
            name: "support-agent",
            source: "github",
            agentKind: "source",
          },
          {
            id: "agent-upload",
            name: "triage-bot",
            source: "archive",
            agentKind: "source",
          },
          {
            id: "agent-hosted",
            name: "voice-vapi",
            source: "vapi",
            provider: "vapi",
          },
        ],
      },
    });
    mocks.post.mockResolvedValue({
      data: { created: true, version: { id: "av-3", version_number: 3 } },
    });
  });

  it("shows attached agents and marks hosted agents as Unsupported in the picker", async () => {
    renderAgentsTab();
    expect(screen.getByText("support-agent")).toBeInTheDocument();
    expect(
      screen.getAllByText("Follows production · v1").length,
    ).toBeGreaterThanOrEqual(1);
    expect(
      screen.getByText("Tracing project: Support Prod"),
    ).toBeInTheDocument();

    const agentSelect = screen.getByLabelText("Agent");
    fireEvent.mouseDown(agentSelect);

    const hostedOption = await screen.findByRole("option", {
      name: "voice-vapi · Unsupported",
    });
    expect(hostedOption).toHaveAttribute("aria-disabled", "true");

    const uploadOption = screen.getByRole("option", { name: "triage-bot" });
    fireEvent.click(uploadOption);

    fireEvent.click(screen.getByRole("button", { name: "Attach" }));
    await waitFor(() =>
      expect(mocks.post).toHaveBeenCalledWith(
        "/simulate/agent-definitions/agent-upload/versions/change/",
        {
          kind: "skills",
          attach: [{ skill_id: "skill-1", selector: { label: "production" } }],
        },
      ),
    );
  });

  it("detaches an agent after confirmation", async () => {
    renderAgentsTab();
    fireEvent.click(screen.getByRole("button", { name: "Detach" }));
    expect(
      await screen.findByText("Detach from support-agent?"),
    ).toBeInTheDocument();
    const detachButtons = screen.getAllByRole("button", { name: "Detach" });
    fireEvent.click(detachButtons[detachButtons.length - 1]);
    await waitFor(() =>
      expect(mocks.post).toHaveBeenCalledWith(
        "/simulate/agent-definitions/agent-code/versions/change/",
        {
          kind: "skills",
          detach: ["skill-1"],
        },
      ),
    );
  });

  it("shows clear empty tracing copy, Agent vN label, placeholder text, and environment-managed guards", async () => {
    mocks.connectedAgents.mockReturnValue({
      isPending: false,
      data: {
        items: [
          {
            id: "agent-code",
            name: "support-agent",
            source: "github",
            agentKind: "source",
          },
          {
            id: "agent-env",
            name: "env-agent",
            source: "github",
            agentKind: "source",
            managedByEnvironment: true,
          },
        ],
      },
    });
    renderAgentsTab({
      agents: [
        {
          agentId: "agent-code",
          agentName: "support-agent",
          agentVersionId: "av-2",
          agentVersionNumber: 2,
          source: "github",
          managedByEnvironment: true,
          observeProject: null,
          selector: { label: "production" },
          selectorKind: "label",
          label: "production",
          resolvedVersionId: "sv-1",
          resolvedVersionNumber: 1,
          display: "Follows production · v1",
          attachedAt: "2026-12-04T00:00:00Z",
        },
      ],
    });
    expect(screen.getByText("Agent v2")).toBeInTheDocument();
    expect(screen.getByText("No tracing project linked")).toBeInTheDocument();
    expect(screen.getByText("No other eligible agents")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Detach" }),
    ).not.toBeInTheDocument();

    fireEvent.mouseDown(screen.getByLabelText("Agent"));
    const managedOption = await screen.findByRole("option", {
      name: "env-agent · Managed by environment",
    });
    expect(managedOption).toHaveAttribute("aria-disabled", "true");
  });

  it("keeps Attach button label as Attach while detach is pending", async () => {
    let resolveDetach!: (value: unknown) => void;
    mocks.post.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveDetach = resolve;
      }),
    );
    renderAgentsTab();

    fireEvent.mouseDown(screen.getByLabelText("Agent"));
    fireEvent.click(await screen.findByRole("option", { name: "triage-bot" }));
    const attachButton = screen.getByRole("button", { name: "Attach" });
    expect(attachButton).toBeEnabled();

    fireEvent.click(screen.getByRole("button", { name: "Detach" }));
    expect(
      await screen.findByText("Detach from support-agent?"),
    ).toBeInTheDocument();
    const detachButtons = screen.getAllByRole("button", { name: "Detach" });
    fireEvent.click(detachButtons[detachButtons.length - 1]);

    expect(
      await screen.findByRole("button", { name: "Detaching…" }),
    ).toBeDisabled();
    expect(attachButton).toBeDisabled();
    expect(attachButton).toHaveTextContent("Attach");
    expect(
      screen.queryByRole("button", { name: "Attaching…", hidden: true }),
    ).not.toBeInTheDocument();

    resolveDetach({
      data: { created: true, version: { id: "av-3", version_number: 3 } },
    });
    await waitFor(() =>
      expect(
        screen.queryByText("Detach from support-agent?"),
      ).not.toBeInTheDocument(),
    );
  });
});
