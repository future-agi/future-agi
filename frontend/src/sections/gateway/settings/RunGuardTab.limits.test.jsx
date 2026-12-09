import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen, waitFor, within } from "@testing-library/react";
import { palette } from "src/theme/palette";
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

const theme = createTheme({ palette: palette("light") });

const STORED = {
  routing: {
    default_strategy: "round-robin",
    agents: {
      default_model: "gpt-4o",
      envelopes: {
        defaults: { max_calls: 40, max_wall_ms: 60000 },
      },
    },
  },
};

const withOnBreach = (value) => ({
  routing: {
    ...STORED.routing,
    agents: {
      ...STORED.routing.agents,
      envelopes: { ...STORED.routing.agents.envelopes, on_breach: value },
    },
  },
});

const renderTab = (entry = "/dashboard/gateway/settings?tab=run-guard") =>
  render(
    <MemoryRouter initialEntries={[entry]}>
      <ThemeProvider theme={theme}>
        <QueryClientProvider
          client={
            new QueryClient({ defaultOptions: { queries: { retry: false } } })
          }
        >
          <RunGuardTab />
        </QueryClientProvider>
      </ThemeProvider>
    </MemoryRouter>,
  );

describe("Run guard limits", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.orgLevel = 8;
    h.config = STORED;
    axios.post.mockResolvedValue({
      data: { result: { gateway_synced: true } },
    });
  });

  it("saves the pause setting alone and keeps every other envelope field", async () => {
    const user = userEvent.setup();
    renderTab();
    await user.click(screen.getByLabelText("At the limit"));
    await user.click(screen.getByRole("option", { name: /Pause the run/ }));
    await user.click(screen.getByRole("button", { name: "Save limit" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post.mock.calls[0][1]).toEqual({
      routing: { agents: { envelopes: { on_breach: "pause" } } },
    });
  });

  it("offers stop, pause, warn and downgrade with stop as the default", async () => {
    const user = userEvent.setup();
    renderTab();
    const select = screen.getByLabelText("At the limit");
    expect(select).toHaveTextContent("Stop the run");
    await user.click(select);
    const names = screen.getAllByRole("option").map((o) => o.textContent);
    expect(names).toHaveLength(4);
    expect(names[0]).toMatch(/Stop the run/);
    expect(names[1]).toMatch(/Pause the run/);
    expect(names[2]).toMatch(/Warn only/);
    expect(names[3]).toMatch(/Downgrade/);
  });

  it("saves both the limit and the setting in one request", async () => {
    const user = userEvent.setup();
    renderTab();
    const field = screen.getByLabelText("Tool calls per run");
    await user.clear(field);
    await user.type(field, "10");
    await user.click(screen.getByLabelText("At the limit"));
    await user.click(screen.getByRole("option", { name: /Warn only/ }));
    await user.click(screen.getByRole("button", { name: "Save limit" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post.mock.calls[0][1]).toEqual({
      routing: {
        agents: {
          envelopes: { on_breach: "warn", defaults: { max_calls: 10 } },
        },
      },
    });
  });

  it("removes the saved limit with a null after confirmation", async () => {
    const user = userEvent.setup();
    renderTab();
    await user.click(screen.getByRole("button", { name: "Remove limit" }));
    expect(axios.post).not.toHaveBeenCalled();
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: /Remove/ }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post.mock.calls[0][1]).toEqual({
      routing: { agents: { envelopes: { defaults: { max_calls: null } } } },
    });
  });

  it("sends nothing when the removal is cancelled", async () => {
    const user = userEvent.setup();
    renderTab();
    await user.click(screen.getByRole("button", { name: "Remove limit" }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("hides Remove limit when no limit is saved", () => {
    h.config = { routing: { default_strategy: "round-robin" } };
    renderTab();
    expect(screen.queryByRole("button", { name: "Remove limit" })).toBeNull();
  });

  it("still refuses a value that is not a number", async () => {
    const user = userEvent.setup();
    renderTab();
    const field = screen.getByLabelText("Tool calls per run");
    await user.clear(field);
    await user.type(field, "abc");
    await user.click(screen.getByRole("button", { name: "Save limit" }));
    expect(
      screen.getByText("Enter a whole number, 0 or more (for example 50)."),
    ).toBeInTheDocument();
    expect(axios.post).not.toHaveBeenCalled();
  });

  it.each([
    [undefined, /run is stopped/i],
    ["stop", /run is stopped/i],
    ["pause", /run is paused/i],
    ["warn", /still served/i],
    ["downgrade", /refused, as with stop/i],
  ])("describes what happens at the limit for %s", (value, pattern) => {
    h.config = value === undefined ? STORED : withOnBreach(value);
    renderTab();
    expect(screen.getByTestId("run-guard-at-limit")).toHaveTextContent(pattern);
  });

  it("shows a member both values with no controls", () => {
    h.orgLevel = 3;
    h.config = withOnBreach("pause");
    renderTab();
    expect(screen.queryByLabelText("Tool calls per run")).toBeNull();
    expect(screen.queryByLabelText("At the limit")).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.getByText("40 tool calls per run.")).toBeInTheDocument();
    expect(screen.getByTestId("run-guard-on-breach-value")).toHaveTextContent(
      "Pause the run",
    );
    expect(screen.getByText(/Only an Owner or Admin can/)).toBeInTheDocument();
  });

  it("highlights the limit field for limit=max_calls", () => {
    renderTab("/dashboard/gateway/settings?tab=run-guard&limit=max_calls");
    expect(screen.getByTestId("run-guard-max-calls")).toHaveAttribute(
      "data-highlighted",
      "true",
    );
    expect(screen.getByTestId("run-guard-on-breach")).not.toHaveAttribute(
      "data-highlighted",
    );
    expect(screen.getByText("Named in the refusal")).toBeInTheDocument();
  });

  it("highlights the select for limit=on_breach", () => {
    renderTab("/dashboard/gateway/settings?tab=run-guard&limit=on_breach");
    expect(screen.getByTestId("run-guard-on-breach")).toHaveAttribute(
      "data-highlighted",
      "true",
    );
    expect(screen.getByTestId("run-guard-max-calls")).not.toHaveAttribute(
      "data-highlighted",
    );
  });

  it("highlights nothing without a limit parameter", () => {
    renderTab();
    expect(screen.queryByText("Named in the refusal")).toBeNull();
  });
});
