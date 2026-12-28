import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import axios from "src/utils/axios";
import { projectDetailQueryKey } from "src/api/project/project-detail";
import { EVIDENCE_REQUEST_TIMEOUT_MS } from "src/api/simulate-environments/evidenceImports";
import { observeSelection } from "src/api/simulate-environments/evidenceReview";
import { PROJECT, renderWithQuery, serve } from "./evidenceTestKit";

const navigate = vi.hoisted(() => vi.fn());
vi.mock("react-router-dom", async (importOriginal) => ({
  ...((await importOriginal()) as object),
  useNavigate: () => navigate,
}));

const { default: ObserveHandoff } = await import("../ObserveHandoff");

// A1: Observe's "Create environment test" hands the picks to the linked
// environment's Add scenarios drawer. One environment is gone to at once,
// several are offered once, and none links the project in a modal over
// Observe, with no navigation until it is linked.

const LIST = "/simulate/api/harness-environments/";
const EDIT = (envId: string) =>
  `/simulate/api/harness-environments/${envId}/observability/`;
const DETAIL = (agent: string) => `/simulate/agent-definitions/${agent}/`;
// The agent's detail, with the Observe project it is linked to now.
const agentDetail = (
  id: string,
  project: { id: string; name: string } | null,
) => ({ result: { id, agent_name: id, observe_project: project } });
const target = (env: string, kind: string) =>
  `/dashboard/simulate/environments/${env}?tab=scenarios&add=production&kind=${kind}`;

// The project's linked environments for `project_id`; every code agent's
// otherwise (the link modal's list).
const environments =
  (linked: { id: string; name: string }[]) =>
  (config: { params?: Record<string, unknown> }) =>
    config?.params?.project_id === PROJECT
      ? { results: linked }
      : {
          results: [
            {
              id: "env-a",
              name: "Refunds",
              epoch_pickable: true,
              agent: { id: "agent-a", name: "Support agent" },
            },
            {
              id: "env-b",
              name: "Billing",
              epoch_pickable: true,
              agent: { id: "agent-b", name: "Billing agent" },
            },
          ],
        };

const handOff = (
  linked: { id: string; name: string }[],
  props: Partial<Parameters<typeof ObserveHandoff>[0]> = {},
  routes = {},
) => {
  const calls = serve(axios, {
    [`GET ${LIST}`]: environments(linked),
    ...routes,
  });
  const onClose = vi.fn();
  const anchor = document.createElement("button");
  document.body.appendChild(anchor);
  renderWithQuery(
    <ObserveHandoff
      anchorEl={anchor}
      projectId={PROJECT}
      kind="session"
      ids={["s1", "s2"]}
      onClose={onClose}
      {...props}
    />,
  );
  return { ...calls, onClose };
};

beforeEach(() => {
  vi.restoreAllMocks();
  navigate.mockReset();
});

describe("ObserveHandoff", () => {
  it("goes straight to the one linked environment's drawer with the picks", async () => {
    const { get } = handOff([{ id: "env-a", name: "Refunds" }]);

    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith(target("env-a", "session"), {
        state: {
          source: "observe",
          projectId: PROJECT,
          kind: "session",
          ids: ["s1", "s2"],
        },
      }),
    );
    expect(get).toHaveBeenCalledWith(LIST, {
      params: { project_id: PROJECT, limit: 50 },
      signal: expect.any(AbortSignal),
      timeout: EVIDENCE_REQUEST_TIMEOUT_MS,
    });
    expect(screen.queryByRole("menu")).toBeNull();
  });

  it("takes along the name of a report's topic and its days", async () => {
    const days = {
      start: "2026-12-07T00:00:00Z",
      end: "2026-12-14T00:00:00Z",
    };
    handOff([{ id: "env-a", name: "Refunds" }], {
      topic: { name: "Track an order" },
      window: days,
    });
    await waitFor(() => expect(navigate).toHaveBeenCalled());
    expect(navigate.mock.calls[0][1].state).toMatchObject({
      ids: ["s1", "s2"],
      topic: { name: "Track an order" },
      window: days,
    });
  });

  it("asks once which environment when several are linked, and sends a select-all as its filter", async () => {
    const selection = observeSelection(
      "trace",
      PROJECT,
      [
        {
          column_id: "x",
          filter_config: {
            filter_type: "text",
            filter_op: "contains",
            filter_value: "y",
          },
        },
      ],
      ["t9"],
    );
    handOff(
      [
        { id: "env-a", name: "Refunds" },
        { id: "env-b", name: "Billing" },
      ],
      { kind: "trace", ids: undefined, selection },
    );

    fireEvent.click(
      await screen.findByRole("menuitem", { name: "Add to Billing" }),
    );

    expect(
      screen.getByRole("menuitem", { name: "Add to Refunds" }),
    ).toBeTruthy();
    expect(navigate).toHaveBeenCalledTimes(1);
    expect(navigate).toHaveBeenCalledWith(target("env-b", "trace"), {
      state: {
        source: "observe",
        projectId: PROJECT,
        kind: "trace",
        selection,
      },
    });
  });

  it("shows agent name, version ref@sha, and cross-agent note when linked environments span multiple agents", async () => {
    handOff([
      {
        id: "env-a",
        name: "Refunds",
        agent: { id: "agent-a", name: "Support agent" },
        agent_version: {
          id: "ver-1",
          version_number: 4,
          ref: "main",
          commit_sha: "abc1234deadbeef",
        },
      } as never,
      {
        id: "env-b",
        name: "Billing",
        agent: { id: "agent-b", name: "Billing agent" },
        agent_version: {
          id: "ver-2",
          version_number: 2,
          ref: "release/v2",
          commit_sha: "9876543210",
        },
      } as never,
    ]);

    expect(
      await screen.findByTestId("observe-handoff-multi-agent"),
    ).toHaveTextContent(
      "Linked to multiple agents — check which agent you pick.",
    );
    expect(
      screen.getByText("Tests Support agent · v4 · main @ abc1234"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Tests Billing agent · v2 · release/v2 @ 9876543"),
    ).toBeInTheDocument();
  });

  it("links the project to an agent in a modal when none is linked, then goes to its environment", async () => {
    const { get, put } = handOff(
      [],
      {},
      {
        [`GET ${DETAIL("agent-b")}`]: agentDetail("agent-b", null),
        [`PUT ${EDIT("env-b")}`]: {},
      },
    );
    const linkedReads = () =>
      get.mock.calls.filter(
        ([url, config]) =>
          url === LIST &&
          (config as { params?: Record<string, unknown> })?.params
            ?.project_id === PROJECT,
      ).length;

    expect(
      await screen.findByText("Add to an environment's scenarios"),
    ).toBeInTheDocument();
    expect(navigate).not.toHaveBeenCalled();
    fireEvent.mouseDown(await screen.findByPlaceholderText("Choose an agent"));
    fireEvent.click(
      await screen.findByRole("option", { name: "Billing agent" }),
    );
    const before = linkedReads();
    const submit = screen.getByRole("button", { name: "Link and continue" });
    await waitFor(() => expect(submit).toBeEnabled());
    expect(screen.queryByTestId("link-move")).toBeNull();
    fireEvent.click(submit);

    await waitFor(() =>
      expect(put).toHaveBeenCalledWith(EDIT("env-b"), {
        production_project_id: PROJECT,
      }),
    );
    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith(
        target("env-b", "session"),
        expect.objectContaining({
          state: expect.objectContaining({ ids: ["s1", "s2"] }),
        }),
      ),
    );
    // The project's environments are read again, so the modal doesn't come back.
    await waitFor(() => expect(linkedReads()).toBeGreaterThan(before));
  });

  it("names the project an agent is linked to now before moving the link", async () => {
    const { put } = handOff(
      [],
      {},
      {
        [`GET ${DETAIL("agent-a")}`]: agentDetail("agent-a", {
          id: "other-project",
          name: "Staging",
        }),
        [`PUT ${EDIT("env-a")}`]: {},
      },
    );
    fireEvent.mouseDown(await screen.findByPlaceholderText("Choose an agent"));
    fireEvent.click(
      await screen.findByRole("option", { name: "Support agent" }),
    );

    expect(await screen.findByTestId("link-move")).toHaveTextContent(
      "Support agent takes production traffic from Staging now. Linking this project moves it here, and Staging stops feeding its environments.",
    );
    expect(
      screen.queryByRole("button", { name: "Link and continue" }),
    ).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: "Move the link and continue" }),
    );
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith(EDIT("env-a"), {
        production_project_id: PROJECT,
      }),
    );
  });

  it("offers to build an environment when no code agent can take the project, with Close as the secondary action", async () => {
    serve(axios, {
      [`GET ${LIST}`]: { results: [] },
    });
    const onClose = vi.fn();
    renderWithQuery(
      <ObserveHandoff
        anchorEl={document.body}
        projectId={PROJECT}
        kind="session"
        ids={["s1"]}
        onClose={onClose}
      />,
    );

    expect(
      await screen.findByText(
        "No agent with an environment can take this project yet.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Build an environment for a code agent first, then link this project to that agent.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Build environment" }),
    ).toHaveAttribute("href", "/dashboard/simulate/environments?build=1");
    expect(
      screen.queryByRole("button", { name: "Link and continue" }),
    ).toBeNull();
    // The footer's Close, not the corner icon: secondary, not the purple
    // main action.
    const close = screen.getByText("Close", { selector: "button" });
    expect(close).toHaveClass("MuiButton-outlinedInherit");
    expect(close).not.toHaveClass("MuiButton-containedPrimary");
    fireEvent.click(close);
    expect(onClose).toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();
  });

  it("explains that a linked agent has no Ready environment yet and offers Build environment", async () => {
    serve(axios, {
      [`GET ${LIST}`]: { results: [] },
    });
    const onClose = vi.fn();
    const onLeave = vi.fn();
    const { client } = renderWithQuery(
      <ObserveHandoff
        anchorEl={document.body}
        projectId={PROJECT}
        kind="trace"
        ids={["t1", "t2"]}
        onLeave={onLeave}
        onClose={onClose}
      />,
    );
    client.setQueryData(projectDetailQueryKey(PROJECT), {
      data: {
        result: {
          id: PROJECT,
          linked_agent: { id: "agent-a", name: "Support agent" },
        },
      },
    });

    expect(await screen.findByTestId("linked-no-ready-env")).toHaveTextContent(
      "Support agent is linked to this project, but it doesn't have a Ready environment yet.",
    );
    expect(
      screen.queryByText(/isn't linked to an agent yet/i),
    ).not.toBeInTheDocument();
    expect(screen.queryByPlaceholderText("Choose an agent")).toBeNull();

    const buildButton = screen.getByRole("button", {
      name: "Build environment",
    });
    expect(buildButton).toBeEnabled();
    fireEvent.click(buildButton);

    expect(onClose).toHaveBeenCalled();
    // The page that waits for it keeps a way back, before it is left.
    expect(onLeave).toHaveBeenCalledWith("new-environment", true);
    expect(navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments?build=agent:agent-a",
    );
  });

  it("offers to open a failed linked environment or build a new one instead of asking to link", async () => {
    handOff(
      [
        { id: "env-failed", name: "Broken Refunds", status: "failed" } as {
          id: string;
          name: string;
        },
      ],
      {
        kind: "trace",
        linkedAgent: { id: "agent-a", name: "Support agent" },
      },
    );

    expect(await screen.findByTestId("linked-no-ready-env")).toHaveTextContent(
      "Support agent is linked to this project, but Broken Refunds stopped before finishing.",
    );
    expect(
      screen.getByRole("link", { name: "Open Broken Refunds" }),
    ).toHaveAttribute("href", "/dashboard/simulate/environments/env-failed");
    expect(
      screen.queryByText(/isn't linked to an agent yet/i),
    ).not.toBeInTheDocument();
    expect(navigate).not.toHaveBeenCalled();
  });

  it("fetches project detail on a cold cache when 0 Ready environments exist so linked agents are recognized", async () => {
    serve(axios, {
      [`GET ${LIST}`]: { results: [] },
      [`GET /tracer/project/${PROJECT}/`]: {
        status: true,
        result: {
          id: PROJECT,
          linked_agent: { id: "agent-cold", name: "Cold-cache agent" },
        },
      },
    });
    const onClose = vi.fn();
    renderWithQuery(
      <ObserveHandoff
        anchorEl={document.body}
        projectId={PROJECT}
        kind="trace"
        ids={["t1"]}
        onClose={onClose}
      />,
    );

    expect(await screen.findByTestId("linked-no-ready-env")).toHaveTextContent(
      "Cold-cache agent is linked to this project, but it doesn't have a Ready environment yet.",
    );
    expect(
      screen.queryByText(/isn't linked to an agent yet/i),
    ).not.toBeInTheDocument();
  });
});
