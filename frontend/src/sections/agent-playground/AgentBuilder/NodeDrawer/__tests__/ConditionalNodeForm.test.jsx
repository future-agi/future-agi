/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { FormProvider, useForm, Controller } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import ConditionalNodeForm from "../forms/ConditionalNodeForm";
import { conditionalNodeFormSchema } from "../forms/nodeFormSchemas";
import { getDefaultValues } from "../nodeFormUtils";
import { NODE_TYPES } from "../../../utils/constants";

const mockPartialUpdate = vi.fn();
const mockEnsureDraft = vi.fn();
const mockUpdateNodeData = vi.fn();
const mockClearSelectedNode = vi.fn();
const mockClearValidationErrorNode = vi.fn();
const mockEnqueueSnackbar = vi.fn();

vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => mockEnqueueSnackbar(...args),
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid={`icon-${icon}`} />,
}));

vi.mock("src/components/FormTextField/FormTextFieldV2", () => ({
  default: ({ control, fieldName, label, disabled }) => (
    <Controller
      control={control}
      name={fieldName}
      render={({ field, fieldState }) => (
        <div>
          <label htmlFor={fieldName}>{label}</label>
          <input
            id={fieldName}
            aria-label={label}
            disabled={disabled}
            {...field}
          />
          {fieldState.error && <span>{fieldState.error.message}</span>}
        </div>
      )}
    />
  ),
}));

vi.mock("../../../components/VariableAccessInfo", () => ({
  default: () => <div data-testid="variable-access-info" />,
}));

vi.mock("../../hooks/usePartialNodeUpdate", () => ({
  default: () => ({
    partialUpdate: mockPartialUpdate,
    isPending: false,
  }),
}));

vi.mock("../../saveDraftContext", () => ({
  useSaveDraftContext: () => ({
    ensureDraft: mockEnsureDraft,
  }),
}));

vi.mock("../../../hooks/useCanEditAgent", () => ({
  default: () => ({ canEditAgent: true, isReadOnly: false }),
}));

vi.mock("../../../store", () => ({
  useAgentPlaygroundStore: {
    getState: () => ({
      nodes: [{ id: "cond-1", data: { label: "route_ticket" } }],
    }),
  },
  useAgentPlaygroundStoreShallow: (selector) =>
    selector({
      updateNodeData: mockUpdateNodeData,
      clearSelectedNode: mockClearSelectedNode,
      clearValidationErrorNode: mockClearValidationErrorNode,
    }),
}));

const theme = createTheme({
  palette: {
    background: { neutral: "#f5f5f5" },
    status: {
      success: { bg: "#ecfdf5", fg: "#15803d", border: "#86efac" },
      neutral: { bg: "#f3f4f6", fg: "#4b5563" },
      danger: { fg: "#dc2626" },
    },
  },
});

function renderConditionalForm(initialConfig = {}) {
  const node = {
    id: "cond-1",
    type: NODE_TYPES.CONDITIONAL,
    data: {
      label: "route_ticket",
      config: initialConfig,
    },
  };

  function Wrapper() {
    const methods = useForm({
      defaultValues: getDefaultValues(node),
      resolver: zodResolver(conditionalNodeFormSchema),
    });

    return (
      <ThemeProvider theme={theme}>
        <FormProvider {...methods}>
          <ConditionalNodeForm nodeId="cond-1" />
        </FormProvider>
      </ThemeProvider>
    );
  }

  return render(<Wrapper />);
}

describe("ConditionalNodeForm", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockEnsureDraft.mockResolvedValue(true);
    mockPartialUpdate.mockResolvedValue({
      ports: [
        { id: "p-if", display_name: "if", direction: "output" },
        { id: "p-else", display_name: "else", direction: "output" },
      ],
    });
  });

  it("renders default If branch, fallback Else section, and output references", () => {
    renderConditionalForm();

    expect(screen.getByText("If")).toBeInTheDocument();
    expect(screen.getByText("Else")).toBeInTheDocument();
    expect(screen.getByText("Fallback path")).toBeInTheDocument();
    expect(screen.getByText("{{route_ticket.if}}")).toBeInTheDocument();
    expect(screen.getByText("{{route_ticket.else}}")).toBeInTheDocument();
  });

  it("adds and removes an Else if branch", async () => {
    const user = userEvent.setup();
    renderConditionalForm();

    await user.click(screen.getByRole("button", { name: /add else if/i }));

    expect(screen.getByText("Else if 1")).toBeInTheDocument();
    expect(screen.getByText("{{route_ticket.else_if_1}}")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Remove branch 2" }));
    expect(screen.queryByText("Else if 1")).not.toBeInTheDocument();
  });

  it("adds a condition, saves config to partialUpdate, and closes drawer", async () => {
    const user = userEvent.setup();
    renderConditionalForm();

    await user.click(screen.getByRole("button", { name: /add condition/i }));

    const leftInput = screen.getByLabelText("Branch 1 condition 1 variable");
    const rightInput = screen.getByLabelText("Branch 1 condition 1 value");
    fireEvent.change(leftInput, { target: { value: "{{node_1.status}}" } });
    fireEvent.change(rightInput, { target: { value: "approved" } });

    await user.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => {
      expect(mockPartialUpdate).toHaveBeenCalledWith("cond-1", {
        label: "route_ticket",
        config: {
          branches: [
            {
              id: "if",
              label: "If",
              logical_operator: "and",
              conditions: [
                {
                  left: "{{node_1.status}}",
                  operator: "==",
                  right: "approved",
                },
              ],
            },
          ],
        },
      });
    });

    expect(mockClearSelectedNode).toHaveBeenCalled();
  });

  it("hides right value input for unary operators", () => {
    renderConditionalForm({
      branches: [
        {
          id: "if",
          label: "Check empty",
          logical_operator: "and",
          conditions: [{ left: "{{node_1.error}}", operator: "is_empty" }],
        },
      ],
    });

    expect(
      screen.getByLabelText("Branch 1 condition 1 variable"),
    ).toBeInTheDocument();
    expect(
      screen.queryByLabelText("Branch 1 condition 1 value"),
    ).not.toBeInTheDocument();
  });

  it("preserves and saves templated branches and conditions with multi-reference operands", async () => {
    const user = userEvent.setup();
    renderConditionalForm({
      branches: [
        {
          id: "if",
          label: "Full name",
          logical_operator: "and",
          template_format: "mustache",
          conditions: [
            {
              left: "{{A.first}} {{A.last}}",
              operator: "==",
              right: "{{B.expected}}",
            },
            {
              left: "{{ A.score | int }}",
              operator: ">=",
              right: "10",
              template_format: "jinja2",
            },
          ],
        },
      ],
    });

    await user.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => {
      expect(mockPartialUpdate).toHaveBeenCalledWith("cond-1", {
        label: "route_ticket",
        config: {
          branches: [
            {
              id: "if",
              label: "Full name",
              logical_operator: "and",
              template_format: "mustache",
              conditions: [
                {
                  left: "{{A.first}} {{A.last}}",
                  operator: "==",
                  right: "{{B.expected}}",
                },
                {
                  left: "{{ A.score | int }}",
                  operator: ">=",
                  right: "10",
                  template_format: "jinja2",
                },
              ],
            },
          ],
        },
      });
    });
  });
});

describe("ConditionalNodeForm branch template format selector", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockEnsureDraft.mockResolvedValue(true);
    mockPartialUpdate.mockResolvedValue({ ports: [] });
  });

  it("blocks a multi-reference left when Plain, saves template_format after choosing Mustache, drops it after choosing Plain", async () => {
    const user = userEvent.setup();
    renderConditionalForm({
      branches: [
        {
          id: "if",
          label: "Full",
          logical_operator: "and",
          conditions: [
            { left: "{{A.first}} {{A.last}}", operator: "==", right: "x" },
          ],
        },
      ],
    });

    const selectInput = screen.getByLabelText("Branch 1 template format");
    expect(selectInput).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /^save$/i }));
    expect(
      await screen.findByText(
        "Left operand must be a variable reference like {{node.output}}",
      ),
    ).toBeInTheDocument();
    expect(mockPartialUpdate).not.toHaveBeenCalled();

    fireEvent.mouseDown(selectInput);
    await user.click(await screen.findByRole("option", { name: "Mustache" }));
    await user.click(screen.getByRole("button", { name: /^save$/i }));
    await waitFor(() => expect(mockPartialUpdate).toHaveBeenCalledTimes(1));
    const saved = mockPartialUpdate.mock.calls[0][1].config.branches[0];
    expect(saved.template_format).toBe("mustache");
    expect(saved.conditions[0].left).toBe("{{A.first}} {{A.last}}");

    fireEvent.mouseDown(selectInput);
    await user.click(await screen.findByRole("option", { name: "Jinja2" }));
    await user.click(screen.getByRole("button", { name: /^save$/i }));
    await waitFor(() => expect(mockPartialUpdate).toHaveBeenCalledTimes(2));
    expect(
      mockPartialUpdate.mock.calls[1][1].config.branches[0].template_format,
    ).toBe("jinja2");
  });

  it("Plain on a single-reference left saves without template_format", async () => {
    const user = userEvent.setup();
    renderConditionalForm({
      branches: [
        {
          id: "if",
          label: "S",
          logical_operator: "and",
          template_format: "mustache",
          conditions: [{ left: "{{A.x}}", operator: "==", right: "y" }],
        },
      ],
    });
    const selectInput = screen.getByLabelText("Branch 1 template format");
    fireEvent.mouseDown(selectInput);
    await user.click(await screen.findByRole("option", { name: "Plain variable" }));
    await user.click(screen.getByRole("button", { name: /^save$/i }));
    await waitFor(() => expect(mockPartialUpdate).toHaveBeenCalledTimes(1));
    const saved = mockPartialUpdate.mock.calls[0][1].config.branches[0];
    expect("template_format" in saved).toBe(false);
  });
});

