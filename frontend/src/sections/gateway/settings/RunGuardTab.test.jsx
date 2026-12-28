import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "src/utils/test-utils";
import RunGuardTab from "./RunGuardTab";

const h = vi.hoisted(() => ({ orgLevel: 8, config: null }));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: h.orgLevel }),
}));
vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn(), get: vi.fn() },
  endpoints: {
    gateway: {
      orgConfig: { active: "/agentcc/org-configs/active/" },
      config: (id) => `/agentcc/gateways/${id}/config/`,
      updateConfig: (id) => `/agentcc/gateways/${id}/update-config/`,
    },
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-1" }),
}));
vi.mock("../providers/hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({ data: h.config, isLoading: false, error: null }),
}));

import axios from "src/utils/axios";

const STORED = {
  routing: {
    default_strategy: "round-robin",
    agents: {
      default_model: "gpt-4o",
      envelopes: {
        on_breach: "pause",
        defaults: { max_calls: 40, max_wall_ms: 60000 },
      },
    },
  },
};

const renderTab = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <RunGuardTab />
    </QueryClientProvider>,
  );

describe("Run guard limit", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.orgLevel = 8;
    h.config = STORED;
    axios.post.mockResolvedValue({
      data: { result: { gateway_synced: true } },
    });
  });

  it("saves max_calls through the update-config request and touches no other field", async () => {
    const user = userEvent.setup();
    renderTab();
    const field = screen.getByLabelText("Tool calls per run");
    expect(field).toHaveValue("40");
    await user.clear(field);
    await user.type(field, "75");
    await user.click(screen.getByRole("button", { name: "Save limit" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    const [url, body] = axios.post.mock.calls[0];
    expect(url).toBe("/agentcc/gateways/gw-1/update-config/");
    expect(body).toEqual({
      routing: { agents: { envelopes: { defaults: { max_calls: 75 } } } },
    });
    expect(JSON.stringify(body)).not.toContain("null");
    expect(JSON.stringify(body)).not.toContain("on_breach");
    expect(JSON.stringify(body)).not.toContain("max_wall_ms");
  });

  it("saves a first limit when the org config holds no envelopes yet", async () => {
    h.config = { routing: { default_strategy: "round-robin" } };
    const user = userEvent.setup();
    renderTab();
    await user.type(screen.getByLabelText("Tool calls per run"), "5");
    await user.click(screen.getByRole("button", { name: "Save limit" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post.mock.calls[0][1]).toEqual({
      routing: { agents: { envelopes: { defaults: { max_calls: 5 } } } },
    });
  });

  it.each([["-3"], ["2.5"], ["abc"], [""]])(
    "refuses %j with a message and sends nothing",
    async (text) => {
      const user = userEvent.setup();
      renderTab();
      const field = screen.getByLabelText("Tool calls per run");
      await user.clear(field);
      if (text) await user.type(field, text);
      await user.click(screen.getByRole("button", { name: "Save limit" }));
      expect(
        screen.getByText("Enter a whole number, 0 or more (for example 50)."),
      ).toBeInTheDocument();
      expect(axios.post).not.toHaveBeenCalled();
    },
  );

  it("explains that 0 refuses new runs", async () => {
    const user = userEvent.setup();
    renderTab();
    const field = screen.getByLabelText("Tool calls per run");
    await user.clear(field);
    await user.type(field, "0");
    expect(screen.getByText(/new runs are refused/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Save limit" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(
      axios.post.mock.calls[0][1].routing.agents.envelopes.defaults.max_calls,
    ).toBe(0);
  });

  describe("when someone else changes the settings during an edit", () => {
    const guard = (version, max_calls, on_breach) => ({
      version,
      routing: {
        agents: { envelopes: { on_breach, defaults: { max_calls } } },
      },
    });
    const limit = (max_calls) => ({
      agents: { envelopes: { defaults: { max_calls } } },
    });
    const field = () => screen.getByLabelText("Tool calls per run");
    const saveAs = async (user, text) => {
      await user.clear(field());
      await user.type(field(), text);
      await user.click(screen.getByRole("button", { name: "Save limit" }));
    };

    it("sends only the changed field, against the settings the edit started from", async () => {
      h.config = guard(3, 40, "pause");
      const user = userEvent.setup();
      renderTab();
      await user.clear(field());
      h.config = guard(4, 40, "warn");
      await user.type(field(), "75");
      await user.click(screen.getByRole("button", { name: "Save limit" }));
      await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
      expect(axios.post.mock.lastCall[1]).toEqual({
        routing: limit(75),
        expected_version: 3,
      });
    });

    it("shows the new settings after a refusal, and a second try keeps them", async () => {
      h.config = guard(3, 40, "pause");
      const user = userEvent.setup();
      renderTab();
      axios.post.mockImplementationOnce(async () => {
        h.config = guard(4, 60, "warn");
        throw Object.assign(new Error("refused"), { statusCode: 409 });
      });
      await saveAs(user, "75");
      await waitFor(() => expect(field()).toHaveValue("60"));
      expect(screen.getByRole("combobox")).toHaveTextContent("Warn only");

      await saveAs(user, "75");
      await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(2));
      expect(axios.post.mock.lastCall[1]).toEqual({
        routing: limit(75),
        expected_version: 4,
      });
    });
  });

  it("shows a member the value read-only and who can change it", () => {
    h.orgLevel = 3;
    renderTab();
    expect(screen.queryByLabelText("Tool calls per run")).toBeNull();
    expect(screen.queryByRole("button", { name: "Save limit" })).toBeNull();
    expect(screen.getByText("40 tool calls per run.")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Only an Owner or Admin can change the run guard limit, in Gateway > Settings > Run guard. Ask an Owner or Admin of this organization.",
      ),
    ).toBeInTheDocument();
  });
});
