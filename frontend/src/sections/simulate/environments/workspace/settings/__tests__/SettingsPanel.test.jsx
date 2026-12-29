import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import SettingsPanel from "../SettingsPanel";
import { harnessEnvironmentKey } from "src/api/simulate-environments/environment";

// The rename mutation is stubbed so we can assert what it's called with without
// hitting the network.
const mutate = vi.fn();
const updateEgressMutate = vi.fn();
const updateProdMutate = vi.fn();
vi.mock("src/api/simulate-environments/environments", () => ({
  useRenameEnvironment: () => ({ mutate, isPending: false }),
  useUpdateEnvironmentEgressDomains: () => ({
    mutate: updateEgressMutate,
    isPending: false,
  }),
}));
vi.mock("src/api/simulate-environments/evidenceSources", () => ({
  useUpdateWorkspaceProductionScenarios: () => ({
    mutate: updateProdMutate,
    isPending: false,
  }),
}));

// §6 detail example (settings.agent has all three env-var groups).
const DETAIL = {
  id: "env-1",
  overview: { id: "env-1", name: "Ride booking" },
  settings: {
    workspace_id: "ws-1",
    allow_production_scenarios: true,
    agent: {
      connector: "livekit",
      config: {
        agent_name: "my-agent",
        livekit_url: "wss://acme.livekit.cloud",
      },
      secret_refs: [
        "DEEPGRAM_API_KEY",
        "LIVEKIT_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS_JSON",
      ],
      secrets: ["DEEPGRAM_API_KEY", "LIVEKIT_API_KEY"],
      credential_files: [
        { environment_name: "GOOGLE_APPLICATION_CREDENTIALS_JSON" },
      ],
    },
  },
};

const env = { id: "env-1", name: "job-derived-name" };

function renderPanel({
  backed = true,
  locked = false,
  seedDetail = true,
  detail = DETAIL,
} = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  if (seedDetail) client.setQueryData(harnessEnvironmentKey("env-1"), detail);
  render(
    <QueryClientProvider client={client}>
      <SettingsPanel env={env} backed={backed} locked={locked} />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  mutate.mockClear();
  updateEgressMutate.mockClear();
  updateProdMutate.mockClear();
});

describe("SettingsPanel — layout", () => {
  it("opens on its content, with no heading repeating the tab", () => {
    renderPanel();
    expect(screen.queryByText(/How this environment was built/)).toBeNull();
    expect(screen.getByText("Environment info")).toBeInTheDocument();
  });
});

describe("SettingsPanel — environment variables (§11, read-only)", () => {
  it("renders secrets + config in the flat env-vars list with a kind chip", () => {
    renderPanel();
    expect(screen.getByText("DEEPGRAM_API_KEY")).toBeInTheDocument();
    expect(screen.getByText("agent_name")).toBeInTheDocument();
    expect(screen.getByText("my-agent")).toBeInTheDocument();

    // Env-vars chips: two secrets, two config. Credential files are NOT here.
    expect(screen.getAllByText("Secret")).toHaveLength(2);
    expect(screen.getAllByText("Config")).toHaveLength(2);
  });

  it("lists a code agent's declared tools by name, never as [object Object]", () => {
    renderPanel({
      detail: {
        ...DETAIL,
        settings: {
          agent: {
            connector: "mcp_client",
            config: {
              name: "northwind-support-agent",
              tools: [
                { name: "lookup_order", description: "", parameters: {} },
                { name: "start_return", description: "", parameters: {} },
              ],
            },
            secret_refs: [],
            secrets: [],
          },
        },
      },
    });
    expect(screen.getByText("lookup_order, start_return")).toBeInTheDocument();
    expect(screen.queryByText(/\[object Object\]/)).toBeNull();
  });

  it("puts credential files in their own section, not the env-vars list", () => {
    renderPanel();
    expect(screen.getByText("Credential files")).toBeInTheDocument();
    expect(
      screen.getByText("GOOGLE_APPLICATION_CREDENTIALS_JSON"),
    ).toBeInTheDocument();
    // A file is not an env variable — one File chip, in its own section.
    expect(screen.getAllByText("File")).toHaveLength(1);
  });

  it("masks secret values and keeps the lists read-only", () => {
    renderPanel();
    // Two secrets are masked; the two config values show in clear.
    expect(screen.getAllByText("••••••••••••")).toHaveLength(2);
    // Only config values can be copied.
    expect(
      screen.getByRole("button", { name: "Copy agent_name" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Copy DEEPGRAM_API_KEY" }),
    ).toBeNull();
    // No reveal / add / delete / version affordances.
    expect(screen.queryByRole("button", { name: /^Add$/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /New version/ })).toBeNull();
    expect(screen.queryByText("Run defaults")).toBeNull();
    expect(screen.queryByText("Build arguments")).toBeNull();
  });

  it("shows an empty note when no variables were recorded", () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    client.setQueryData(harnessEnvironmentKey("env-1"), {
      id: "env-1",
      overview: { name: "Empty env" },
      settings: { agent: {} },
    });
    render(
      <QueryClientProvider client={client}>
        <SettingsPanel env={env} backed locked={false} />
      </QueryClientProvider>,
    );
    expect(screen.getByText(/No variables were recorded/)).toBeInTheDocument();
  });
});

describe("SettingsPanel — rename (§8)", () => {
  it("seeds the field from the §6 name and keeps Save disabled until it changes", () => {
    renderPanel();
    const input = screen.getByRole("textbox", { name: "Environment name" });
    expect(input).toHaveValue("Ride booking");

    const save = screen.getByRole("button", { name: /^Rename$/ });
    expect(save).toBeDisabled();

    fireEvent.change(input, { target: { value: "Ride booking — voice" } });
    expect(save).toBeEnabled();
  });

  it("rejects a blank name without calling the mutation", async () => {
    renderPanel();
    const input = screen.getByRole("textbox", { name: "Environment name" });
    fireEvent.change(input, { target: { value: "   " } });
    fireEvent.click(screen.getByRole("button", { name: /^Rename$/ }));
    expect(await screen.findByText("Name can't be blank.")).toBeInTheDocument();
    expect(mutate).not.toHaveBeenCalled();
  });

  it("calls the rename mutation with a trimmed name on a valid save", async () => {
    renderPanel();
    fireEvent.change(
      screen.getByRole("textbox", { name: "Environment name" }),
      {
        target: { value: "  New name  " },
      },
    );
    fireEvent.click(screen.getByRole("button", { name: /^Rename$/ }));
    await waitFor(() => expect(mutate).toHaveBeenCalledTimes(1));
    expect(mutate.mock.calls[0][0]).toEqual({ id: "env-1", name: "New name" });
  });
});

describe("SettingsPanel — additional egress domains", () => {
  it("seeds existing domains and saves normalized hostnames via PATCH mutation", async () => {
    renderPanel({
      detail: {
        ...DETAIL,
        settings: {
          ...DETAIL.settings,
          security: { allowed_egress_domains: ["api.acme.com"] },
        },
      },
    });

    const input = screen.getByRole("textbox", {
      name: "Additional egress domains",
    });
    expect(input).toHaveValue("api.acme.com");

    const saveBtn = screen.getByRole("button", { name: /^Save domains$/ });
    expect(saveBtn).toBeDisabled();

    fireEvent.change(input, {
      target: { value: "API.Acme.com, turn.acme.com." },
    });
    expect(saveBtn).toBeEnabled();
    fireEvent.click(saveBtn);

    await waitFor(() => expect(updateEgressMutate).toHaveBeenCalledTimes(1));
    expect(updateEgressMutate.mock.calls[0][0]).toEqual({
      id: "env-1",
      allowedEgressDomains: ["api.acme.com", "turn.acme.com"],
    });
  });

  it("rejects malformed hostnames inline without calling the mutation", async () => {
    renderPanel();
    const input = screen.getByRole("textbox", {
      name: "Additional egress domains",
    });
    fireEvent.change(input, {
      target: { value: "https://api.acme.com" },
    });
    fireEvent.click(screen.getByRole("button", { name: /^Save domains$/ }));

    expect(
      await screen.findByText(/Enter public hostnames only/),
    ).toBeInTheDocument();
    expect(updateEgressMutate).not.toHaveBeenCalled();
  });
});

describe("SettingsPanel — Scenarios from production (E9)", () => {
  it("lets a workspace admin toggle Scenarios from production", () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canEdit: true,
      canRun: true,
      canUnlockVersion: true,
    });
    renderPanel();
    const toggle = screen.getByRole("checkbox", {
      name: "Allow scenarios from production",
    });
    expect(toggle).toBeChecked();
    expect(toggle).toBeEnabled();
    fireEvent.click(toggle);
    expect(updateProdMutate).toHaveBeenCalledWith({
      workspaceId: "ws-1",
      allowProductionScenarios: false,
    });
  });

  it("disables the toggle for non-admin editors", () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canEdit: true,
      canRun: true,
      canUnlockVersion: false,
    });
    renderPanel();
    const toggle = screen.getByRole("checkbox", {
      name: "Allow scenarios from production",
    });
    expect(toggle).toBeDisabled();
    vi.mocked(useSimulationAccess).mockReturnValue({
      canEdit: true,
      canRun: true,
      canUnlockVersion: true,
    });
  });
});

describe("SettingsPanel — as a Viewer", () => {
  it("shows the name read-only, with Rename locked", () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canEdit: false,
      canRun: false,
    });
    renderPanel();

    const input = screen.getByRole("textbox", { name: "Environment name" });
    expect(input).toHaveAttribute("readonly");
    expect(screen.getByRole("button", { name: /^Rename$/ })).toBeDisabled();
    const egressInput = screen.getByRole("textbox", {
      name: "Additional egress domains",
    });
    expect(egressInput).toHaveAttribute("readonly");
    expect(
      screen.getByRole("button", { name: /^Save domains$/ }),
    ).toBeDisabled();
    vi.mocked(useSimulationAccess).mockReturnValue({
      canEdit: true,
      canRun: true,
    });
  });
});

describe("SettingsPanel — non-backed", () => {
  it("shows neither the rename field nor env vars for a non-backed env", () => {
    renderPanel({ backed: false, seedDetail: false });
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.queryByText("Secrets")).toBeNull();
    expect(
      screen.getByText(/Settings appear once this environment has been built/),
    ).toBeInTheDocument();
  });
});
