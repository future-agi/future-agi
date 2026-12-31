/* eslint-disable react/prop-types */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { FormProvider, useForm } from "react-hook-form";
import { enqueueSnackbar } from "notistack";
import HttpRequestNodeForm from "../HttpRequestNodeForm";
import { getDefaultValues } from "../../nodeFormUtils";
import SaveDraftProvider from "../../../SaveDraftProvider";
import { useAgentPlaygroundStore } from "../../../../store";
import { NODE_TYPES } from "../../../../utils/constants";

// Only the requests are replaced: the store, the draft creation and the PATCH
// payload are the real ones.
const mockCreateVersion = vi.fn();
const mockUpdateNode = vi.fn();

vi.mock("src/api/agent-playground/agent-playground", () => ({
  useSaveDraftVersion: () => ({ mutate: vi.fn() }),
  useCreateVersion: () => ({ mutate: mockCreateVersion }),
  useUpdateNode: () => ({ mutateAsync: mockUpdateNode, isPending: false }),
}));

vi.mock("../../../../hooks/useCanEditAgent", () => ({
  default: () => ({ canEditAgent: true, isReadOnly: false }),
}));

vi.mock("src/utils/logger", () => ({
  default: { error: vi.fn(), warn: vi.fn(), info: vi.fn(), debug: vi.fn() },
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const SAVED_CONFIG = {
  method: "POST",
  url: "https://api.example.com/users",
  headers: { Accept: "text/plain" },
  body: { name: "{{name}}" },
  auth: { type: "none" },
  timeout: 30,
  retries: 0,
};

const EDITED_CONFIG = {
  ...SAVED_CONFIG,
  url: "https://api.example.com/v2/users",
  headers: { Accept: "application/json" },
};

const SAVED_MESSAGE = ["HTTP request node saved", { variant: "success" }];

// NodeReadSerializer (futureagi/agent_playground/serializers/node.py) with
// PortReadSerializer (serializers/port.py).
const nodeAnswer = (node) => ({
  id: node.id,
  type: "atomic",
  name: node.name,
  config: node.config,
  position: { x: 0, y: 0 },
  node_template_id: "tpl-http",
  node_template_name: "http_request",
  ref_graph_version_id: null,
  ref_graph_name: null,
  ref_graph_id: null,
  prompt_template: null,
  node_connection: null,
  input_mappings: null,
  ports: [
    {
      id: "port-in",
      key: "custom",
      display_name: "name",
      direction: "input",
      data_schema: { type: "string" },
      required: true,
      default_value: null,
      metadata: {},
      ref_port_id: null,
    },
    {
      id: "port-out",
      key: "response",
      display_name: "response_1",
      direction: "output",
      data_schema: { type: "object" },
      required: true,
      default_value: null,
      metadata: {},
      ref_port_id: null,
    },
  ],
});

// GraphVersionDetailSerializer (serializers/graph_version.py), wrapped by
// create_response (futureagi/tfc/utils/general_methods.py).
const versionAnswer = (payload) => ({
  data: {
    status: true,
    result: {
      id: "version-2",
      version_number: 2,
      status: "draft",
      tags: [],
      commit_message: null,
      created_at: "2026-01-01T00:00:00Z",
      nodes: payload.nodes.map(nodeAnswer),
      node_connections: [],
    },
  },
});

// build_error_envelope (futureagi/tfc/utils/api_errors.py), as the request
// client rejects it (src/utils/axios.js).
const REFUSAL =
  "Invalid config at 'body': [1] is not of type 'string', 'object', 'null'";
const refusedAnswer = {
  status: false,
  type: "validation_error",
  code: "invalid",
  detail: REFUSAL,
  message: REFUSAL,
  error: REFUSAL,
  result: REFUSAL,
  statusCode: 400,
  transportCode: "ERR_BAD_REQUEST",
};

function seedAgent({ isDraft }) {
  const httpNode = {
    id: "http-1",
    type: NODE_TYPES.HTTP_REQUEST,
    position: { x: 0, y: 0 },
    data: {
      label: "create_user",
      node_template_id: "tpl-http",
      config: SAVED_CONFIG,
      ports: nodeAnswer({}).ports,
    },
  };
  useAgentPlaygroundStore.getState().reset();
  useAgentPlaygroundStore.setState({
    currentAgent: {
      id: "graph-1",
      version_id: "version-1",
      is_draft: isDraft,
    },
    nodes: [httpNode],
    edges: [],
    selectedNode: httpNode,
    // The drawer reports an edited form like this.
    _isNodeFormDirty: true,
  });
  return httpNode;
}

function Drawer({ node }) {
  const methods = useForm({ defaultValues: getDefaultValues(node) });
  return (
    <SaveDraftProvider>
      <FormProvider {...methods}>
        <HttpRequestNodeForm nodeId={node.id} />
      </FormProvider>
    </SaveDraftProvider>
  );
}

const openStep = (agent) => render(<Drawer node={seedAgent(agent)} />);

const type = (field, value) => fireEvent.change(field, { target: { value } });

const editUrlAndHeader = () => {
  type(screen.getByLabelText(/^URL/), EDITED_CONFIG.url);
  type(
    screen.getByPlaceholderText("Value or {{variable}}"),
    EDITED_CONFIG.headers.Accept,
  );
};

const pressSave = () =>
  fireEvent.click(screen.getByRole("button", { name: "Save" }));

const storedNode = () => useAgentPlaygroundStore.getState().nodes[0];

describe("HttpRequestNodeForm Save", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("puts the edit in the draft it creates from a saved agent", async () => {
    mockCreateVersion.mockImplementation(({ payload }, { onSuccess }) =>
      onSuccess(versionAnswer(payload)),
    );
    openStep({ isDraft: false });
    editUrlAndHeader();
    pressSave();

    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(...SAVED_MESSAGE),
    );
    expect(mockCreateVersion).toHaveBeenCalledTimes(1);
    const [{ graphId, payload }] = mockCreateVersion.mock.calls[0];
    expect(graphId).toBe("graph-1");
    expect(payload.nodes[0].config).toEqual(EDITED_CONFIG);
    expect(storedNode().data.config).toEqual(EDITED_CONFIG);

    // The draft has new node ids: a PATCH to the old one would answer 404.
    expect(payload.nodes[0].id).not.toBe("http-1");
    expect(mockUpdateNode).not.toHaveBeenCalled();
    // Saving is not discarding, so nothing asks to discard the edit.
    const { draftConfirmDialog, selectedNode } =
      useAgentPlaygroundStore.getState();
    expect(draftConfirmDialog.open).toBe(false);
    expect(selectedNode).toBeNull();
  });

  it("goes back to the saved settings when the draft is refused", async () => {
    mockCreateVersion.mockImplementation((_variables, { onError }) =>
      onError(refusedAnswer),
    );
    openStep({ isDraft: false });
    editUrlAndHeader();
    pressSave();

    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith("Failed to create draft", {
        variant: "error",
      }),
    );
    await waitFor(() => expect(storedNode().data.config).toEqual(SAVED_CONFIG));
    expect(enqueueSnackbar).not.toHaveBeenCalledWith(...SAVED_MESSAGE);
    expect(mockUpdateNode).not.toHaveBeenCalled();
  });

  describe("with a new name", () => {
    const condition = (left) => ({
      branches: [
        { id: "ok", conditions: [{ left, operator: "is_not_empty" }] },
      ],
    });
    // An If/Else step set up through the API that reads the answer.
    const addNextStep = () =>
      useAgentPlaygroundStore.setState((state) => ({
        nodes: [
          ...state.nodes,
          {
            id: "check-1",
            type: NODE_TYPES.CONDITIONAL,
            position: { x: 0, y: 0 },
            data: {
              label: "Check",
              node_template_id: "tpl-if",
              node_template_name: "conditional",
              config: condition("{{create_user.response_1.body}}"),
              ports: [],
            },
          },
        ],
        edges: [{ id: "e1", source: "http-1", target: "check-1" }],
      }));
    const nextConfig = () =>
      useAgentPlaygroundStore.getState().nodes[1].data.config;

    it("takes the next step along", async () => {
      mockCreateVersion.mockImplementation(({ payload }, { onSuccess }) =>
        onSuccess(versionAnswer(payload)),
      );
      openStep({ isDraft: false });
      addNextStep();
      type(screen.getByLabelText(/^Node Name/), "sign_up");
      pressSave();

      await waitFor(() =>
        expect(enqueueSnackbar).toHaveBeenCalledWith(...SAVED_MESSAGE),
      );
      const [{ payload }] = mockCreateVersion.mock.calls[0];
      expect(payload.nodes.map(({ name }) => name)).toEqual([
        "sign_up",
        "Check",
      ]);
      expect(payload.nodes[1].config).toEqual(
        condition("{{sign_up.response_1.body}}"),
      );
    });

    it("leaves the next step as it was when the save is refused", async () => {
      mockUpdateNode.mockRejectedValue(refusedAnswer);
      openStep({ isDraft: true });
      addNextStep();
      type(screen.getByLabelText(/^Node Name/), "sign_up");
      pressSave();

      await waitFor(() =>
        expect(enqueueSnackbar).toHaveBeenCalledWith(REFUSAL, {
          variant: "error",
        }),
      );
      expect(storedNode().data.label).toBe("create_user");
      expect(nextConfig()).toEqual(
        condition("{{create_user.response_1.body}}"),
      );
    });
  });

  it("updates the step in place when the agent is a draft", async () => {
    mockUpdateNode.mockImplementation(async ({ nodeId, data }) =>
      nodeAnswer({ id: nodeId, ...data }),
    );
    openStep({ isDraft: true });
    editUrlAndHeader();
    pressSave();

    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(...SAVED_MESSAGE),
    );
    expect(mockCreateVersion).not.toHaveBeenCalled();
    expect(mockUpdateNode).toHaveBeenCalledTimes(1);
    expect(mockUpdateNode).toHaveBeenCalledWith({
      graphId: "graph-1",
      versionId: "version-1",
      nodeId: "http-1",
      data: { name: "create_user", config: EDITED_CONFIG },
    });
    expect(storedNode().data.config).toEqual(EDITED_CONFIG);
  });

  it("goes back to the saved settings when the update is refused", async () => {
    mockUpdateNode.mockRejectedValue(refusedAnswer);
    openStep({ isDraft: true });
    type(screen.getByLabelText(/^Body/), "[1]");
    pressSave();

    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(REFUSAL, {
        variant: "error",
      }),
    );
    expect(storedNode().data.config).toEqual(SAVED_CONFIG);
    // The typed text stays in the form, so it can be corrected.
    expect(screen.getByLabelText(/^Body/)).toHaveValue("[1]");
    expect(enqueueSnackbar).not.toHaveBeenCalledWith(...SAVED_MESSAGE);
  });
});

describe("HttpRequestNodeForm session replay", () => {
  const BLOCKED = "[data-sentry-block].ph-no-capture";

  const openWithAuth = (auth) => {
    const node = seedAgent({ isDraft: true });
    const config = { ...SAVED_CONFIG, auth };
    render(<Drawer node={{ ...node, data: { ...node.data, config } }} />);
  };

  it("leaves out header values and the bearer token, not the other fields", () => {
    openWithAuth({ type: "bearer" });
    for (const field of [
      screen.getByPlaceholderText("Value or {{variable}}"),
      screen.getByLabelText(/^Bearer Token/),
    ]) {
      expect(field.closest(BLOCKED)).not.toBeNull();
    }
    for (const field of [
      screen.getByPlaceholderText("Key"),
      screen.getByLabelText(/^URL/),
    ]) {
      expect(field.closest("[data-sentry-block], .ph-no-capture")).toBeNull();
    }
  });

  it("leaves out the basic auth password", () => {
    openWithAuth({ type: "basic" });
    expect(screen.getByLabelText(/^Password/).closest(BLOCKED)).not.toBeNull();
  });
});

describe("HttpRequestNodeForm JSON body", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockUpdateNode.mockImplementation(async ({ nodeId, data }) =>
      nodeAnswer({ id: nodeId, ...data }),
    );
  });

  it("shows a stored JSON body as text and saves the edited JSON", async () => {
    openStep({ isDraft: true });
    const field = screen.getByLabelText(/^Body/);
    expect(field).toHaveValue('{\n  "name": "{{name}}"\n}');

    type(field, '{"name": "{{name}}", "role": "admin"}');
    pressSave();

    await waitFor(() => expect(mockUpdateNode).toHaveBeenCalledTimes(1));
    expect(mockUpdateNode.mock.calls[0][0].data.config.body).toEqual({
      name: "{{name}}",
      role: "admin",
    });
  });
});
