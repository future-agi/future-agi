import { describe, it, expect, beforeEach, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import AgentConstraintsTab from "../AgentConstraintsTab";
import { DEFAULT_EPOCH_CONSTRAINTS } from "../agentConstraints";

const axiosGet = vi.fn();
const axiosPut = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args: unknown[]) => axiosGet(...args),
    put: (...args: unknown[]) => axiosPut(...args),
  },
  endpoints: {
    agentDefinitions: {
      detail: (id: string) => `/simulate/agent-definitions/${id}/`,
      edit: (id: string) => `/simulate/agent-definitions/${id}/edit/`,
      codeTree: (id: string, versionId: string) =>
        `/simulate/agent-definitions/${id}/versions/${versionId}/code/tree/`,
      versionValues: (id: string, versionId: string) =>
        `/simulate/agent-definitions/${id}/versions/${versionId}/values/`,
      storedAgent: (id: string, versionId: string) =>
        `/simulate/agent-definitions/${id}/versions/${versionId}/agent/`,
    },
    develop: {
      modelList: "/model-hub/api/models_list/",
    },
  },
}));

const authState = vi.hoisted(() => ({
  role: "Owner",
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: authState.role }),
}));

const BASE_CODE_AGENT = {
  id: "agent-1",
  agent_name: "Support Bot",
  agent_kind: "source",
  agent_type: "text",
  source: "github",
  provider: null,
  model: "openai/gpt-4o-mini",
  active_version: { id: "ver-1", version_number: 1 },
  version_count: 1,
  environment_count: 2,
  tested_by_environment: true,
  observability_enabled: true,
  connected: true,
  epoch_constraints: null,
  must_pass_summary: {
    total: 9,
    environments: [
      { id: "env-1", name: "Checkout QA", count: 6 },
      { id: "env-2", name: "Refund Policy", count: 3 },
    ],
  },
};

const CODE_TREE_RESPONSE = {
  subfolder: "",
  files: [
    { path: "agent.py", size: 120 },
    { path: "prompts/system.md", size: 80 },
    { path: "src/billing.py", size: 240 },
  ],
  truncated: false,
};

const EMPTY_VERSION_VALUES = {
  names: [],
  missing_required_names: [],
  required_choices: [],
  missing_required_choices: [],
  made_by_environment: [],
};

const EMPTY_MODEL_CATALOG = {
  count: 0,
  next: null,
  previous: null,
  results: [],
};

type ModelCatalogMock =
  | Record<string, unknown>
  | ((config?: { params?: Record<string, unknown> }) => Promise<{
      data: unknown;
    }>);

function serveAgent(
  overrides: Record<string, unknown> = {},
  codeTree: unknown = CODE_TREE_RESPONSE,
  versionValues: unknown = EMPTY_VERSION_VALUES,
  storedAgent: unknown = null,
  modelCatalog: ModelCatalogMock = EMPTY_MODEL_CATALOG,
) {
  let current: Record<string, unknown> = { ...BASE_CODE_AGENT, ...overrides };
  axiosGet.mockImplementation(
    (url: string, config?: { params?: Record<string, unknown> }) => {
      if (url.includes("/code/tree/")) {
        return Promise.resolve({ data: codeTree });
      }
      if (url.includes("/values/")) {
        return Promise.resolve({ data: { result: versionValues } });
      }
      if (url.includes("/agent/")) {
        return Promise.resolve({ data: { result: storedAgent } });
      }
      if (url.includes("/models_list/")) {
        if (typeof modelCatalog === "function") {
          return (
            modelCatalog as (cfg?: {
              params?: Record<string, unknown>;
            }) => Promise<{ data: unknown }>
          )(config);
        }
        return Promise.resolve({ data: modelCatalog });
      }
      return Promise.resolve({ data: { result: current } });
    },
  );
  axiosPut.mockImplementation((_url: string, body: Record<string, unknown>) => {
    const patch = body.epoch_constraints as Record<string, unknown> | null;
    if (patch === null) {
      current = {
        ...current,
        epoch_constraints: DEFAULT_EPOCH_CONSTRAINTS,
      };
    } else {
      const existing = (current.epoch_constraints ??
        DEFAULT_EPOCH_CONSTRAINTS) as unknown as Record<string, unknown>;
      current = {
        ...current,
        epoch_constraints: {
          ...existing,
          ...patch,
        },
      };
    }
    return Promise.resolve({
      data: { message: "Agent updated", agent: current },
    });
  });
}

function renderTab(agentId = "agent-1") {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <SnackbarProvider>
        <MemoryRouter
          initialEntries={[
            `/dashboard/agents/connected/${agentId}/constraints`,
          ]}
        >
          <Routes>
            <Route
              path="/dashboard/agents/connected/:agentId/constraints"
              element={<AgentConstraintsTab />}
            />
          </Routes>
        </MemoryRouter>
      </SnackbarProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  axiosGet.mockReset();
  axiosPut.mockReset();
  authState.role = "Owner";
});

describe("AgentConstraintsTab", () => {
  it("renders safe defaults (Prompt and Tools only), unavailable Skills/Memory, never-edited line, and must-pass links", async () => {
    serveAgent();
    renderTab();

    await screen.findByTestId("tab-constraints");

    expect(
      screen.getByRole("checkbox", { name: "Prompt may change" }),
    ).toBeChecked();
    expect(
      screen.getByRole("checkbox", { name: "Tools may change" }),
    ).toBeChecked();
    expect(
      screen.getByRole("checkbox", { name: "Settings may change" }),
    ).not.toBeChecked();
    expect(
      screen.getByRole("checkbox", { name: "Code may change" }),
    ).not.toBeChecked();

    expect(screen.getByText(/Skills, Memory/)).toBeInTheDocument();
    expect(
      screen.getByText(/Epochs can't change this yet/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Evaluators, Hidden scenarios, Frozen world inputs/),
    ).toBeInTheDocument();

    expect(screen.getByTestId("constraints-must-pass-total")).toHaveTextContent(
      "9",
    );
    expect(screen.getByText(/9 across 2 environments/)).toBeInTheDocument();
    const checkoutLink = screen.getByRole("link", { name: "Checkout QA" });
    expect(checkoutLink).toHaveAttribute(
      "href",
      "/dashboard/simulate/environments/env-1?tab=scenarios",
    );

    // At safe defaults, Reset button stays hidden.
    expect(screen.queryByTestId("constraints-reset-defaults")).toBeNull();
  });

  it("shows guardrails as a Rule, Applies to and State table", async () => {
    serveAgent();
    renderTab();

    const table = await screen.findByRole("table", { name: "Guardrails" });
    expect(
      within(table)
        .getAllByRole("columnheader")
        .map((cell) => cell.textContent),
    ).toEqual(["Rule", "Applies to", "State"]);

    const modelRow = within(table).getByTestId("guardrail-row-model");
    expect(modelRow).toHaveTextContent("Stays openai/gpt-4o-mini");
    expect(within(modelRow).getAllByRole("cell")[0]).toHaveTextContent(
      /^Model switches$/,
    );
    expect(
      within(modelRow).getByRole("button", { name: "Locked" }),
    ).toHaveAttribute("aria-pressed", "true");

    const mustPassRow = within(table).getByTestId("guardrail-row-must-pass");
    expect(mustPassRow).toHaveTextContent("Must-pass scenarios");
    const mustPassCells = within(mustPassRow).getAllByRole("cell");
    expect(mustPassCells[0]).toHaveTextContent(/^2 environments$/);
    expect(
      within(mustPassCells[1]).getByTestId("constraints-must-pass-total"),
    ).toHaveTextContent(/^9$/);
    expect(mustPassCells[1]).toHaveTextContent(/^9 marked$/);
    expect(
      within(table).getByTestId("guardrail-detail-must-pass"),
    ).toHaveTextContent("Checkout QA");
  });

  it("keeps Show all on the must-pass environments in the guardrails table", async () => {
    const user = userEvent.setup();
    serveAgent({
      must_pass_summary: {
        total: 5,
        environments: [1, 2, 3, 4, 5].map((n) => ({
          id: `env-${n}`,
          name: `Env ${n}`,
          count: 1,
        })),
      },
    });
    renderTab();

    const detail = await screen.findByTestId("guardrail-detail-must-pass");
    expect(within(detail).queryByRole("link", { name: "Env 5" })).toBeNull();
    await user.click(
      within(detail).getByRole("button", { name: "Show all 5" }),
    );
    expect(
      within(detail).getByRole("link", { name: "Env 5" }),
    ).toBeInTheDocument();
    await user.click(
      within(detail).getByRole("button", { name: "Show fewer" }),
    );
    expect(within(detail).queryByRole("link", { name: "Env 5" })).toBeNull();
  });

  it("shows no must-pass detail row when no environment tests the agent", async () => {
    serveAgent({ must_pass_summary: { total: 0, environments: [] } });
    renderTab();

    const row = await screen.findByTestId("guardrail-row-must-pass");
    const cells = within(row).getAllByRole("cell");
    expect(cells[0]).toHaveTextContent(/^No environments yet$/);
    expect(cells[1]).toHaveTextContent(/^None marked$/);
    expect(screen.queryByTestId("guardrail-detail-must-pass")).toBeNull();
  });

  it("auto-saves surface toggle and lets the user reset to safe defaults", async () => {
    const user = userEvent.setup();
    serveAgent();
    renderTab();

    const toolsSwitch = await screen.findByRole("checkbox", {
      name: "Tools may change",
    });
    await user.click(toolsSwitch);

    await waitFor(() => expect(axiosPut).toHaveBeenCalledTimes(1));
    expect(axiosPut).toHaveBeenCalledWith(
      "/simulate/agent-definitions/agent-1/edit/",
      { epoch_constraints: { surfaces: ["prompt"] } },
    );

    const resetBtn = await screen.findByTestId("constraints-reset-defaults");
    await user.click(resetBtn);

    await waitFor(() => expect(axiosPut).toHaveBeenCalledTimes(2));
    expect(axiosPut).toHaveBeenLastCalledWith(
      "/simulate/agent-definitions/agent-1/edit/",
      { epoch_constraints: null },
    );
  });

  it("applies consecutive edits cleanly from the {message, agent} PUT response before background refetch resolves", async () => {
    const user = userEvent.setup();
    let current: Record<string, unknown> = { ...BASE_CODE_AGENT };
    let getCount = 0;
    axiosGet.mockImplementation((url: string) => {
      if (url.includes("/code/tree/")) {
        return Promise.resolve({ data: CODE_TREE_RESPONSE });
      }
      getCount += 1;
      if (getCount === 1) {
        return Promise.resolve({ data: { result: current } });
      }
      // Keep background invalidation GETs pending so consecutive edits must rely on setQueryData.
      return new Promise(() => {});
    });
    axiosPut.mockImplementation(
      (_url: string, body: Record<string, unknown>) => {
        const patch = body.epoch_constraints as Record<string, unknown>;
        const existing = (current.epoch_constraints ??
          DEFAULT_EPOCH_CONSTRAINTS) as unknown as Record<string, unknown>;
        current = {
          ...current,
          epoch_constraints: { ...existing, ...patch },
        };
        return Promise.resolve({
          data: { message: "Agent updated", agent: current },
        });
      },
    );

    renderTab();
    const toolsToggle = await screen.findByRole("checkbox", {
      name: "Tools may change",
    });
    await user.click(toolsToggle);
    await waitFor(() => expect(toolsToggle).not.toBeChecked());

    await user.click(
      screen.getByRole("checkbox", { name: "Settings may change" }),
    );
    await waitFor(() => expect(axiosPut).toHaveBeenCalledTimes(2));
    expect(axiosPut).toHaveBeenLastCalledWith(
      "/simulate/agent-definitions/agent-1/edit/",
      { epoch_constraints: { surfaces: ["prompt", "settings"] } },
    );
  });

  it("protects and unprotects files from the version's code tree (files only)", async () => {
    const user = userEvent.setup();
    serveAgent();
    renderTab();

    await screen.findByTestId("protected-files-picker");
    const picker = within(screen.getByTestId("protected-files-picker"));
    await user.click(await picker.findByRole("combobox"));

    expect(
      await screen.findByRole("option", { name: "src/billing.py" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: "prompts/system.md" }),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("option", { name: "src/billing.py" }));

    await waitFor(() =>
      expect(axiosPut).toHaveBeenCalledWith(
        "/simulate/agent-definitions/agent-1/edit/",
        { epoch_constraints: { locked_paths: ["src/billing.py"] } },
      ),
    );

    const chip = await screen.findByTestId(
      "protected-file-chip-src/billing.py",
    );
    await user.click(within(chip).getByTestId("CancelIcon"));

    await waitFor(() =>
      expect(axiosPut).toHaveBeenLastCalledWith(
        "/simulate/agent-definitions/agent-1/edit/",
        { epoch_constraints: { locked_paths: [] } },
      ),
    );
  });

  it("switches model policy to Approved list, keeps current model locked, and adds an approved model", async () => {
    const user = userEvent.setup();
    serveAgent();
    renderTab();

    await screen.findByTestId("tab-constraints");
    await user.click(screen.getByRole("button", { name: "Approved list" }));

    await waitFor(() =>
      expect(axiosPut).toHaveBeenCalledWith(
        "/simulate/agent-definitions/agent-1/edit/",
        { epoch_constraints: { model: { mode: "approved", approved: [] } } },
      ),
    );

    await screen.findByTestId("constraints-approved-models");
    const addInput = screen.getByLabelText("Add an approved model");
    await user.type(addInput, "openai/gpt-4o{Enter}");

    await waitFor(() =>
      expect(axiosPut).toHaveBeenLastCalledWith(
        "/simulate/agent-definitions/agent-1/edit/",
        {
          epoch_constraints: {
            model: { mode: "approved", approved: ["openai/gpt-4o"] },
          },
        },
      ),
    );
  });

  it("keeps a typed model in the list when unticked so it can be ticked again, and only deletes it on explicit remove", async () => {
    const user = userEvent.setup();
    serveAgent();
    renderTab();

    await screen.findByTestId("tab-constraints");
    await user.click(screen.getByRole("button", { name: "Approved list" }));
    await screen.findByTestId("constraints-approved-models");

    const addInput = screen.getByLabelText("Add an approved model");
    await user.type(addInput, "ft:gpt-4o-mini:acme{Enter}");

    const typedChip = await screen.findByTestId(
      "approved-model-chip-ft:gpt-4o-mini:acme",
    );

    // Untick: stays in list, approved becomes empty.
    await user.click(typedChip);
    await waitFor(() =>
      expect(axiosPut).toHaveBeenLastCalledWith(
        "/simulate/agent-definitions/agent-1/edit/",
        { epoch_constraints: { model: { mode: "approved", approved: [] } } },
      ),
    );
    expect(
      screen.getByTestId("approved-model-chip-ft:gpt-4o-mini:acme"),
    ).toBeInTheDocument();

    // Tick again: re-approves the same typed model without retyping.
    await user.click(
      screen.getByTestId("approved-model-chip-ft:gpt-4o-mini:acme"),
    );
    await waitFor(() =>
      expect(axiosPut).toHaveBeenLastCalledWith(
        "/simulate/agent-definitions/agent-1/edit/",
        {
          epoch_constraints: {
            model: { mode: "approved", approved: ["ft:gpt-4o-mini:acme"] },
          },
        },
      ),
    );

    // Explicit remove deletes it from both the approved list and the UI.
    await user.click(
      within(
        screen.getByTestId("approved-model-chip-ft:gpt-4o-mini:acme"),
      ).getByTestId("CancelIcon"),
    );
    await waitFor(() =>
      expect(axiosPut).toHaveBeenLastCalledWith(
        "/simulate/agent-definitions/agent-1/edit/",
        { epoch_constraints: { model: { mode: "approved", approved: [] } } },
      ),
    );
    expect(
      screen.queryByTestId("approved-model-chip-ft:gpt-4o-mini:acme"),
    ).toBeNull();
  });

  it("keeps a server-loaded custom approved model visible when unticked and syncs provider-prefixed names by modelKey", async () => {
    const user = userEvent.setup();
    serveAgent({
      model: "openai/gpt-4o-mini",
      epoch_constraints: {
        ...DEFAULT_EPOCH_CONSTRAINTS,
        model: {
          mode: "approved",
          approved: ["ft:server-loaded:v1", "openai/gpt-4o"],
        },
      },
    });
    renderTab();

    await screen.findByTestId("constraints-approved-models");
    // Prefixed current model deduplicates against bare suggested gpt-4o-mini.
    expect(
      screen.getByTestId("approved-model-chip-openai/gpt-4o-mini"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("approved-model-chip-gpt-4o-mini")).toBeNull();

    // Unticking a server-loaded custom model keeps it visible in the list.
    const serverChip = screen.getByTestId(
      "approved-model-chip-ft:server-loaded:v1",
    );
    await user.click(serverChip);
    await waitFor(() =>
      expect(axiosPut).toHaveBeenLastCalledWith(
        "/simulate/agent-definitions/agent-1/edit/",
        {
          epoch_constraints: {
            model: { mode: "approved", approved: ["openai/gpt-4o"] },
          },
        },
      ),
    );
    expect(
      screen.getByTestId("approved-model-chip-ft:server-loaded:v1"),
    ).toBeInTheDocument();
  });

  it("suggests models for each provider detected from the agent's scan and keys", async () => {
    const user = userEvent.setup();
    serveAgent(
      { model: "openai/gpt-4o-mini" },
      CODE_TREE_RESPONSE,
      {
        ...EMPTY_VERSION_VALUES,
        names: [
          {
            name: "OPENAI_API_KEY",
            required: true,
            made_by_environment: false,
            provider_key: true,
          },
          {
            name: "ANTHROPIC_API_KEY",
            required: false,
            made_by_environment: false,
            provider_key: true,
          },
        ],
      },
      null,
    );
    renderTab();

    await screen.findByTestId("tab-constraints");
    await user.click(screen.getByRole("button", { name: "Approved list" }));

    expect(
      await screen.findByTestId("approved-model-chip-gpt-4.1"),
    ).toBeInTheDocument();
    expect(
      await screen.findByTestId("approved-model-chip-claude-sonnet-4"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("approved-model-chip-gemini-2.5-pro"),
    ).toBeNull();
  });

  it("queries llm models with limit 200, keeps only available chat rows grouped by providers, and filters out mixed-mode rows", async () => {
    serveAgent(
      {
        model: "openai/gpt-4o-mini",
        epoch_constraints: {
          ...DEFAULT_EPOCH_CONSTRAINTS,
          model: { mode: "approved", approved: [] },
        },
      },
      CODE_TREE_RESPONSE,
      {
        ...EMPTY_VERSION_VALUES,
        names: [
          {
            name: "OPENAI_API_KEY",
            required: true,
            made_by_environment: false,
            provider_key: true,
          },
          {
            name: "GROQ_API_KEY",
            required: false,
            made_by_environment: false,
            provider_key: true,
          },
        ],
      },
      null,
      (config) => {
        const params = config?.params ?? {};
        if (params.model_type !== "llm" || Number(params.limit ?? 10) <= 10) {
          return Promise.resolve({
            data: {
              count: 2,
              next: null,
              previous: null,
              results: [
                {
                  model_name: "gpt-4o-transcribe",
                  providers: "openai",
                  is_available: true,
                  type: "audio_transcription",
                },
                {
                  model_name: "tts-1",
                  providers: "openai",
                  is_available: true,
                  type: "audio",
                },
              ],
            },
          });
        }
        return Promise.resolve({
          data: {
            count: 6,
            next: null,
            previous: null,
            results: [
              {
                model_name: "gpt-4o-transcribe",
                providers: "openai",
                is_available: true,
                type: "audio_transcription",
              },
              {
                model_name: "tts-1",
                providers: "openai",
                is_available: true,
                type: "audio",
              },
              {
                model_name: "gpt-5.4-preview",
                providers: "openai",
                is_available: true,
                type: "chat",
              },
              {
                model_name: "gpt-5-unavailable",
                providers: "openai",
                is_available: false,
                type: "chat",
              },
              {
                model_name: "llama-3.3-70b-versatile",
                providers: "groq",
                is_available: true,
                type: "chat",
              },
              {
                model_name: "claude-sonnet-4-6",
                providers: "anthropic",
                is_available: true,
                type: "chat",
              },
            ],
          },
        });
      },
    );
    renderTab();

    expect(
      await screen.findByTestId("approved-model-chip-gpt-5.4-preview"),
    ).toBeInTheDocument();
    expect(
      await screen.findByTestId("approved-model-chip-llama-3.3-70b-versatile"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("approved-model-chip-gpt-4o-transcribe"),
    ).toBeNull();
    expect(screen.queryByTestId("approved-model-chip-tts-1")).toBeNull();
    expect(
      screen.queryByTestId("approved-model-chip-gpt-5-unavailable"),
    ).toBeNull();
    expect(
      screen.queryByTestId("approved-model-chip-claude-sonnet-4-6"),
    ).toBeNull();

    expect(axiosGet).toHaveBeenCalledWith(
      "/model-hub/api/models_list/",
      expect.objectContaining({
        params: { model_type: "llm", limit: 200 },
      }),
    );
  });

  it("pages through next catalog pages while available llm rows remain", async () => {
    serveAgent(
      {
        model: "openai/gpt-4o-mini",
        epoch_constraints: {
          ...DEFAULT_EPOCH_CONSTRAINTS,
          model: { mode: "approved", approved: [] },
        },
      },
      CODE_TREE_RESPONSE,
      EMPTY_VERSION_VALUES,
      null,
      (config) => {
        const page = Number(config?.params?.page ?? 1);
        if (page === 1) {
          return Promise.resolve({
            data: {
              count: 3,
              next: "/model-hub/api/models_list/?model_type=llm&limit=200&page=2",
              previous: null,
              results: [
                {
                  model_name: "gpt-5.4-page1",
                  providers: "openai",
                  is_available: true,
                  type: "chat",
                },
              ],
            },
          });
        }
        return Promise.resolve({
          data: {
            count: 3,
            next: null,
            previous: "/model-hub/api/models_list/?model_type=llm&limit=200",
            results: [
              {
                model_name: "gpt-5.4-page2",
                providers: "openai",
                is_available: true,
                type: "chat",
              },
              {
                model_name: "gpt-5-unavailable",
                providers: "openai",
                is_available: false,
                type: "chat",
              },
            ],
          },
        });
      },
    );
    renderTab();

    expect(
      await screen.findByTestId("approved-model-chip-gpt-5.4-page1"),
    ).toBeInTheDocument();
    expect(
      await screen.findByTestId("approved-model-chip-gpt-5.4-page2"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("approved-model-chip-gpt-5-unavailable"),
    ).toBeNull();
    expect(axiosGet).toHaveBeenCalledWith(
      "/model-hub/api/models_list/",
      expect.objectContaining({
        params: { model_type: "llm", limit: 200, page: 2 },
      }),
    );
  });

  it("keeps a static suggestion visible when unticked while the org catalog is still pending", async () => {
    const user = userEvent.setup();
    let resolveCatalog!: (value: { data: unknown }) => void;
    serveAgent(
      {
        model: "openai/gpt-4o-mini",
        epoch_constraints: {
          ...DEFAULT_EPOCH_CONSTRAINTS,
          model: { mode: "approved", approved: ["gpt-4.1"] },
        },
      },
      CODE_TREE_RESPONSE,
      EMPTY_VERSION_VALUES,
      null,
      () =>
        new Promise<{ data: unknown }>((resolve) => {
          resolveCatalog = resolve;
        }),
    );
    renderTab();

    const staticChip = await screen.findByTestId("approved-model-chip-gpt-4.1");
    await user.click(staticChip);

    await waitFor(() =>
      expect(axiosPut).toHaveBeenLastCalledWith(
        "/simulate/agent-definitions/agent-1/edit/",
        { epoch_constraints: { model: { mode: "approved", approved: [] } } },
      ),
    );

    await waitFor(() => expect(resolveCatalog).toBeDefined());
    resolveCatalog({
      data: {
        count: 1,
        next: null,
        previous: null,
        results: [
          {
            model_name: "gpt-5.4-preview",
            providers: "openai",
            is_available: true,
            type: "chat",
          },
        ],
      },
    });

    expect(
      await screen.findByTestId("approved-model-chip-gpt-5.4-preview"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("approved-model-chip-gpt-4.1"),
    ).toBeInTheDocument();
  });

  it("warns when a typed model name does not match a known model for the detected provider", async () => {
    const user = userEvent.setup();
    serveAgent({ model: "openai/gpt-4o-mini" });
    renderTab();

    await screen.findByTestId("tab-constraints");
    await user.click(screen.getByRole("button", { name: "Approved list" }));
    await screen.findByTestId("constraints-approved-models");

    const addInput = screen.getByLabelText("Add an approved model");
    await user.type(addInput, "gpt-4o-typpo");

    const warning = await screen.findByTestId(
      "constraints-unknown-model-warning",
    );
    expect(warning).toHaveTextContent(/gpt-4o-typpo/);
    expect(warning).toHaveTextContent(/OpenAI/);

    // Still allows adding as free-text fallback and keeps warning visible.
    await user.keyboard("{Enter}");
    await waitFor(() =>
      expect(axiosPut).toHaveBeenLastCalledWith(
        "/simulate/agent-definitions/agent-1/edit/",
        {
          epoch_constraints: {
            model: { mode: "approved", approved: ["gpt-4o-typpo"] },
          },
        },
      ),
    );
    expect(
      screen.getByTestId("constraints-unknown-model-warning"),
    ).toHaveTextContent(/gpt-4o-typpo/);

    // Explicit remove clears the warning.
    await user.click(
      within(
        screen.getByTestId("approved-model-chip-gpt-4o-typpo"),
      ).getByTestId("CancelIcon"),
    );
    await waitFor(() =>
      expect(
        screen.queryByTestId("constraints-unknown-model-warning"),
      ).toBeNull(),
    );
  });

  it("renders read-only banner and disables controls for hosted agents", async () => {
    serveAgent({
      agent_kind: null,
      agent_type: "voice",
      source: "vapi",
      provider: "vapi",
      active_version: null,
    });
    renderTab();

    const banner = await screen.findByTestId("constraints-readonly-banner");
    expect(banner).toHaveTextContent(/Built on Vapi/i);
    expect(
      screen.queryByRole("checkbox", { name: "Prompt may change" }),
    ).toBeNull();
    expect(screen.getByRole("button", { name: "Locked" })).toBeDisabled();
    expect(axiosPut).not.toHaveBeenCalled();
  });

  it("shows the managed banner and disables controls for an agent an environment manages", async () => {
    serveAgent({ managed_by_environment: true });
    renderTab();

    const banner = await screen.findByTestId("constraints-readonly-banner");
    expect(banner).toHaveTextContent(
      "An environment manages this agent; change it from there.",
    );
    expect(
      screen.getByRole("checkbox", { name: "Prompt may change" }),
    ).toBeDisabled();
    expect(screen.getByRole("button", { name: "Locked" })).toBeDisabled();
    expect(screen.queryByTestId("constraints-reset-defaults")).toBeNull();
    expect(axiosPut).not.toHaveBeenCalled();
  });

  it("disables controls when the user lacks update permission", async () => {
    authState.role = "Viewer";
    serveAgent();
    renderTab();

    await screen.findByTestId("tab-constraints");
    expect(
      screen.getByRole("checkbox", { name: "Prompt may change" }),
    ).toBeDisabled();
    expect(screen.getByRole("button", { name: "Locked" })).toBeDisabled();
    expect(axiosPut).not.toHaveBeenCalled();
  });
});
