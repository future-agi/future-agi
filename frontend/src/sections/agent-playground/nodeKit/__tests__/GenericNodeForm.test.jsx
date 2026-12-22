/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { FormProvider, useForm } from "react-hook-form";
import { QueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import {
  render,
  screen,
  fireEvent,
  waitFor,
  within,
} from "src/utils/test-utils";
import GenericNodeForm from "../GenericNodeForm";
import { useNodeTemplateStore } from "../templateStore";
import { useAgentPlaygroundStore } from "../../store";
import { ALL_TEMPLATES, HTTP_TEMPLATE, outputPort } from "./fixtures";

const mockPartialUpdate = vi.fn();
const mockEnsureDraft = vi.fn();
let mockReadOnly = false;

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/api/agent-playground/agent-playground", () => ({
  useGetNodeTemplates: () => ({ data: [], isLoading: false }),
}));
vi.mock("src/utils/logger", () => ({
  default: { warn: vi.fn(), error: vi.fn(), info: vi.fn(), debug: vi.fn() },
}));
vi.mock("../../AgentBuilder/hooks/usePartialNodeUpdate", () => ({
  default: () => ({ partialUpdate: mockPartialUpdate, isPending: false }),
}));
vi.mock("../../AgentBuilder/saveDraftContext", () => ({
  useSaveDraftContext: () => ({ ensureDraft: mockEnsureDraft }),
}));
vi.mock("../../hooks/useCanEditAgent", () => ({
  default: () => ({ isReadOnly: mockReadOnly }),
}));

const defaults = HTTP_TEMPLATE.form.default_config;

function Harness({
  nodeType = "web_fetch",
  name = "fetch",
  config = defaults,
}) {
  const methods = useForm({
    defaultValues: { name, config: structuredClone(config) },
  });
  return (
    <FormProvider {...methods}>
      <GenericNodeForm nodeId="n1" nodeType={nodeType} />
    </FormProvider>
  );
}

let queryClient;
const renderForm = (props) => {
  queryClient = new QueryClient();
  vi.spyOn(queryClient, "invalidateQueries");
  return render(<Harness {...props} />, { queryClient });
};

const setupStore = () => {
  useNodeTemplateStore.setState({ templates: ALL_TEMPLATES, loaded: true });
  useAgentPlaygroundStore.setState({
    nodes: [
      {
        id: "n1",
        type: "web_fetch",
        position: { x: 0, y: 0 },
        data: {
          label: "fetch",
          node_template_id: "tpl-http",
          config: structuredClone(defaults),
          ports: [outputPort("body")],
        },
      },
      {
        id: "n2",
        type: "llm_prompt",
        position: { x: 300, y: 0 },
        data: { label: "other", ports: [outputPort("response")] },
      },
    ],
    edges: [{ id: "e1", source: "n1", target: "n2" }],
    selectedNode: { id: "n1" },
  });
};

beforeEach(() => {
  vi.clearAllMocks();
  mockReadOnly = false;
  mockEnsureDraft.mockResolvedValue(true);
  setupStore();
});

const node = () => useAgentPlaygroundStore.getState().getNodeById("n1");

describe("GenericNodeForm: HTTP-like template with no registry entries", () => {
  it("renders, edits and saves; ports come from the PATCH response", async () => {
    mockPartialUpdate.mockResolvedValue({
      id: "n1",
      ports: [
        { id: "p-status", display_name: "status", direction: "output" },
        { id: "p-body", display_name: "body", direction: "output" },
      ],
    });
    renderForm();

    expect(screen.getByLabelText(/^URL/)).toBeInTheDocument();
    expect(screen.getByLabelText("Body").tagName).toBe("TEXTAREA");
    expect(screen.getByLabelText("Timeout seconds")).toHaveValue(30);

    fireEvent.change(screen.getByLabelText(/^URL/), {
      target: { value: "https://api.test/{{Ask.response}}" },
    });
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /Method/ }));
    fireEvent.click(screen.getByRole("option", { name: "POST" }));
    fireEvent.click(screen.getByRole("button", { name: "Add header" }));
    const header = document.querySelector(
      '[data-field="config.headers.0.name"]',
    );
    fireEvent.change(within(header).getByLabelText("Name"), {
      target: { value: "Accept" },
    });
    expect(screen.getByText("Accept")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(mockPartialUpdate).toHaveBeenCalledTimes(1));
    expect(mockPartialUpdate).toHaveBeenCalledWith("n1", {
      label: "fetch",
      config: {
        method: "POST",
        url: "https://api.test/{{Ask.response}}",
        headers: [{ name: "Accept" }],
        timeout_seconds: 30,
      },
    });
    await waitFor(() =>
      expect(node().data.ports.map((p) => p.display_name)).toEqual([
        "status",
        "body",
      ]),
    );
    expect(node().data.config.method).toBe("POST");
    expect(queryClient.invalidateQueries).toHaveBeenCalledWith({
      queryKey: ["agent-playground", "possible-edge-mappings"],
    });
    expect(enqueueSnackbar).toHaveBeenCalledWith("Step saved", {
      variant: "success",
    });
    expect(useAgentPlaygroundStore.getState().selectedNode).toBeNull();
  });

  it("blocks save on schema errors and maps them to fields", async () => {
    renderForm();
    fireEvent.change(screen.getByLabelText("Timeout seconds"), {
      target: { value: "0" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(
      await screen.findByText("timeout_seconds must be at least 1"),
    ).toBeInTheDocument();
    expect(mockEnsureDraft).not.toHaveBeenCalled();
    expect(mockPartialUpdate).not.toHaveBeenCalled();
  });

  it("maps a backend 400 to fields, shows the rest on top and restores the node", async () => {
    mockPartialUpdate.mockRejectedValue({
      statusCode: 400,
      result: "Invalid config. url: must use https",
    });
    renderForm();
    fireEvent.change(screen.getByLabelText(/^URL/), {
      target: { value: "http://x" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByText("must use https")).toBeInTheDocument();
    expect(screen.getByText("Invalid config.")).toBeInTheDocument();
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Invalid config. url: must use https",
      { variant: "error" },
    );
    expect(node().data.config.url).toBe("");
    expect(node().data.ports.map((p) => p.display_name)).toEqual(["body"]);
  });

  it("rejects a duplicate node name", async () => {
    render(<Harness name="other" />, { queryClient: new QueryClient() });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(
      await screen.findByText("A node with this name already exists"),
    ).toBeInTheDocument();
    expect(mockEnsureDraft).not.toHaveBeenCalled();
  });

  it("lets the draft snapshot carry the change when a draft is created", async () => {
    mockEnsureDraft.mockResolvedValue("created");
    renderForm();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith("Step saved", {
        variant: "success",
      }),
    );
    expect(mockPartialUpdate).not.toHaveBeenCalled();
  });

  it("restores the node when the draft cannot be created", async () => {
    mockEnsureDraft.mockResolvedValue(false);
    renderForm({ name: "renamed" });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(mockEnsureDraft).toHaveBeenCalled());
    await waitFor(() => expect(node().data.label).toBe("fetch"));
    expect(mockPartialUpdate).not.toHaveBeenCalled();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("propagates a rename to downstream variables", async () => {
    mockPartialUpdate.mockResolvedValue({ id: "n1" });
    const spy = vi.spyOn(
      useAgentPlaygroundStore.getState(),
      "propagateVariableRename",
    );
    renderForm({ name: "fetch_v2" });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(spy).toHaveBeenCalledWith(
        "n1",
        "fetch",
        "fetch_v2",
        "body",
        "body",
      ),
    );
    expect(node().data.label).toBe("fetch_v2");
  });
});

describe("GenericNodeForm: states", () => {
  it("shows the reason for an unavailable template and no Save", () => {
    renderForm({ nodeType: "code_execution" });
    expect(screen.getByText("This step can't be edited")).toBeInTheDocument();
    expect(
      screen.getByText("Code execution is turned off on this deployment."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
  });

  it("shows a loader while templates load", () => {
    useNodeTemplateStore.setState({ templates: [], loaded: false });
    renderForm();
    expect(screen.getByRole("progressbar")).toHaveAttribute(
      "aria-busy",
      "true",
    );
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
    expect(screen.queryByLabelText(/^URL/)).toBeNull();
  });

  it("is read-only without edit permission", () => {
    mockReadOnly = true;
    renderForm();
    expect(screen.getByLabelText(/^URL/)).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
  });
});

describe("GenericNodeForm: drawer footer", () => {
  it("Discard puts an edited form back to the saved values", () => {
    renderForm({
      name: "saved fetch",
      config: { ...defaults, url: "https://saved.test/users" },
    });
    const url = screen.getByLabelText(/^URL/);
    expect(url).toHaveValue("https://saved.test/users");

    fireEvent.change(url, { target: { value: "https://edited.test" } });
    fireEvent.change(screen.getByLabelText(/^Name/), {
      target: { value: "renamed" },
    });
    expect(url).toHaveValue("https://edited.test");

    fireEvent.click(screen.getByRole("button", { name: "Discard" }));

    expect(screen.getByLabelText(/^URL/)).toHaveValue(
      "https://saved.test/users",
    );
    expect(screen.getByLabelText(/^Name/)).toHaveValue("saved fetch");
    expect(mockPartialUpdate).not.toHaveBeenCalled();
    expect(mockEnsureDraft).not.toHaveBeenCalled();
  });
});
