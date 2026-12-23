/* eslint-disable react/prop-types */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import SaveAgentDialog from "../SaveAgentDialog";
import { useAgentPlaygroundStore } from "../../store";
import { NODE_TYPES } from "../../utils/constants";
import { fToNow } from "src/utils/format-time";

const mockSaveAgent = vi.fn();
// Version details by id; an Error value makes that query fail.
let mockDetails = {};
const mockRefetch = vi.fn();
const mockDetailCalls = [];

vi.mock("src/api/agent-playground/agent-playground", () => ({
  useSaveDraftVersion: (options = {}) => ({
    mutate: (vars) => {
      mockSaveAgent(vars);
      options.onSuccess?.({
        data: {
          result: {
            id: "v-saved",
            version_number: 2,
            nodes: [],
            node_connections: [],
          },
        },
      });
    },
    isPending: false,
  }),
  useGetVersionDetail: (graphId, versionId, { enabled = true } = {}) => {
    mockDetailCalls.push({ versionId, enabled });
    const value = enabled && versionId ? mockDetails[versionId] : undefined;
    const isError = value instanceof Error;
    return {
      data: isError ? undefined : value,
      isFetching: false,
      isError,
      refetch: mockRefetch,
    };
  },
}));

vi.mock("../../hooks/useCanEditAgent", () => ({
  default: () => ({ canEditAgent: true, isReadOnly: false }),
}));

const mockRunWorkflow = vi.fn();
vi.mock("../../hooks/useWorkflowExecution", () => ({
  default: () => ({ runWorkflow: mockRunWorkflow }),
}));

vi.mock("../../utils/workflowValidation", () => ({
  validateGraphForSave: vi.fn(() => ({
    valid: true,
    invalidNodeIds: [],
    hasCycle: false,
    errors: [],
  })),
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/components/svg-color", () => ({
  default: () => <span data-testid="svg-icon" />,
}));

vi.mock("src/components/iconify", () => ({
  default: (props) => (
    <span data-testid="iconify-icon" data-icon={props.icon} />
  ),
}));

vi.mock("src/components/FormTextField/FormTextFieldV2", () => ({
  default: ({ label, fieldName, disabled }) => (
    <label>
      {label}
      <input aria-label={label} name={fieldName} disabled={disabled} />
    </label>
  ),
}));

const theme = createTheme();

function renderDialog() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <SaveAgentDialog />
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

function seedAgent({ isDraft = true } = {}) {
  useAgentPlaygroundStore.setState({
    openSaveAgentDialog: true,
    currentAgent: {
      id: "graph-1",
      name: "Untitled_1",
      version_id: "draft-1",
      version_name: "Version 2",
      is_draft: isDraft,
    },
    nodes: [
      {
        id: "n-prompt",
        type: NODE_TYPES.LLM_PROMPT,
        position: { x: 0, y: 0 },
        data: {
          label: "Prompt node",
          node_template_id: "tpl-prompt",
          config: {
            modelConfig: {
              model: "gpt-4",
              modelDetail: {
                modelName: "GPT-4",
                logoUrl: "",
                providers: "openai",
                isAvailable: true,
              },
              responseFormat: "text",
              toolChoice: "auto",
              tools: [],
            },
            messages: [
              {
                id: "msg-0",
                role: "system",
                content: [{ type: "text", text: "new instructions" }],
              },
            ],
          },
        },
      },
      {
        id: "n-research",
        type: NODE_TYPES.AGENT,
        position: { x: 400, y: 0 },
        data: {
          label: "Research Agent",
          ref_graph_version_id: "ref-1",
          config: { payload: { inputMappings: [] } },
          ports: [],
        },
      },
    ],
    edges: [{ id: "e1", source: "n-prompt", target: "n-research" }],
  });
}

describe("SaveAgentDialog changelog", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useAgentPlaygroundStore.getState().reset();
    mockSaveAgent.mockClear();
    mockDetailCalls.length = 0;
    const baseDetail = {
      id: "active-1",
      status: "active",
      nodes: [
        {
          id: "old-prompt",
          name: "Prompt node",
          type: "atomic",
          node_template_name: "llm_prompt",
          prompt_template: {
            model: "gpt-4",
            messages: [{ role: "system", content: "old instructions" }],
          },
        },
        {
          id: "old-research",
          name: "Research Agent",
          type: "subgraph",
          ref_graph_version_id: "ref-1",
        },
        {
          id: "old-output",
          name: "Output node",
          type: "atomic",
          node_template_name: "llm_prompt",
          prompt_template: { model: "gpt-4", messages: [] },
        },
      ],
      node_connections: [
        { source_node_id: "old-prompt", target_node_id: "old-research" },
      ],
    };
    const draftDetail = {
      id: "draft-1",
      status: "draft",
      base_version: { id: "active-1", version_number: 1 },
      nodes: [
        {
          id: "n-prompt",
          name: "Prompt node",
          type: "atomic",
          node_template_name: "llm_prompt",
          prompt_template: {
            model: "gpt-4",
            messages: [{ role: "system", content: "new instructions" }],
          },
        },
        {
          id: "n-research",
          name: "Research Agent",
          type: "subgraph",
          ref_graph_version_id: "ref-1",
        },
      ],
      node_connections: [
        { source_node_id: "n-prompt", target_node_id: "n-research" },
      ],
    };
    // An older version the "latest saved" guess would have picked.
    const newerActive = { ...baseDetail, id: "active-2", nodes: [] };
    mockDetails = {
      "active-1": baseDetail,
      "active-2": newerActive,
      "draft-1": draftDetail,
    };
    seedAgent();
  });

  it("shows changelog and code tabs under the commit field", () => {
    renderDialog();
    expect(screen.getByTestId("save-agent-diff-tabs")).toBeInTheDocument();
    expect(screen.getByTestId("save-agent-tab-changelog")).toBeInTheDocument();
    expect(screen.getByTestId("save-agent-tab-code")).toBeInTheDocument();
    expect(screen.getByLabelText("Commit message")).toBeInTheDocument();
  });

  it("lists created, updated, deleted, and unchanged nodes", () => {
    renderDialog();
    expect(
      screen.getByTestId("save-changelog-badge-Prompt node"),
    ).toHaveTextContent("Updated");
    expect(
      screen.getByTestId("save-changelog-badge-Research Agent"),
    ).toHaveTextContent("No changes");
    expect(
      screen.getByTestId("save-changelog-badge-Output node"),
    ).toHaveTextContent("Deleted");
  });

  it("keeps unchanged nodes visible", () => {
    renderDialog();
    expect(
      screen.getByTestId("save-changelog-row-Research Agent"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("save-changelog-badge-Research Agent"),
    ).toHaveTextContent("No changes");
  });

  it("switches to the code tab with copy, download, and line totals", () => {
    renderDialog();
    fireEvent.click(screen.getByTestId("save-agent-tab-code"));
    expect(screen.getByTestId("save-code-tab")).toBeInTheDocument();
    expect(screen.getByTestId("save-code-filename")).toHaveTextContent(
      "untitled-1-agent.json",
    );
    expect(screen.getByTestId("save-code-copy")).toBeInTheDocument();
    expect(screen.getByTestId("save-code-download")).toBeInTheDocument();
    expect(screen.getByTestId("save-code-added-total").textContent).toMatch(
      /^\+\d+ lines$/,
    );
    expect(screen.getByTestId("save-code-removed-total").textContent).toMatch(
      /^-\d+ lines$/,
    );
    expect(screen.getByTestId("save-code-original")).toBeInTheDocument();
    expect(screen.getByTestId("save-code-modified")).toBeInTheDocument();
  });

  it("times each row by the version's created_at", () => {
    mockDetails["draft-1"] = {
      ...mockDetails["draft-1"],
      created_at: "2026-01-02T00:00:00Z",
      updated_at: "2026-06-01T00:00:00Z",
    };
    mockDetails["active-1"] = {
      ...mockDetails["active-1"],
      created_at: "2025-01-01T00:00:00Z",
    };
    renderDialog();
    expect(
      screen.getByTestId("save-changelog-row-Prompt node"),
    ).toHaveTextContent(fToNow("2026-01-02T00:00:00Z"));
    expect(
      screen.getByTestId("save-changelog-row-Research Agent"),
    ).toHaveTextContent(fToNow("2025-01-01T00:00:00Z"));
    expect(
      screen.getByTitle(`Version created ${fToNow("2026-01-02T00:00:00Z")}`),
    ).toBeInTheDocument();
  });

  it("expands an updated row to its list of changes", () => {
    renderDialog();
    expect(
      screen.queryByTestId("save-changelog-changes-Prompt node"),
    ).not.toBeInTheDocument();
    const toggle = screen.getByTestId("save-changelog-toggle-Prompt node");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(
      screen.getByTestId("save-changelog-changes-Prompt node"),
    ).toHaveTextContent("Prompt instructions changed");
    expect(
      screen.queryByTestId("save-changelog-toggle-Research Agent"),
    ).not.toBeInTheDocument();
  });

  it("shows each row's node-type icon", () => {
    mockDetails["draft-1"] = {
      ...mockDetails["draft-1"],
      nodes: [
        ...mockDetails["draft-1"].nodes,
        {
          id: "n-http",
          name: "Fetch weather",
          type: "atomic",
          node_template_name: "http_request",
          config: { url: "https://example.com" },
        },
      ],
    };
    renderDialog();
    expect(
      screen.getByTestId("save-changelog-icon-Fetch weather"),
    ).toHaveAttribute("data-node-type", NODE_TYPES.HTTP_REQUEST);
    expect(
      screen.getByTestId("save-changelog-icon-Research Agent"),
    ).toHaveAttribute("data-node-type", NODE_TYPES.AGENT);
    expect(
      screen.getByTestId("save-changelog-icon-Prompt node"),
    ).toHaveAttribute("data-node-type", NODE_TYPES.LLM_PROMPT);
  });

  it("titles the code columns as in the design", () => {
    renderDialog();
    fireEvent.click(screen.getByTestId("save-agent-tab-code"));
    expect(screen.getByTestId("save-code-original")).toHaveTextContent(
      "ORIGINAL DEFINITION",
    );
    expect(screen.getByTestId("save-code-modified")).toHaveTextContent(
      "MODIFIED (CURRENT DRAFT)",
    );
  });

  it("shows a connections row for a connection-only change", () => {
    const base = mockDetails["active-1"];
    mockDetails["draft-1"] = {
      ...mockDetails["draft-1"],
      nodes: base.nodes,
      node_connections: [
        { source_node_id: "old-prompt", target_node_id: "old-output" },
      ],
    };
    renderDialog();
    fireEvent.click(screen.getByTestId("save-agent-tab-code"));
    const row = screen.getByTestId("save-code-connection-stats");
    expect(row).toHaveTextContent("Connections");
    expect(row).toHaveTextContent("+1");
    expect(row).toHaveTextContent("-1");
    expect(
      screen.getByTestId("save-code-node-stats-Prompt node"),
    ).toHaveTextContent("0");
  });

  it("hides the connections row when no connection changed", () => {
    renderDialog();
    fireEvent.click(screen.getByTestId("save-agent-tab-code"));
    expect(
      screen.getByTestId("save-code-node-stats-Output node"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("save-code-connection-stats"),
    ).not.toBeInTheDocument();
  });

  it("diffs the draft against its base_version, not the latest version", () => {
    renderDialog();
    const fetched = mockDetailCalls
      .filter((call) => call.enabled)
      .map((call) => call.versionId);
    expect(fetched).toContain("active-1");
    expect(fetched).not.toContain("active-2");
  });

  it("shows no earlier version when the draft has no base", () => {
    mockDetails["draft-1"] = {
      ...mockDetails["draft-1"],
      base_version: null,
    };
    renderDialog();
    expect(screen.getByTestId("save-agent-diff-no-base")).toHaveTextContent(
      "No earlier version to compare",
    );
    expect(screen.queryByTestId("save-changelog-list")).not.toBeInTheDocument();
  });

  it("shows preview unavailable with a retry when the base fails to load", () => {
    mockDetails["active-1"] = new Error("boom");
    renderDialog();
    expect(screen.getByTestId("save-agent-diff-error")).toHaveTextContent(
      "Preview unavailable",
    );
    expect(screen.queryByText("Created")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /retry/i }));
    expect(mockRefetch).toHaveBeenCalled();
  });

  it("compares a saved version with itself", () => {
    seedAgent({ isDraft: false });
    useAgentPlaygroundStore.setState((state) => ({
      currentAgent: { ...state.currentAgent, version_id: "active-1" },
    }));
    renderDialog();
    expect(
      screen.getByTestId("save-changelog-badge-Prompt node"),
    ).toHaveTextContent("No changes");
  });

  it("does not fetch while closed", () => {
    useAgentPlaygroundStore.setState({ openSaveAgentDialog: false });
    renderDialog();
    expect(mockDetailCalls.every((call) => !call.enabled)).toBe(true);
  });

  it("saves a draft with the same payload shape as before", async () => {
    renderDialog();
    fireEvent.submit(document.querySelector("form"));
    await waitFor(() => expect(mockSaveAgent).toHaveBeenCalled());
    expect(mockSaveAgent.mock.calls[0][0]).toEqual({
      graphId: "graph-1",
      versionId: "draft-1",
      payload: { status: "active" },
    });
  });

  it("copies the current definition JSON", async () => {
    const writeText = vi.fn().mockResolvedValue();
    Object.assign(navigator, { clipboard: { writeText } });
    renderDialog();
    fireEvent.click(screen.getByTestId("save-agent-tab-code"));
    fireEvent.click(screen.getByTestId("save-code-copy"));
    await waitFor(() => expect(writeText).toHaveBeenCalled());
    expect(writeText.mock.calls[0][0]).toContain("Prompt node");
  });

  it("downloads the current definition JSON", () => {
    const createObjectURL = vi.fn(() => "blob:mock");
    const revokeObjectURL = vi.fn();
    globalThis.URL.createObjectURL = createObjectURL;
    globalThis.URL.revokeObjectURL = revokeObjectURL;
    const click = vi.fn();
    const originalCreate = document.createElement.bind(document);
    vi.spyOn(document, "createElement").mockImplementation((tag) => {
      const el = originalCreate(tag);
      if (tag === "a") {
        el.click = click;
      }
      return el;
    });

    renderDialog();
    fireEvent.click(screen.getByTestId("save-agent-tab-code"));
    fireEvent.click(screen.getByTestId("save-code-download"));
    expect(createObjectURL).toHaveBeenCalled();
    expect(click).toHaveBeenCalled();
  });
});
