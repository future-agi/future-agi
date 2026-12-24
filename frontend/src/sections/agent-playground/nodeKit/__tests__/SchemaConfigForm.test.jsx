/* eslint-disable react/prop-types */
import React, { useEffect } from "react";
import { describe, it, expect, vi, afterEach } from "vitest";
import { FormProvider, useForm } from "react-hook-form";
import { render, screen, fireEvent, within } from "src/utils/test-utils";
import SchemaConfigForm from "../SchemaConfigForm";
import { registerAction, unregisterAction } from "../actions";
import { HTTP_TEMPLATE } from "./fixtures";

vi.mock("src/utils/logger", () => ({
  default: { warn: vi.fn(), error: vi.fn(), info: vi.fn(), debug: vi.fn() },
}));

let form;
function Harness({ schema, uiSchema, config, disabled, errors }) {
  const methods = useForm({ defaultValues: { config } });
  form = methods;
  useEffect(() => {
    Object.entries(errors ?? {}).forEach(([name, message]) =>
      methods.setError(name, { message }),
    );
  }, [errors, methods]);
  return (
    <FormProvider {...methods}>
      <SchemaConfigForm
        schema={schema}
        uiSchema={uiSchema}
        disabled={disabled}
        nodeId="n1"
      />
    </FormProvider>
  );
}

const renderForm = (props) => render(<Harness {...props} />);
const config = () => form.getValues("config");

afterEach(() => unregisterAction("test-action"));

describe("SchemaConfigForm: built-in widgets", () => {
  const schema = {
    type: "object",
    properties: {
      name: { type: "string", title: "Name" },
      notes: { type: "string" },
      count: { type: "integer", title: "Count" },
      enabled: { type: "boolean", title: "Enabled" },
      mode: { enum: ["a", "b"], enumNames: ["Alpha", "Beta"], title: "Mode" },
      side: { enum: ["l", "r"], title: "Side" },
      extra: { type: "object", title: "Extra" },
    },
  };
  const uiSchema = {
    notes: { "ui:widget": "textarea", "ui:title": "Notes" },
    side: { "ui:widget": "segmented" },
  };

  it("renders and edits each widget", () => {
    renderForm({
      schema,
      uiSchema,
      config: { name: "", count: 1, enabled: false, mode: "a", extra: {} },
    });

    fireEvent.change(screen.getByLabelText("Name"), {
      target: { value: "alpha" },
    });
    fireEvent.change(screen.getByLabelText("Notes"), {
      target: { value: "multi\nline" },
    });
    fireEvent.change(screen.getByLabelText("Count"), {
      target: { value: "7.9" },
    });
    fireEvent.click(screen.getByLabelText("Enabled"));

    fireEvent.mouseDown(screen.getByRole("combobox", { name: /Mode/ }));
    fireEvent.click(screen.getByRole("option", { name: "Beta" }));

    fireEvent.click(screen.getByRole("button", { name: "r" }));

    const json = screen.getByLabelText("Extra");
    fireEvent.change(json, { target: { value: "{bad" } });
    fireEvent.blur(json);
    expect(screen.getByText("Not valid JSON")).toBeInTheDocument();
    fireEvent.change(json, { target: { value: '{"k": 1}' } });
    fireEvent.blur(json);

    expect(config()).toEqual({
      name: "alpha",
      notes: "multi\nline",
      count: 7,
      enabled: true,
      mode: "b",
      side: "r",
      extra: { k: 1 },
    });

    fireEvent.change(screen.getByLabelText("Count"), {
      target: { value: "" },
    });
    expect(config().count).toBeNull();
    fireEvent.change(json, { target: { value: "  " } });
    fireEvent.blur(json);
    expect(config().extra).toBeNull();
  });

  it("disables every input when disabled", () => {
    renderForm({ schema, uiSchema, config: {}, disabled: true });
    expect(screen.getByLabelText("Name")).toBeDisabled();
    expect(screen.getByLabelText("Enabled")).toBeDisabled();
  });
});

describe("SchemaConfigForm: ui_schema keys", () => {
  it("orders, hides, labels and marks read-only fields as plain text", () => {
    renderForm({
      schema: {
        type: "object",
        properties: {
          b: { type: "string" },
          a: { type: "string", description: "From schema" },
          secret_id: { type: "string" },
          fixed: { type: "string" },
        },
      },
      uiSchema: {
        "ui:order": ["a", "*"],
        a: {
          "ui:title": "<img src=x onerror=alert(1)>",
          "ui:help": "<b>help</b>",
          "ui:placeholder": "Type here",
        },
        secret_id: { "ui:hidden": true },
        fixed: { "ui:readOnly": true },
      },
      config: { secret_id: "keep", fixed: "v" },
    });
    const fields = document.querySelectorAll("[data-field]");
    expect([...fields].map((f) => f.getAttribute("data-field"))).toEqual([
      "config.a",
      "config.b",
      "config.fixed",
    ]);
    expect(
      screen.getByLabelText("<img src=x onerror=alert(1)>"),
    ).toHaveAttribute("placeholder", "Type here");
    expect(screen.getByText("<b>help</b>")).toBeInTheDocument();
    expect(document.querySelector("img")).toBeNull();
    expect(screen.getByLabelText("Fixed")).toBeDisabled();
    expect(config().secret_id).toBe("keep");
  });

  it("shows a field only while visibleIf holds", () => {
    renderForm({
      schema: {
        type: "object",
        properties: {
          operator: { enum: ["equals", "is_empty"], title: "Operator" },
          right: { type: "string", title: "Right" },
        },
      },
      uiSchema: {
        "ui:layout": "inline",
        right: {
          "ui:visibleIf": { field: "operator", notIn: ["is_empty"] },
        },
      },
      config: { operator: "equals", right: "" },
    });
    expect(screen.getByLabelText("Right")).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /Operator/ }));
    fireEvent.click(screen.getByRole("option", { name: "is_empty" }));
    expect(screen.queryByLabelText("Right")).not.toBeInTheDocument();
  });

  it("renders groups and shows mapped field errors", () => {
    renderForm({
      schema: {
        type: "object",
        properties: {
          auth: {
            type: "object",
            title: "Auth",
            description: "How to sign in",
            properties: { user: { type: "string", title: "User" } },
          },
        },
      },
      config: { auth: { user: "" } },
      errors: { "config.auth.user": "is required", "config.auth": "bad" },
    });
    expect(screen.getByText("Auth")).toBeInTheDocument();
    expect(screen.getByText("How to sign in")).toBeInTheDocument();
    expect(screen.getByText("is required")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("User"), {
      target: { value: "me" },
    });
    expect(config().auth.user).toBe("me");
  });

  it("lists items with itemTitle, addLabel, maxItems, reorder, remove and footer", () => {
    renderForm({
      schema: {
        type: "object",
        properties: {
          branches: {
            type: "array",
            title: "Branches",
            maxItems: 3,
            items: {
              type: "object",
              properties: {
                id: { type: "string" },
                label: { type: "string", title: "Label", default: "New" },
              },
            },
          },
        },
      },
      uiSchema: {
        branches: {
          "ui:itemTitle": "{label}",
          "ui:addLabel": "Add branch",
          "ui:fixedFooter": { title: "Else", help: "Runs when none match" },
          items: { id: { "ui:hidden": true } },
        },
      },
      config: { branches: [{ id: "if", label: "If" }] },
    });
    expect(screen.getByText("Else")).toBeInTheDocument();
    expect(screen.getByText("Runs when none match")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Add branch" }));
    expect(config().branches).toEqual([
      { id: "if", label: "If" },
      { label: "New" },
    ]);
    fireEvent.click(screen.getByRole("button", { name: "Move New up" }));
    expect(config().branches.map((b) => b.label)).toEqual(["New", "If"]);
    fireEvent.click(screen.getByRole("button", { name: "Move New down" }));
    expect(config().branches.map((b) => b.label)).toEqual(["If", "New"]);

    fireEvent.click(screen.getByRole("button", { name: "Add branch" }));
    expect(screen.getByRole("button", { name: "Add branch" })).toBeDisabled();

    fireEvent.click(screen.getAllByRole("button", { name: "Remove New" })[0]);
    expect(config().branches).toHaveLength(2);
    expect(screen.getByRole("button", { name: "Add branch" })).toBeEnabled();
  });

  it("lists scalar items with a default title and add label", () => {
    renderForm({
      schema: {
        type: "object",
        properties: {
          tags: { type: "array", title: "Tags", items: { type: "string" } },
        },
      },
      config: { tags: ["a"] },
    });
    expect(screen.getByText("Item 1")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Add item" }));
    expect(config().tags).toEqual(["a", ""]);
    const inputs = within(
      document.querySelector('[data-field="config.tags"]'),
    ).getAllByRole("textbox");
    fireEvent.change(inputs[1], { target: { value: "b" } });
    expect(config().tags).toEqual(["a", "b"]);
  });

  it("shows registered actions and hides unknown ones", () => {
    const TestAction = ({ value, onChange }) => (
      <button type="button" onClick={() => onChange(`${value}!`)}>
        Run action
      </button>
    );
    registerAction("test-action", TestAction);
    renderForm({
      schema: {
        type: "object",
        properties: { code: { type: "string", title: "Code" } },
      },
      uiSchema: { code: { "ui:actions": ["test-action", "ai-unknown"] } },
      config: { code: "x" },
    });
    expect(screen.getAllByRole("button")).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Run action" }));
    expect(config().code).toBe("x!");
  });

  it("falls back to a built-in widget for an unknown ui:widget", () => {
    renderForm({
      schema: HTTP_TEMPLATE.form.config_schema,
      uiSchema: HTTP_TEMPLATE.form.ui_schema,
      config: HTTP_TEMPLATE.form.default_config,
    });
    const body = screen.getByLabelText("Body");
    expect(body.tagName).toBe("TEXTAREA");
    fireEvent.change(body, { target: { value: '{"a":1}' } });
    expect(config().body).toBe('{"a":1}');
  });

  it("handles empty and non-object schemas", () => {
    const { unmount } = renderForm({
      schema: { type: "object", properties: {} },
      config: {},
    });
    expect(screen.getByText("This step has no settings.")).toBeInTheDocument();
    unmount();
    renderForm({ schema: { type: "string", title: "Raw" }, config: "x" });
    expect(screen.getByLabelText("Raw")).toHaveValue("x");
  });
});
