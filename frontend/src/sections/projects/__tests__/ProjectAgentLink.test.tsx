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
import {
  BUILD_ENVIRONMENT_PATH,
  CONNECT_AGENT_PATH,
} from "src/sections/agent-playground/agentsTabs";
import ProjectAgentLink, { LinkAgentPickerDialog } from "../ProjectAgentLink";
import { isLinkableAgent, rankAgentsForProject } from "../projectAgentMatch";

const mocks = vi.hoisted(() => ({
  auth: { authenticated: true, role: "Owner", user: { id: "u-1" } } as {
    authenticated?: boolean;
    role?: string;
    user?: { id: string };
  } | null,
  connectPath: "/dashboard/agents/connect",
  agentsResponse: {
    count: 4,
    results: [
      {
        id: "agent-hosted",
        agent_name: "Billing Assistant Voice",
        source: "vapi",
        agent_kind: "hosted",
        observe_project: null,
        environments: [],
        environment_count: 0,
      },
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

vi.mock("src/sections/agent-playground/useConnectAgentPath", () => ({
  default: () => mocks.connectPath,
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
  it("ranks linkable name matches ahead of unlinked, linked, and non-code agents", () => {
    const ranked = rankAgentsForProject(
      [
        {
          id: "a-hosted-exact",
          name: "Billing Assistant",
          agentKind: "hosted",
          observeProject: null,
        },
        {
          id: "a-linked",
          name: "Orders Helper",
          agentKind: "source",
          observeProject: { id: "p-1", name: "orders" },
        },
        {
          id: "a-unknown-kind",
          name: "Billing Assistant Legacy",
          agentKind: null,
          observeProject: null,
        },
        {
          id: "a-unlinked",
          name: "Clinic Desk",
          agentKind: "source",
          observeProject: null,
        },
        {
          id: "a-similar",
          name: "Billing Support",
          agentKind: "source",
          observeProject: null,
        },
        {
          id: "a-exact",
          name: "Billing Assistant",
          agentKind: "source",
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
      "a-hosted-exact",
      "a-unknown-kind",
    ]);
    expect(ranked[0].matchReason).toBe("Matches project name");
    expect(ranked[1].matchReason).toBe("Similar name");
    expect(ranked[2].matchReason).toBeNull();
    expect(ranked[4].matchReason).toBeNull();
    expect(isLinkableAgent(ranked[0].agent)).toBe(true);
    expect(isLinkableAgent(ranked[4].agent)).toBe(false);
    expect(isLinkableAgent(ranked[5].agent)).toBe(false);
  });
});

describe("ProjectAgentLink", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.auth = { authenticated: true, role: "Owner", user: { id: "u-1" } };
    mocks.connectPath = CONNECT_AGENT_PATH;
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

  it("shows Agent: not linked with Link an agent, ranks linkable name matches first, disables hosted agents, and invalidates caches on replacement", async () => {
    const { invalidateSpy } = renderLink({ linkedAgent: null });

    expect(screen.getByText("Agent: not linked")).toBeInTheDocument();
    expect(axios.get).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Link an agent" }));

    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByText("Link an agent to billing-assistant"),
    ).toBeInTheDocument();

    const options = await within(dialog).findAllByRole("option");
    expect(options).toHaveLength(4);
    expect(
      within(options[0]).getByText("Billing Assistant"),
    ).toBeInTheDocument();
    expect(
      within(options[0]).getByText(/Matches project name/),
    ).toBeInTheDocument();

    // Non-code hosted agent is ranked last, marked disabled, and cannot be selected.
    const hostedOption = options[3];
    expect(
      within(hostedOption).getByText("Billing Assistant Voice"),
    ).toBeInTheDocument();
    expect(hostedOption).toHaveAttribute("aria-disabled", "true");
    expect(
      within(hostedOption).getByText(
        /Hosted — turn on observability on its page/,
      ),
    ).toBeInTheDocument();
    fireEvent.click(hostedOption);
    expect(
      within(dialog).getByRole("button", { name: "Link agent" }),
    ).toBeDisabled();

    // Selecting an agent already linked to another project shows a replacement warning.
    fireEvent.click(within(dialog).getByText("Support Bot"));
    expect(
      within(dialog).getByText(
        /Support Bot is already linked to support-prod\. Linking moves it here, leaving support-prod with no linked agent\./i,
      ),
    ).toBeInTheDocument();

    fireEvent.click(
      within(dialog).getByRole("button", { name: "Link to Support Bot" }),
    );

    await waitFor(() =>
      expect(axios.put).toHaveBeenCalledWith(
        "/simulate/agent-definitions/agent-other/edit/",
        { production_project_id: "proj-billing" },
      ),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith("Linked to Support Bot.", {
        variant: "success",
      }),
    );
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["project-detail", "proj-billing"],
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["harness-environments-for-project", "proj-billing"],
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["project-detail", "proj-other"],
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["harness-environments-for-project", "proj-other"],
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

  it("navigates to Connect agent with projectId when connect route is enabled", async () => {
    renderLink({ linkedAgent: null });

    fireEvent.click(screen.getByRole("button", { name: "Link an agent" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Connect agent" }),
    );

    expect(currentLocation).toEqual({
      pathname: "/dashboard/agents/connect",
      // The page names the project it is for.
      search: "?projectId=proj-billing&projectName=billing-assistant",
    });
  });

  it("leads to the page of an agent that is linked there, with a way back kept", async () => {
    const onClose = vi.fn();
    const onConnect = vi.fn();
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter initialEntries={["/dashboard/insights/proj-billing"]}>
          <LinkAgentPickerDialog
            projectId="proj-billing"
            projectName="billing-assistant"
            onClose={onClose}
            onConnect={onConnect}
          />
          <LocationProbe />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const dialog = await screen.findByRole("dialog");
    // Only that one: the others are linked here.
    const [open, ...others] = await within(dialog).findAllByRole("button", {
      name: /^Open /,
    });
    expect(others).toEqual([]);
    expect(open).toHaveAccessibleName("Open Billing Assistant Voice");
    // Not inside the option, which is off and would turn it off too.
    expect(open.closest("[aria-disabled=true]")).toBeNull();
    fireEvent.click(open);
    expect(currentLocation).toEqual({
      pathname: "/dashboard/agents/connected/agent-hosted/overview",
      // That page opens on this project.
      search:
        "?setup=project&projectId=proj-billing&projectName=billing-assistant",
    });
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(onConnect).toHaveBeenCalledTimes(1);
  });

  it("names the project an agent that is linked on its page has already", async () => {
    const [hosted, ...rest] = mocks.agentsResponse.results;
    const before = mocks.agentsResponse.results;
    mocks.agentsResponse.results = [
      { ...hosted, observe_project: { id: "p-9", name: "support-agent" } },
      ...rest,
    ];
    renderLink({ linkedAgent: null });
    fireEvent.click(screen.getByRole("button", { name: "Link an agent" }));
    const option = await screen.findByRole("option", {
      name: /Billing Assistant Voice/,
    });
    // Linking it here takes it from that project, as the others' rows say.
    expect(option).toHaveTextContent("Linked to support-agent");
    mocks.agentsResponse.results = before;
  });

  it("falls back to build environment path when connect agent reading is disabled", async () => {
    mocks.connectPath = BUILD_ENVIRONMENT_PATH;
    renderLink({ linkedAgent: null });

    fireEvent.click(screen.getByRole("button", { name: "Link an agent" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Connect agent" }),
    );

    expect(`${currentLocation.pathname}${currentLocation.search}`).toBe(
      BUILD_ENVIRONMENT_PATH,
    );
  });

  it("shows a truncation hint when workspace has more agents than the picker page", async () => {
    (axios.get as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
      data: { ...mocks.agentsResponse, count: 142 },
    });
    renderLink({ linkedAgent: null });

    fireEvent.click(screen.getByRole("button", { name: "Link an agent" }));
    const dialog = await screen.findByRole("dialog");
    expect(
      await within(dialog).findByText(
        "Showing first 4 of 142 agents — search to narrow.",
      ),
    ).toBeInTheDocument();
  });

  it("disables a code agent an environment manages and never saves it through the edit route", async () => {
    (axios.get as ReturnType<typeof vi.fn>).mockResolvedValue({
      data: {
        count: 2,
        results: [
          {
            id: "agent-managed",
            agent_name: "Billing Assistant",
            source: "github",
            agent_kind: "source",
            managed_by_environment: true,
            observe_project: { id: "proj-env", name: "env-project" },
            environments: [],
            environment_count: 1,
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
    });
    renderLink({ linkedAgent: null });

    fireEvent.click(screen.getByRole("button", { name: "Link an agent" }));
    const dialog = await screen.findByRole("dialog");
    const options = await within(dialog).findAllByRole("option");
    expect(options).toHaveLength(2);

    // The managed agent ranks after the linkable one even with an exact name match.
    const managedOption = options[1];
    expect(
      within(managedOption).getByText("Billing Assistant"),
    ).toBeInTheDocument();
    expect(managedOption).toHaveAttribute("aria-disabled", "true");
    expect(
      within(managedOption).getByText(
        /An environment manages this agent; change it from there\./,
      ),
    ).toBeInTheDocument();
    expect(within(managedOption).queryByRole("button")).toBeNull();
    fireEvent.click(managedOption);
    expect(
      within(dialog).getByRole("button", { name: "Link agent" }),
    ).toBeDisabled();
    expect(axios.put).not.toHaveBeenCalled();
  });

  it("hides the Link an agent trigger for read-only viewers and missing auth roles", () => {
    mocks.auth = { authenticated: true, role: "Viewer", user: { id: "u-2" } };
    const view = renderLink({ linkedAgent: null });

    expect(screen.getByText("Agent: not linked")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Link an agent" }),
    ).not.toBeInTheDocument();

    mocks.auth = null;
    view.queryClient.clear();
    renderLink({ linkedAgent: null });
    expect(
      screen.queryByRole("button", { name: "Link an agent" }),
    ).not.toBeInTheDocument();
  });
});
