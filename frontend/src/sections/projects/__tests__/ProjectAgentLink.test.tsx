import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import axios from "src/utils/axios";
import ProjectAgentLink from "../ProjectAgentLink";
import { rankAgentsForProject } from "../projectAgentMatch";

const mocks = vi.hoisted(() => ({
  auth: { authenticated: true, role: "Owner", user: { id: "u-1" } },
  agentsResponse: {
    count: 3,
    results: [
      {
        id: "agent-other",
        agent_name: "Support Bot",
        source: "github",
        agent_kind: "source",
        observe_project: { id: "proj-other", name: "support-prod" },
        environments: [],
        environment_count: 0,
      },
      {
        id: "agent-match",
        agent_name: "Billing Assistant",
        source: "github",
        agent_kind: "source",
        observe_project: null,
        environments: [],
        environment_count: 0,
      },
      {
        id: "agent-unlinked",
        agent_name: "Clinic Desk",
        source: "archive",
        agent_kind: "source",
        observe_project: null,
        environments: [],
        environment_count: 0,
      },
    ],
  },
}));

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => mocks.auth,
}));

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), put: vi.fn() },
  endpoints: {
    agentDefinitions: {
      list: "/simulate/agent-definitions/",
      edit: (id: string) => `/simulate/agent-definitions/${id}/edit/`,
    },
  },
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal<typeof import("notistack")>()),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon }: { icon: string }) => <span data-testid={icon} />,
}));

let currentLocation: { pathname: string; search: string } = {
  pathname: "/",
  search: "",
};

const LocationProbe = () => {
  const loc = useLocation();
  currentLocation = { pathname: loc.pathname, search: loc.search };
  return null;
};

const renderLink = (props: {
  projectId?: string;
  projectName?: string;
  linkedAgent: { id: string; name: string } | null;
}) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter
        initialEntries={["/dashboard/observe/proj-billing/llm-tracing"]}
      >
        <ProjectAgentLink
          projectId={props.projectId ?? "proj-billing"}
          projectName={props.projectName ?? "billing-assistant"}
          linkedAgent={props.linkedAgent}
        />
        <LocationProbe />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { queryClient, invalidateSpy };
};

describe("rankAgentsForProject", () => {
  it("ranks exact and similar name matches ahead of unlinked and already-linked agents", () => {
    const ranked = rankAgentsForProject(
      [
        {
          id: "a-linked",
          name: "Orders Helper",
          observeProject: { id: "p-1", name: "orders" },
        },
        {
          id: "a-unlinked",
          name: "Clinic Desk",
          observeProject: null,
        },
        {
          id: "a-similar",
          name: "Billing Support",
          observeProject: null,
        },
        {
          id: "a-exact",
          name: "Billing Assistant",
          observeProject: null,
        },
      ],
      "billing-assistant",
    );

    expect(ranked.map((r) => r.agent.id)).toEqual([
      "a-exact",
      "a-similar",
      "a-unlinked",
      "a-linked",
    ]);
    expect(ranked[0].matchReason).toBe("Matches project name");
    expect(ranked[1].matchReason).toBe("Similar name");
    expect(ranked[2].matchReason).toBeNull();
  });
});

describe("ProjectAgentLink", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.auth = { authenticated: true, role: "Owner", user: { id: "u-1" } };
    (axios.get as ReturnType<typeof vi.fn>).mockResolvedValue({
      data: mocks.agentsResponse,
    });
    (axios.put as ReturnType<typeof vi.fn>).mockResolvedValue({
      data: { message: "updated" },
    });
  });

  it("renders a link to the agent page when linked_agent is present", () => {
    renderLink({
      linkedAgent: { id: "agent-match", name: "Billing Assistant" },
    });

    const link = screen.getByRole("link", {
      name: /Agent:\s*Billing Assistant/i,
    });
    expect(link).toHaveAttribute(
      "href",
      "/dashboard/agents/connected/agent-match",
    );
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("shows Agent: not linked with Link an agent, ranks name matches first, and saves link via PUT", async () => {
    const { invalidateSpy } = renderLink({ linkedAgent: null });

    expect(screen.getByText("Agent: not linked")).toBeInTheDocument();
    expect(axios.get).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Link an agent" }));

    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByText("Link an agent to billing-assistant"),
    ).toBeInTheDocument();

    const options = await within(dialog).findAllByRole("option");
    expect(options).toHaveLength(3);
    expect(
      within(options[0]).getByText("Billing Assistant"),
    ).toBeInTheDocument();
    expect(
      within(options[0]).getByText(/Matches project name/),
    ).toBeInTheDocument();

    // Selecting an agent already linked to another project shows a replacement warning.
    fireEvent.click(within(dialog).getByText("Support Bot"));
    expect(
      within(dialog).getByText(
        /Support Bot is already linked to support-prod\. Linking here replaces that project/i,
      ),
    ).toBeInTheDocument();

    // Switch selection to the name-matched unlinked agent and submit.
    fireEvent.click(within(dialog).getByText("Billing Assistant"));
    expect(
      within(dialog).queryByText(/already linked to support-prod/i),
    ).not.toBeInTheDocument();

    fireEvent.click(
      within(dialog).getByRole("button", { name: "Link to Billing Assistant" }),
    );

    await waitFor(() =>
      expect(axios.put).toHaveBeenCalledWith(
        "/simulate/agent-definitions/agent-match/edit/",
        { production_project_id: "proj-billing" },
      ),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "billing-assistant is linked to Billing Assistant.",
        { variant: "success" },
      ),
    );
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["project-detail", "proj-billing"],
    });
  });

  it("shows an inline error when the backend refuses linking an agent", async () => {
    (axios.put as ReturnType<typeof vi.fn>).mockRejectedValueOnce({
      response: {
        data: {
          message: "Only a code agent links its production Observe project.",
        },
      },
    });
    renderLink({ linkedAgent: null });

    fireEvent.click(screen.getByRole("button", { name: "Link an agent" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(await within(dialog).findByText("Billing Assistant"));
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Link to Billing Assistant" }),
    );

    expect(
      await within(dialog).findByText(
        "Only a code agent links its production Observe project.",
      ),
    ).toBeInTheDocument();
  });

  it("navigates to Connect agent with projectId query param", async () => {
    renderLink({ linkedAgent: null });

    fireEvent.click(screen.getByRole("button", { name: "Link an agent" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Connect agent" }),
    );

    expect(currentLocation).toEqual({
      pathname: "/dashboard/agents/connect",
      search: "?projectId=proj-billing",
    });
  });

  it("hides the Link an agent trigger for read-only viewers", () => {
    mocks.auth = { authenticated: true, role: "Viewer", user: { id: "u-2" } };
    renderLink({ linkedAgent: null });

    expect(screen.getByText("Agent: not linked")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Link an agent" }),
    ).not.toBeInTheDocument();
  });
});
