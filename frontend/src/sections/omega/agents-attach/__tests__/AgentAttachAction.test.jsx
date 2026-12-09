import React from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  act,
  render,
  renderHook,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";

import AgentAttachAction from "../AgentAttachAction";
import { AgentsAttachApiProvider } from "../AgentsAttachApiContext";
import { createAgentsAttachClient } from "../agentsAttachApi";
import { useAgentsAttachWrites } from "../useAgentAttach";
import {
  BILLING_FLOW,
  SUPPORT_BOT,
  TRIAGE,
  agentItem,
  createAgentsMock,
  eeRefusal,
  sampleAgents,
} from "./fixtures/agentsMock";

const auth = vi.hoisted(() => ({ role: "Owner" }));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => auth,
}));

const PROJECT = "project-1";
const hrefOf = (id) => `/dashboard/deployments/agents/hosted/${id}`;
const deploymentHref = (id) => `/dashboard/deployments/${id}`;

let queryClient;
let mock;

function renderAction(agents = sampleAgents()) {
  mock = createAgentsMock({ agents });
  const api = createAgentsAttachClient({
    fetchImpl: mock.fetch,
    mintAssertion: async () => ({ token: "t" }),
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <AgentsAttachApiProvider api={api}>
        <AgentAttachAction projectId={PROJECT} />
      </AgentsAttachApiProvider>
    </QueryClientProvider>,
  );
}

/** Ticket triage holds this project in staging. */
function attachedAgents() {
  const agents = sampleAgents();
  Object.assign(agents[2].environments[2], {
    observeProjectId: PROJECT,
    source: "observe",
  });
  return agents;
}

const writes = () => mock.requests.filter((r) => r.method !== "GET");
const writeCalls = () => mock.calls.filter((r) => r.method !== "GET");

async function openDialog(user) {
  await user.click(await screen.findByRole("button", { name: "Add to agent" }));
  return screen.findByRole("dialog", { name: "Add to agent" });
}

beforeEach(() => {
  auth.role = "Owner";
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
});

afterEach(() => {
  queryClient.clear();
});

describe("Observe header: Add to agent", () => {
  it("adds a project that is in no agent to an existing agent", async () => {
    const user = userEvent.setup();
    renderAction();
    const dialog = await openDialog(user);

    await user.type(
      within(dialog).getByRole("textbox", { name: "Search agents" }),
      "supp",
    );
    expect(
      within(dialog).queryByRole("radio", { name: "Invoice flow" }),
    ).toBeNull();
    await user.click(
      within(dialog).getByRole("radio", { name: "Support bot" }),
    );
    expect(within(dialog).getByRole("radio", { name: "Dev" })).toBeChecked();
    await user.click(within(dialog).getByRole("button", { name: "Save" }));

    const link = await screen.findByRole("link", {
      name: "Agent: Support bot · dev",
    });
    expect(link).toHaveAttribute("href", hrefOf(SUPPORT_BOT));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.queryByRole("button", { name: "Add to agent" })).toBeNull();
    expect(writes()).toEqual([
      {
        method: "PUT",
        path: `/workspace/agents/${SUPPORT_BOT}/environments/dev`,
        body: { observeProjectId: PROJECT },
      },
    ]);
  });

  it("creates a new agent, then adds the project to it", async () => {
    const user = userEvent.setup();
    renderAction();
    const dialog = await openDialog(user);

    await user.click(within(dialog).getByRole("button", { name: "New agent" }));
    await user.type(
      within(dialog).getByRole("textbox", { name: "Agent name" }),
      "Checkout agent",
    );
    await user.selectOptions(
      within(dialog).getByRole("combobox", { name: "Agent type" }),
      "chat",
    );
    await user.click(
      within(dialog).getByRole("button", { name: "Create agent" }),
    );

    expect(
      await within(dialog).findByRole("radio", { name: "Checkout agent" }),
    ).toBeChecked();
    await user.click(within(dialog).getByRole("radio", { name: "Staging" }));
    await user.click(within(dialog).getByRole("button", { name: "Save" }));

    expect(
      await screen.findByRole("link", {
        name: "Agent: Checkout agent · staging",
      }),
    ).toBeInTheDocument();
    const [post, put] = writes();
    expect(post).toEqual({
      method: "POST",
      path: "/workspace/agents",
      body: { name: "Checkout agent", type: "chat" },
    });
    expect(put.method).toBe("PUT");
    expect(put.path).toMatch(
      /^\/workspace\/agents\/agt_[0-9A-Z]{26}\/environments\/staging$/,
    );
    expect(put.body).toEqual({ observeProjectId: PROJECT });
  });

  it("asks before replacing what an environment already holds", async () => {
    const user = userEvent.setup();
    renderAction();
    const dialog = await openDialog(user);

    await user.click(
      within(dialog).getByRole("radio", { name: "Support bot" }),
    );
    await user.click(within(dialog).getByRole("radio", { name: "Prod" }));
    expect(
      within(dialog).getByText("prod holds deployment dep-0123456789abcdef."),
    ).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Save" }));

    expect(
      within(dialog).getByText("Replace what prod holds?"),
    ).toBeInTheDocument();
    expect(writes()).toEqual([]);
    await user.click(within(dialog).getByRole("button", { name: "Replace" }));

    expect(
      await screen.findByRole("link", { name: "Agent: Support bot · prod" }),
    ).toBeInTheDocument();
    expect(writes()).toEqual([
      {
        method: "PUT",
        path: `/workspace/agents/${SUPPORT_BOT}/environments/prod`,
        body: { observeProjectId: PROJECT },
      },
    ]);
  });

  it("keeps the environment when the replace is declined", async () => {
    const user = userEvent.setup();
    renderAction();
    const dialog = await openDialog(user);

    await user.click(
      within(dialog).getByRole("radio", { name: "Invoice flow" }),
    );
    expect(
      within(dialog).getByText("dev holds Observe project project-other."),
    ).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Save" }));
    await user.click(
      within(dialog).getByRole("button", { name: "Don't replace" }),
    );
    expect(within(dialog).queryByText("Replace what dev holds?")).toBeNull();
    expect(writes()).toEqual([]);
  });

  it("names the other agent with a link when the project is already in it", async () => {
    const user = userEvent.setup();
    renderAction();
    const dialog = await openDialog(user);
    await user.click(
      within(dialog).getByRole("radio", { name: "Support bot" }),
    );

    // Someone else adds the project to Invoice flow before this Save.
    const agents = mock.agents();
    agents[1].environments[0].observeProjectId = PROJECT;
    agents[1].environments[0].source = "observe";
    mock.setAgents(agents);
    await user.click(within(dialog).getByRole("button", { name: "Save" }));

    const alert = await within(dialog).findByRole("alert");
    expect(
      within(alert).getByText(
        "This Observe project is already in another agent.",
      ),
    ).toBeInTheDocument();
    expect(
      within(alert).getByText(
        "Remove it from Invoice flow (local) first, then add it here.",
      ),
    ).toBeInTheDocument();
    expect(
      await within(alert).findByRole("link", { name: "Open Invoice flow" }),
    ).toHaveAttribute("href", hrefOf(BILLING_FLOW));
    // The dialog stays open and the header only follows the server.
    expect(screen.getByRole("dialog", { name: "Add to agent" })).toBeVisible();
  });

  it("keeps the dialog open with the name field's error when the name is taken", async () => {
    const user = userEvent.setup();
    renderAction();
    const dialog = await openDialog(user);

    await user.click(within(dialog).getByRole("button", { name: "New agent" }));
    const name = within(dialog).getByRole("textbox", { name: "Agent name" });
    await user.type(name, "support BOT");
    await user.click(
      within(dialog).getByRole("button", { name: "Create agent" }),
    );

    expect(
      await within(dialog).findByText(
        'An agent named "support BOT" is already in this workspace.',
      ),
    ).toBeInTheDocument();
    expect(name).toHaveAttribute("aria-invalid", "true");
    expect(name).toHaveAccessibleDescription(
      'An agent named "support BOT" is already in this workspace.',
    );
    expect(screen.getByRole("dialog", { name: "Add to agent" })).toBeVisible();
    expect(writes().filter((r) => r.method === "PUT")).toEqual([]);
  });

  it("shows the refusal's cause and next when Save is refused", async () => {
    const user = userEvent.setup();
    renderAction();
    const dialog = await openDialog(user);
    await user.click(
      within(dialog).getByRole("radio", { name: "Ticket triage" }),
    );
    mock.respond = (method) =>
      method === "PUT"
        ? [
            404,
            {
              error: {
                refusal: {
                  kind: "not_found",
                  code: "not_found",
                  cause: "That agent is not in this workspace.",
                  next: "Reload the agents list and choose again.",
                  retryable: false,
                },
              },
            },
          ]
        : undefined;
    await user.click(within(dialog).getByRole("button", { name: "Save" }));

    const alert = await within(dialog).findByRole("alert");
    expect(alert).toHaveTextContent("That agent is not in this workspace.");
    expect(alert).toHaveTextContent("Reload the agents list and choose again.");
    expect(screen.queryByRole("link", { name: /^Agent:/ })).toBeNull();
  });
});

describe("Observe header: a project already in an agent", () => {
  it("shows the agent and environment linking to its record", async () => {
    renderAction(attachedAgents());
    const link = await screen.findByRole("link", {
      name: "Agent: Ticket triage · staging",
    });
    expect(link).toHaveAttribute("href", hrefOf(TRIAGE));
    expect(screen.queryByRole("button", { name: "Add to agent" })).toBeNull();
  });

  it("offers Change and Remove from agent in its menu", async () => {
    const user = userEvent.setup();
    renderAction(attachedAgents());
    await user.click(
      await screen.findByRole("button", { name: "Agent actions" }),
    );
    const menu = screen.getByRole("menu");
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((item) => item.textContent),
    ).toEqual(["Change", "Remove from agent"]);
  });

  it("removes the project after a confirm", async () => {
    const user = userEvent.setup();
    renderAction(attachedAgents());
    await user.click(
      await screen.findByRole("button", { name: "Agent actions" }),
    );
    await user.click(
      screen.getByRole("menuitem", { name: "Remove from agent" }),
    );

    const confirm = await screen.findByRole("dialog", {
      name: "Remove from agent?",
    });
    expect(confirm).toHaveTextContent(
      "This project leaves Ticket triage · staging.",
    );
    expect(writes()).toEqual([]);
    await user.click(within(confirm).getByRole("button", { name: "Remove" }));

    expect(
      await screen.findByRole("button", { name: "Add to agent" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /^Agent:/ })).toBeNull();
    expect(writes()).toEqual([
      {
        method: "PUT",
        path: `/workspace/agents/${TRIAGE}/environments/staging`,
        body: { clear: true },
      },
    ]);
  });

  it("sends nothing when the remove is cancelled", async () => {
    const user = userEvent.setup();
    renderAction(attachedAgents());
    await user.click(
      await screen.findByRole("button", { name: "Agent actions" }),
    );
    await user.click(
      screen.getByRole("menuitem", { name: "Remove from agent" }),
    );
    const confirm = await screen.findByRole("dialog", {
      name: "Remove from agent?",
    });
    await user.click(within(confirm).getByRole("button", { name: "Cancel" }));
    // The header is hidden from the accessibility tree until the confirm has
    // finished closing.
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(
      screen.getByRole("link", { name: "Agent: Ticket triage · staging" }),
    ).toBeInTheDocument();
    expect(writes()).toEqual([]);
  });

  it("changes the agent: removes it from the old one, then adds it to the new one", async () => {
    const user = userEvent.setup();
    renderAction(attachedAgents());
    await user.click(
      await screen.findByRole("button", { name: "Agent actions" }),
    );
    await user.click(screen.getByRole("menuitem", { name: "Change" }));
    const dialog = await screen.findByRole("dialog", { name: "Change agent" });
    expect(
      within(dialog).getByRole("radio", { name: "Ticket triage" }),
    ).toBeChecked();
    expect(
      within(dialog).getByRole("radio", { name: "Staging" }),
    ).toBeChecked();

    await user.click(
      within(dialog).getByRole("radio", { name: "Support bot" }),
    );
    await user.click(within(dialog).getByRole("radio", { name: "Dev" }));
    await user.click(within(dialog).getByRole("button", { name: "Save" }));

    expect(
      await screen.findByRole("link", { name: "Agent: Support bot · dev" }),
    ).toBeInTheDocument();
    expect(writes()).toEqual([
      {
        method: "PUT",
        path: `/workspace/agents/${TRIAGE}/environments/staging`,
        body: { clear: true },
      },
      {
        method: "PUT",
        path: `/workspace/agents/${SUPPORT_BOT}/environments/dev`,
        body: { observeProjectId: PROJECT },
      },
    ]);
  });

  it("adds the project back when a Change's add is refused after its removal went through", async () => {
    const user = userEvent.setup();
    renderAction(attachedAgents());
    await user.click(
      await screen.findByRole("button", { name: "Agent actions" }),
    );
    await user.click(screen.getByRole("menuitem", { name: "Change" }));
    const dialog = await screen.findByRole("dialog", { name: "Change agent" });
    mock.respond = (method, path, body) =>
      method === "PUT" && body?.observeProjectId && path.includes(BILLING_FLOW)
        ? [
            409,
            {
              error: {
                refusal: {
                  kind: "conflict",
                  code: "environment_taken",
                  cause: "This Observe project is already in another agent.",
                  next: "Remove it from Support bot (local) first, then add it here.",
                  retryable: false,
                },
              },
            },
          ]
        : undefined;
    await user.click(
      within(dialog).getByRole("radio", { name: "Invoice flow" }),
    );
    await user.click(within(dialog).getByRole("radio", { name: "Prod" }));
    await user.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "This Observe project is already in another agent.",
    );

    // Back to where it was: Save sends the add again instead of closing.
    await user.click(
      within(dialog).getByRole("radio", { name: "Ticket triage" }),
    );
    await user.click(within(dialog).getByRole("radio", { name: "Staging" }));
    await user.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(
      await screen.findByRole("link", {
        name: "Agent: Ticket triage · staging",
      }),
    ).toBeInTheDocument();
    expect(writes()).toEqual([
      {
        method: "PUT",
        path: `/workspace/agents/${TRIAGE}/environments/staging`,
        body: { clear: true },
      },
      {
        method: "PUT",
        path: `/workspace/agents/${BILLING_FLOW}/environments/prod`,
        body: { observeProjectId: PROJECT },
      },
      {
        method: "PUT",
        path: `/workspace/agents/${TRIAGE}/environments/staging`,
        body: { observeProjectId: PROJECT },
      },
    ]);
  });

  it("names the holder from the agent id of an EE environment_taken answer", async () => {
    const user = userEvent.setup();
    renderAction();
    const dialog = await openDialog(user);
    mock.respond = (method, path, body) =>
      method === "PUT" && body?.observeProjectId
        ? [
            409,
            {
              error: {
                code: "environment_taken",
                detail: {
                  refusal: {
                    kind: "conflict",
                    code: "environment_taken",
                    cause: "This Observe project is already in another agent.",
                    next: "Remove it from that agent first.",
                    retryable: false,
                  },
                  agentId: BILLING_FLOW,
                },
              },
            },
          ]
        : undefined;
    await user.click(
      await within(dialog).findByRole("radio", { name: "Support bot" }),
    );
    await user.click(within(dialog).getByRole("button", { name: "Save" }));
    const alert = await within(dialog).findByRole("alert");
    expect(alert).toHaveTextContent(
      "This Observe project is already in another agent.",
    );
    expect(
      within(alert).getByRole("link", { name: "Open Invoice flow" }),
    ).toHaveAttribute("href", hrefOf(BILLING_FLOW));
  });

  it("keeps the agent label when a later read of the list fails", async () => {
    renderAction(attachedAgents());
    await screen.findByRole("link", { name: "Agent: Ticket triage · staging" });
    mock.respond = (method) =>
      method === "GET" ? [500, { error: { code: "internal" } }] : undefined;
    await queryClient.refetchQueries();
    await waitFor(() =>
      expect(mock.requests.filter((r) => r.method === "GET")).toHaveLength(2),
    );
    expect(
      screen.getByRole("link", { name: "Agent: Ticket triage · staging" }),
    ).toBeInTheDocument();
  });

  it("every PUT body has exactly one of the keys and no owner or actor", async () => {
    const user = userEvent.setup();
    renderAction(attachedAgents());
    await user.click(
      await screen.findByRole("button", { name: "Agent actions" }),
    );
    await user.click(screen.getByRole("menuitem", { name: "Change" }));
    const dialog = await screen.findByRole("dialog", { name: "Change agent" });
    await user.click(
      within(dialog).getByRole("radio", { name: "Support bot" }),
    );
    await user.click(within(dialog).getByRole("button", { name: "Save" }));
    await screen.findByRole("link", { name: "Agent: Support bot · staging" });

    const puts = mock.requests.filter((r) => r.method === "PUT");
    expect(puts.length).toBeGreaterThan(0);
    for (const { body } of puts) {
      const keys = Object.keys(body);
      expect(keys).toHaveLength(1);
      expect(["observeProjectId", "deployment", "clear"]).toContain(keys[0]);
      expect(keys).not.toContain("owner");
      expect(keys).not.toContain("actor");
    }
  });
});

describe("Idempotency-Key on writes and retries", () => {
  it("sends an Idempotency-Key on Save, keeps the same key on Try again, and uses a new key on a new click", async () => {
    const user = userEvent.setup();
    renderAction();
    let attempts = 0;
    mock.respond = (method) => {
      if (method !== "PUT") return undefined;
      attempts += 1;
      return attempts < 3
        ? [500, { schemaVersion: 1, error: { code: "internal", message: "Server error." } }]
        : undefined;
    };

    const dialog = await openDialog(user);
    await user.click(
      within(dialog).getByRole("radio", { name: "Support bot" }),
    );
    await user.click(within(dialog).getByRole("button", { name: "Save" }));
    const alert = await within(dialog).findByRole("alert");

    // Retry the same action: MUST send the exact same Idempotency-Key and body.
    await user.click(within(alert).getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(writeCalls()).toHaveLength(2));
    await waitFor(() =>
      expect(within(dialog).getByRole("button", { name: "Save" })).toBeEnabled(),
    );
    const [first, second] = writeCalls();
    expect(first.idempotencyKey).toMatch(/^fa-dep-agent-attach-/);
    expect(second.idempotencyKey).toBe(first.idempotencyKey);
    expect(second.body).toEqual(first.body);

    // A new click on Save: MUST send a fresh Idempotency-Key.
    await user.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(
      await screen.findByRole("link", { name: "Agent: Support bot · dev" }),
    ).toBeInTheDocument();
    expect(writeCalls()).toHaveLength(3);
    expect(writeCalls()[2].idempotencyKey).toMatch(/^fa-dep-agent-attach-/);
    expect(writeCalls()[2].idempotencyKey).not.toBe(first.idempotencyKey);
  });

  it("keeps the same Idempotency-Key when retrying Create agent and sends a new key on a new click", async () => {
    const user = userEvent.setup();
    renderAction();
    let attempts = 0;
    mock.respond = (method) => {
      if (method !== "POST") return undefined;
      attempts += 1;
      return attempts < 3
        ? [500, { schemaVersion: 1, error: { code: "internal", message: "Server error." } }]
        : undefined;
    };

    const dialog = await openDialog(user);
    await user.click(within(dialog).getByRole("button", { name: "New agent" }));
    await user.type(
      within(dialog).getByRole("textbox", { name: "Agent name" }),
      "Orders bot",
    );
    await user.click(
      within(dialog).getByRole("button", { name: "Create agent" }),
    );
    const alert = await within(dialog).findByRole("alert");

    await user.click(within(alert).getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(writeCalls()).toHaveLength(2));
    await waitFor(() =>
      expect(
        within(dialog).getByRole("button", { name: "Create agent" }),
      ).toBeEnabled(),
    );
    const [first, second] = writeCalls();
    expect(first.idempotencyKey).toMatch(/^fa-dep-agent-create-/);
    expect(second.idempotencyKey).toBe(first.idempotencyKey);

    await user.click(
      within(dialog).getByRole("button", { name: "Create agent" }),
    );
    expect(
      await within(dialog).findByRole("radio", { name: "Orders bot" }),
    ).toBeChecked();
    expect(writeCalls()).toHaveLength(3);
    expect(writeCalls()[2].idempotencyKey).toMatch(/^fa-dep-agent-create-/);
    expect(writeCalls()[2].idempotencyKey).not.toBe(first.idempotencyKey);
  });

  it("keeps the same Idempotency-Key when retrying Remove and uses a new key on a new click", async () => {
    const user = userEvent.setup();
    renderAction(attachedAgents());
    let attempts = 0;
    mock.respond = (method) => {
      if (method !== "PUT") return undefined;
      attempts += 1;
      return attempts < 3
        ? [500, { schemaVersion: 1, error: { code: "internal", message: "Server error." } }]
        : undefined;
    };

    await user.click(
      await screen.findByRole("button", { name: "Agent actions" }),
    );
    await user.click(
      screen.getByRole("menuitem", { name: "Remove from agent" }),
    );
    const confirm = await screen.findByRole("dialog", {
      name: "Remove from agent?",
    });
    await user.click(within(confirm).getByRole("button", { name: "Remove" }));
    const alert = await within(confirm).findByRole("alert");

    await user.click(within(alert).getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(writeCalls()).toHaveLength(2));
    await waitFor(() =>
      expect(
        within(confirm).getByRole("button", { name: "Remove" }),
      ).toBeEnabled(),
    );
    const [first, second] = writeCalls();
    expect(first.idempotencyKey).toMatch(/^fa-dep-agent-clear-/);
    expect(second.idempotencyKey).toBe(first.idempotencyKey);

    await user.click(within(confirm).getByRole("button", { name: "Remove" }));
    expect(
      await screen.findByRole("button", { name: "Add to agent" }),
    ).toBeInTheDocument();
    expect(writeCalls()).toHaveLength(3);
    expect(writeCalls()[2].idempotencyKey).not.toBe(first.idempotencyKey);
  });

  it("sends distinct keys for Change's clear and attach, and retries only the failed attach with the same key", async () => {
    const user = userEvent.setup();
    renderAction(attachedAgents());
    let attachAttempts = 0;
    mock.respond = (method, _path, body) => {
      if (method === "PUT" && body?.observeProjectId) {
        attachAttempts += 1;
        if (attachAttempts === 1) {
          return [
            500,
            { schemaVersion: 1, error: { code: "internal", message: "Server error." } },
          ];
        }
      }
      return undefined;
    };

    await user.click(
      await screen.findByRole("button", { name: "Agent actions" }),
    );
    await user.click(screen.getByRole("menuitem", { name: "Change" }));
    const dialog = await screen.findByRole("dialog", { name: "Change agent" });
    await user.click(
      within(dialog).getByRole("radio", { name: "Support bot" }),
    );
    await user.click(within(dialog).getByRole("radio", { name: "Dev" }));
    await user.click(within(dialog).getByRole("button", { name: "Save" }));

    const alert = await within(dialog).findByRole("alert");
    await user.click(within(alert).getByRole("button", { name: "Try again" }));

    expect(
      await screen.findByRole("link", { name: "Agent: Support bot · dev" }),
    ).toBeInTheDocument();
    const [clearCall, firstAttach, retryAttach] = writeCalls();
    expect(clearCall.body).toEqual({ clear: true });
    expect(firstAttach.body).toEqual({ observeProjectId: PROJECT });
    expect(retryAttach.body).toEqual({ observeProjectId: PROJECT });
    expect(clearCall.idempotencyKey).not.toBe(firstAttach.idempotencyKey);
    expect(retryAttach.idempotencyKey).toBe(firstAttach.idempotencyKey);
  });

  it("does not re-send clear on a fresh retry or second Save after Change's clear already succeeded", async () => {
    const user = userEvent.setup();
    renderAction(attachedAgents());
    let attachAttempts = 0;
    mock.respond = (method, _path, body) => {
      if (method === "PUT" && body?.observeProjectId) {
        attachAttempts += 1;
        if (attachAttempts === 1) {
          return eeRefusal(
            409,
            "idempotency_conflict",
            "Key was already used for another change.",
            "Start a fresh request.",
            "conflict",
          );
        }
      }
      return undefined;
    };

    await user.click(
      await screen.findByRole("button", { name: "Agent actions" }),
    );
    await user.click(screen.getByRole("menuitem", { name: "Change" }));
    const dialog = await screen.findByRole("dialog", { name: "Change agent" });
    await user.click(
      within(dialog).getByRole("radio", { name: "Support bot" }),
    );
    await user.click(within(dialog).getByRole("radio", { name: "Dev" }));
    await user.click(within(dialog).getByRole("button", { name: "Save" }));

    const alert = await within(dialog).findByRole("alert");
    await user.click(within(alert).getByRole("button", { name: "Try again" }));

    expect(
      await screen.findByRole("link", { name: "Agent: Support bot · dev" }),
    ).toBeInTheDocument();
    const calls = writeCalls();
    expect(calls).toHaveLength(3);
    expect(calls.filter((c) => c.body?.clear === true)).toHaveLength(1);
    expect(calls[1].body).toEqual({ observeProjectId: PROJECT });
    expect(calls[2].body).toEqual({ observeProjectId: PROJECT });
    expect(calls[2].idempotencyKey).not.toBe(calls[1].idempotencyKey);
  });

  it("does not clear the source again when the user picks another target after a failed add", async () => {
    mock = createAgentsMock({ agents: attachedAgents() });
    let attachAttempts = 0;
    mock.respond = (method, _path, body) => {
      if (method === "PUT" && body?.observeProjectId) {
        attachAttempts += 1;
        if (attachAttempts === 1) {
          return [
            500,
            { schemaVersion: 1, error: { code: "internal", message: "Server error." } },
          ];
        }
      }
      return undefined;
    };
    const api = createAgentsAttachClient({
      fetchImpl: mock.fetch,
      mintAssertion: async () => ({ token: "t" }),
    });
    const wrapper = ({ children }) => (
      <QueryClientProvider client={queryClient}>
        <AgentsAttachApiProvider api={api}>{children}</AgentsAttachApiProvider>
      </QueryClientProvider>
    );
    wrapper.propTypes = { children: PropTypes.node };
    const { result } = renderHook(() => useAgentsAttachWrites(), { wrapper });
    const from = { agentId: TRIAGE, env: "staging" };

    await expect(
      result.current.save.mutateAsync({
        projectId: PROJECT,
        agentId: SUPPORT_BOT,
        env: "dev",
        from,
      }),
    ).rejects.toThrow();
    // Picking another environment in the dialog resets the mutation.
    act(() => result.current.save.reset());
    await result.current.save.mutateAsync({
      projectId: PROJECT,
      agentId: SUPPORT_BOT,
      env: "local",
      from,
    });

    const calls = writeCalls();
    expect(calls.map((c) => c.body)).toEqual([
      { clear: true },
      { observeProjectId: PROJECT },
      { observeProjectId: PROJECT },
    ]);
    expect(calls[0].path).toContain(`/workspace/agents/${TRIAGE}/environments/staging`);
    expect(calls[2].path).toContain(`/workspace/agents/${SUPPORT_BOT}/environments/local`);
  });

  it("marks a refused clear so the dialog never links the target's deployment for it", async () => {
    mock = createAgentsMock({ agents: attachedAgents() });
    mock.respond = (method, _path, body) =>
      method === "PUT" && body?.clear === true
        ? eeRefusal(
            409,
            "environment_derived",
            "This environment comes from a project deployment's environment label.",
            "Open the deployment and change its environment label there.",
          )
        : undefined;
    const api = createAgentsAttachClient({
      fetchImpl: mock.fetch,
      mintAssertion: async () => ({ token: "t" }),
    });
    const wrapper = ({ children }) => (
      <QueryClientProvider client={queryClient}>
        <AgentsAttachApiProvider api={api}>{children}</AgentsAttachApiProvider>
      </QueryClientProvider>
    );
    wrapper.propTypes = { children: PropTypes.node };
    const { result } = renderHook(() => useAgentsAttachWrites(), { wrapper });

    const error = await result.current.save
      .mutateAsync({
        projectId: PROJECT,
        agentId: SUPPORT_BOT,
        env: "prod",
        from: { agentId: TRIAGE, env: "staging" },
      })
      .catch((caught) => caught);

    expect(error.attachStep).toBe("clear");
    expect(writeCalls().map((c) => c.body)).toEqual([{ clear: true }]);
  });

  it("create.mutateAsync sends an Idempotency-Key and stores the attempt for retry", async () => {
    mock = createAgentsMock();
    let attempts = 0;
    mock.respond = (method) => {
      if (method !== "POST") return undefined;
      attempts += 1;
      return attempts === 1
        ? [500, { schemaVersion: 1, error: { code: "internal", message: "Server error." } }]
        : undefined;
    };
    const api = createAgentsAttachClient({
      fetchImpl: mock.fetch,
      mintAssertion: async () => ({ token: "t" }),
    });
    const wrapper = ({ children }) => (
      <QueryClientProvider client={queryClient}>
        <AgentsAttachApiProvider api={api}>{children}</AgentsAttachApiProvider>
      </QueryClientProvider>
    );
    wrapper.propTypes = { children: PropTypes.node };
    const { result } = renderHook(() => useAgentsAttachWrites(), { wrapper });

    await expect(
      result.current.create.mutateAsync({ name: "Async bot", type: "chat" }),
    ).rejects.toThrow();
    expect(writeCalls()).toHaveLength(1);
    expect(writeCalls()[0].idempotencyKey).toMatch(/^fa-dep-agent-create-/);

    result.current.create.retry();
    await waitFor(() => expect(result.current.create.isSuccess).toBe(true));
    expect(writeCalls()).toHaveLength(2);
    expect(writeCalls()[1].idempotencyKey).toBe(writeCalls()[0].idempotencyKey);

    const created = await result.current.create.mutateAsync({
      name: "Async bot 2",
      type: "workflow",
    });
    expect(created).toMatchObject({ name: "Async bot 2", type: "workflow" });
    expect(writeCalls()).toHaveLength(3);
    expect(writeCalls()[2].idempotencyKey).toMatch(/^fa-dep-agent-create-/);
    expect(writeCalls()[2].idempotencyKey).not.toBe(
      writeCalls()[0].idempotencyKey,
    );
  });
});

describe("EE refusal codes", () => {
  it("shows cause and next for 400 idempotency_required", async () => {
    const user = userEvent.setup();
    renderAction();
    const dialog = await openDialog(user);
    mock.respond = (method) =>
      method === "PUT"
        ? eeRefusal(
            400,
            "idempotency_required",
            "An Idempotency-Key header is required.",
            "Send the request again with an Idempotency-Key.",
            "invalid",
          )
        : undefined;

    await user.click(
      within(dialog).getByRole("radio", { name: "Ticket triage" }),
    );
    await user.click(within(dialog).getByRole("button", { name: "Save" }));

    const alert = await within(dialog).findByRole("alert");
    expect(
      within(alert).getByText("An Idempotency-Key header is required."),
    ).toBeInTheDocument();
    expect(
      within(alert).getByText(
        "Send the request again with an Idempotency-Key.",
      ),
    ).toBeInTheDocument();
  });

  it("shows the conflict message for 409 idempotency_conflict and uses a fresh key on Try again", async () => {
    const user = userEvent.setup();
    renderAction();
    const dialog = await openDialog(user);
    let conflicted = false;
    mock.respond = (method) => {
      if (method === "PUT" && !conflicted) {
        conflicted = true;
        return eeRefusal(
          409,
          "idempotency_conflict",
          "Key was already used for another change.",
          "Start a fresh request.",
          "conflict",
        );
      }
      return undefined;
    };

    await user.click(
      within(dialog).getByRole("radio", { name: "Support bot" }),
    );
    await user.click(within(dialog).getByRole("button", { name: "Save" }));

    const alert = await within(dialog).findByRole("alert");
    expect(
      within(alert).getByText(
        "This request was already used for a different change; try again.",
      ),
    ).toBeInTheDocument();

    await user.click(within(alert).getByRole("button", { name: "Try again" }));
    expect(
      await screen.findByRole("link", { name: "Agent: Support bot · dev" }),
    ).toBeInTheDocument();
    const [first, second] = writeCalls();
    expect(second.idempotencyKey).not.toBe(first.idempotencyKey);
  });

  it("handles 409 environment_taken by linking an unseen holding agent id from detail.agentId", async () => {
    const unseenId = "agt_01JDOTHERHOLDER0000000000Z";
    const user = userEvent.setup();
    renderAction();
    const dialog = await openDialog(user);
    mock.respond = (method) =>
      method === "PUT"
        ? eeRefusal(
            409,
            "environment_taken",
            "This Observe project is already in another agent.",
            "Remove it from that agent first.",
            "conflict",
            { agentId: unseenId },
          )
        : undefined;

    await user.click(
      within(dialog).getByRole("radio", { name: "Ticket triage" }),
    );
    await user.click(within(dialog).getByRole("button", { name: "Save" }));

    const alert = await within(dialog).findByRole("alert");
    expect(
      within(alert).getByText(
        "This Observe project is already in another agent.",
      ),
    ).toBeInTheDocument();
    expect(
      within(alert).getByRole("link", { name: `Open ${unseenId}` }),
    ).toHaveAttribute("href", hrefOf(unseenId));
    expect(
      within(alert).queryByRole("button", { name: "Try again" }),
    ).toBeNull();
  });

  it("explains 409 environment_derived and links to the project deployment to change its environment label", async () => {
    const depId = "dep-0123456789abcdef";
    const user = userEvent.setup();
    renderAction();
    const dialog = await openDialog(user);
    mock.respond = (method) =>
      method === "PUT"
        ? eeRefusal(
            409,
            "environment_derived",
            "This environment comes from a project deployment's environment label.",
            "Open the deployment and change its environment label there.",
            "conflict",
            { deploymentId: depId },
          )
        : undefined;

    await user.click(
      within(dialog).getByRole("radio", { name: "Support bot" }),
    );
    await user.click(within(dialog).getByRole("radio", { name: "Prod" }));
    await user.click(within(dialog).getByRole("button", { name: "Save" }));
    await user.click(within(dialog).getByRole("button", { name: "Replace" }));

    const alert = await within(dialog).findByRole("alert");
    expect(
      within(alert).getByText(
        "This environment comes from a project deployment's environment label.",
      ),
    ).toBeInTheDocument();
    expect(
      within(alert).getByText(
        "Open the deployment and change its environment label there.",
      ),
    ).toBeInTheDocument();
    expect(
      within(alert).getByRole("link", { name: `Open deployment ${depId}` }),
    ).toHaveAttribute("href", deploymentHref(depId));
    expect(
      within(alert).queryByRole("button", { name: "Try again" }),
    ).toBeNull();
  });

  it("shows no deployment link when 409 environment_derived carries a non-dep id", async () => {
    const user = userEvent.setup();
    renderAction();
    const dialog = await openDialog(user);
    mock.respond = (method) =>
      method === "PUT"
        ? eeRefusal(
            409,
            "environment_derived",
            "This environment comes from a project deployment's environment label.",
            "Open the deployment and change its environment label there.",
            "conflict",
            { deploymentId: "secrets" },
          )
        : undefined;

    await user.click(
      within(dialog).getByRole("radio", { name: "Ticket triage" }),
    );
    await user.click(within(dialog).getByRole("button", { name: "Save" }));

    const alert = await within(dialog).findByRole("alert");
    expect(
      within(alert).getByText(
        "This environment comes from a project deployment's environment label.",
      ),
    ).toBeInTheDocument();
    expect(within(alert).queryByRole("link")).toBeNull();
  });

  it("shows 'Only owners and admins can change agents.' for 403 role_forbidden on Save, Create and Remove", async () => {
    const user = userEvent.setup();
    renderAction();
    const dialog = await openDialog(user);
    mock.respond = (method) =>
      method === "PUT" || method === "POST"
        ? eeRefusal(
            403,
            "role_forbidden",
            "Forbidden for member role.",
            "Ask a workspace owner or admin to make this change.",
            "permission",
            { role: "member" },
          )
        : undefined;

    await user.click(within(dialog).getByRole("button", { name: "New agent" }));
    await user.type(
      within(dialog).getByRole("textbox", { name: "Agent name" }),
      "Member attempt",
    );
    await user.click(
      within(dialog).getByRole("button", { name: "Create agent" }),
    );
    const createAlert = await within(dialog).findByRole("alert");
    expect(
      within(createAlert).getByText("Only owners and admins can change agents."),
    ).toBeInTheDocument();
    expect(
      within(createAlert).queryByRole("button", { name: "Try again" }),
    ).toBeNull();

    await user.click(
      within(dialog).getByRole("radio", { name: "Ticket triage" }),
    );
    await user.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(writeCalls()).toHaveLength(2));
    const saveAlert = await within(dialog).findByRole("alert");
    expect(
      within(saveAlert).getByText("Only owners and admins can change agents."),
    ).toBeInTheDocument();
    expect(
      within(saveAlert).queryByRole("button", { name: "Try again" }),
    ).toBeNull();
  });

  it("shows 'Only owners and admins can change agents.' for 403 role_forbidden on Remove", async () => {
    const user = userEvent.setup();
    renderAction(attachedAgents());
    mock.respond = (method) =>
      method === "PUT"
        ? eeRefusal(
            403,
            "role_forbidden",
            "Forbidden.",
            "Ask a workspace owner or admin to make this change.",
            "permission",
            { role: "member" },
          )
        : undefined;

    await user.click(
      await screen.findByRole("button", { name: "Agent actions" }),
    );
    await user.click(
      screen.getByRole("menuitem", { name: "Remove from agent" }),
    );
    const confirm = await screen.findByRole("dialog", {
      name: "Remove from agent?",
    });
    await user.click(within(confirm).getByRole("button", { name: "Remove" }));

    const alert = await within(confirm).findByRole("alert");
    expect(
      within(alert).getByText("Only owners and admins can change agents."),
    ).toBeInTheDocument();
    expect(
      within(alert).queryByRole("button", { name: "Try again" }),
    ).toBeNull();
  });

  it("shows cause and next for EE 404 not_found envelope with no Try again", async () => {
    const user = userEvent.setup();
    renderAction();
    const dialog = await openDialog(user);
    mock.respond = (method) =>
      method === "PUT"
        ? eeRefusal(
            404,
            "not_found",
            "That agent is not in this workspace.",
            "Reload the agents list and choose again.",
            "not_found",
          )
        : undefined;

    await user.click(
      within(dialog).getByRole("radio", { name: "Ticket triage" }),
    );
    await user.click(within(dialog).getByRole("button", { name: "Save" }));

    const alert = await within(dialog).findByRole("alert");
    expect(
      within(alert).getByText("That agent is not in this workspace."),
    ).toBeInTheDocument();
    expect(
      within(alert).getByText("Reload the agents list and choose again."),
    ).toBeInTheDocument();
    expect(
      within(alert).queryByRole("button", { name: "Try again" }),
    ).toBeNull();
  });
});

describe("Role-based visibility", () => {
  it.each(["Owner", "Admin"])(
    "shows Add to agent and the Change/Remove menu for %s",
    async (role) => {
      auth.role = role;
      const { unmount } = renderAction();
      expect(
        await screen.findByRole("button", { name: "Add to agent" }),
      ).toBeInTheDocument();
      unmount();
      queryClient.clear();

      renderAction(attachedAgents());
      expect(
        await screen.findByRole("link", {
          name: "Agent: Ticket triage · staging",
        }),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "Agent actions" }),
      ).toBeInTheDocument();
    },
  );

  it.each(["Member", "Viewer", "workspace_admin", "workspace_member", undefined])(
    "hides Add to agent when unattached and hides the Change/Remove menu when attached for role %s",
    async (role) => {
      auth.role = role;
      const { unmount } = renderAction();
      await waitFor(() =>
        expect(mock.requests).toEqual([
          { method: "GET", path: "/workspace/agents" },
        ]),
      );
      await waitFor(() => expect(queryClient.isFetching()).toBe(0));
      expect(screen.queryByRole("button", { name: "Add to agent" })).toBeNull();
      unmount();
      queryClient.clear();

      renderAction(attachedAgents());
      const link = await screen.findByRole("link", {
        name: "Agent: Ticket triage · staging",
      });
      expect(link).toHaveAttribute("href", hrefOf(TRIAGE));
      expect(
        screen.queryByRole("button", { name: "Agent actions" }),
      ).toBeNull();
      expect(screen.queryByRole("button", { name: "Add to agent" })).toBeNull();
    },
  );
});

describe("Read shapes (POST 201 project '' and observeProjectId)", () => {
  it("lists a POST 201 agent with project '' and observeProjectId: null on every environment and attaches to it", async () => {
    const createdId = "agt_01JDFRESH0000000000000000A";
    const createdItem = agentItem({
      id: createdId,
      name: "Fresh agent",
      type: "workflow",
      project: "",
    });
    const attachedItem = agentItem({
      id: createdId,
      name: "Fresh agent",
      type: "workflow",
      project: "",
      envs: {
        dev: {
          observeProjectId: PROJECT,
          source: "observe",
          status: "none",
        },
      },
    });
    const user = userEvent.setup();
    renderAction();
    let stage = "initial";
    mock.respond = (method) => {
      if (method === "POST") {
        stage = "created";
        return [201, createdItem];
      }
      if (method === "PUT") {
        stage = "attached";
        return [200, attachedItem];
      }
      if (method === "GET" && stage === "attached") {
        return [200, { agents: [attachedItem, ...sampleAgents()] }];
      }
      return undefined;
    };

    const dialog = await openDialog(user);
    await user.click(within(dialog).getByRole("button", { name: "New agent" }));
    await user.type(
      within(dialog).getByRole("textbox", { name: "Agent name" }),
      "Fresh agent",
    );
    await user.click(
      within(dialog).getByRole("button", { name: "Create agent" }),
    );
    expect(
      await within(dialog).findByRole("radio", { name: "Fresh agent" }),
    ).toBeChecked();

    await user.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(
      await screen.findByRole("link", { name: "Agent: Fresh agent · dev" }),
    ).toHaveAttribute("href", hrefOf(createdId));
  });
});
