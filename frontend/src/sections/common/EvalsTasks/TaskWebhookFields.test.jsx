// @vitest-environment jsdom
import React from "react";
import PropTypes from "prop-types";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useForm } from "react-hook-form";
import TaskWebhookFields, { webhookPayload } from "./TaskWebhookFields";
import { settleWebhookAfterSave } from "./task_webhook";
import { NewTaskValidationSchema } from "./NewTaskDrawer/validation";
import { getDefaultTaskValues } from "./common";

const evalId = "30000000-0000-4000-8000-000000000001";
const url = "https://hooks.example.test/evaluations";
const rule = { eval_config_id: evalId, operator: "gt", value: 0.5 };
const base = {
  name: "Quality task",
  project: "project",
  runType: "continuous",
  rowType: "spans",
  samplingRate: 100,
  spansLimit: "",
  filters: [],
  startDate: "2026-11-01",
  endDate: "2026-11-02",
  evalsDetails: [{ id: evalId, name: "Quality" }],
};

afterEach(cleanup);

function Form({ initial = {}, submit, disabled = false }) {
  const { control, handleSubmit } = useForm({
    defaultValues: { ...base, ...initial },
  });
  return (
    <form onSubmit={handleSubmit((data) => submit(webhookPayload(data)))}>
      <TaskWebhookFields control={control} disabled={disabled} />
      <button type="submit">Save</button>
    </form>
  );
}

Form.propTypes = {
  initial: PropTypes.object,
  submit: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
};

// Saves like the task page: the payload goes out, then the form settles.
function SavingForm({ initial = {}, submit }) {
  const { control, handleSubmit, setValue } = useForm({
    defaultValues: { ...base, ...initial },
  });
  return (
    <form
      onSubmit={handleSubmit((data) => {
        const payload = webhookPayload(data);
        submit(payload);
        settleWebhookAfterSave(setValue, payload);
      })}
    >
      <TaskWebhookFields control={control} />
      <button type="submit">Save</button>
    </form>
  );
}

SavingForm.propTypes = {
  initial: PropTypes.object,
  submit: PropTypes.func.isRequired,
};

// Edit-form state for a task whose webhook is saved. The read carries only
// webhook_configured; a stray webhook_url must still not reach the input.
const savedTask = () => {
  const defaults = getDefaultTaskValues({
    run_type: "continuous",
    webhook_configured: true,
    webhook_url: url,
    webhook_condition: rule,
  });
  return {
    webhook_url: defaults.webhook_url,
    webhook_saved: defaults.webhook_saved,
    webhook_replace: defaults.webhook_replace,
    webhook_clear: defaults.webhook_clear,
    webhook_condition: defaults.webhook_condition,
  };
};

describe("task webhook form", () => {
  it("collects a webhook destination and condition", async () => {
    const submit = vi.fn();
    render(<Form submit={submit} />);
    fireEvent.change(screen.getByLabelText("Webhook URL"), {
      target: { value: url },
    });
    fireEvent.change(screen.getByLabelText("Webhook evaluation"), {
      target: { value: evalId },
    });
    fireEvent.change(screen.getByLabelText("Webhook operator"), {
      target: { value: "lt" },
    });
    fireEvent.change(screen.getByLabelText("Webhook value"), {
      target: { value: "0.4" },
    });
    fireEvent.click(screen.getByText("Save"));
    await vi.waitFor(() =>
      expect(submit).toHaveBeenCalledWith({
        webhook_url: url,
        webhook_condition: {
          eval_config_id: evalId,
          operator: "lt",
          value: 0.4,
        },
      }),
    );
  });

  it("shows a saved webhook as set without prefilling its URL", () => {
    const { container } = render(
      <Form submit={vi.fn()} initial={savedTask()} />,
    );
    expect(screen.getByText("Webhook set")).toBeTruthy();
    expect(screen.queryByLabelText("Webhook URL")).toBeNull();
    expect(container.innerHTML).not.toContain("hooks.example.test");
    expect(
      screen.getByRole("button", { name: "Replace webhook URL" }),
    ).toBeTruthy();
    expect(screen.getByRole("button", { name: "Clear webhook" })).toBeTruthy();
    // The saved rule stays editable.
    expect(screen.getByLabelText("Webhook value").value).toBe("0.5");
  });

  it("keeps the saved URL on save by sending only the rule", async () => {
    const submit = vi.fn();
    render(<Form submit={submit} initial={savedTask()} />);
    fireEvent.change(screen.getByLabelText("Webhook value"), {
      target: { value: "0.7" },
    });
    fireEvent.click(screen.getByText("Save"));
    await vi.waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    const payload = submit.mock.calls[0][0];
    expect(payload).not.toHaveProperty("webhook_url");
    expect(payload).toEqual({ webhook_condition: { ...rule, value: 0.7 } });
  });

  it("sends a new URL only after Replace and a typed value", async () => {
    const submit = vi.fn();
    render(<Form submit={submit} initial={savedTask()} />);
    fireEvent.click(
      screen.getByRole("button", { name: "Replace webhook URL" }),
    );
    const input = screen.getByLabelText("New webhook URL");
    expect(input.value).toBe("");
    expect(screen.getByText("Leave blank to keep the saved URL.")).toBeTruthy();
    fireEvent.change(input, {
      target: { value: "https://receiver.example.com/next" },
    });
    fireEvent.click(screen.getByText("Save"));
    await vi.waitFor(() =>
      expect(submit).toHaveBeenCalledWith({
        webhook_url: "https://receiver.example.com/next",
        webhook_condition: rule,
      }),
    );
  });

  it("keeps the saved URL when Replace is left blank or cancelled", async () => {
    const submit = vi.fn();
    render(<Form submit={submit} initial={savedTask()} />);
    fireEvent.click(
      screen.getByRole("button", { name: "Replace webhook URL" }),
    );
    fireEvent.click(screen.getByText("Save"));
    await vi.waitFor(() =>
      expect(submit).toHaveBeenCalledWith({ webhook_condition: rule }),
    );
    fireEvent.change(screen.getByLabelText("New webhook URL"), {
      target: { value: "https://receiver.example.com/draft" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Keep saved URL" }));
    expect(screen.getByText("Webhook set")).toBeTruthy();
    expect(screen.queryByLabelText("New webhook URL")).toBeNull();
  });

  it("clears the saved webhook with Clear, and Undo keeps it", async () => {
    const submit = vi.fn();
    render(<Form submit={submit} initial={savedTask()} />);
    fireEvent.click(screen.getByRole("button", { name: "Clear webhook" }));
    expect(screen.getByText("Webhook will be removed")).toBeTruthy();
    expect(screen.queryByLabelText("Webhook value")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    expect(screen.getByText("Webhook set")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Clear webhook" }));
    fireEvent.click(screen.getByText("Save"));
    await vi.waitFor(() =>
      expect(submit).toHaveBeenCalledWith({
        webhook_url: "",
        webhook_condition: null,
      }),
    );
  });

  it("shows the webhook as set after saving a replacement URL", async () => {
    const submit = vi.fn();
    render(<SavingForm submit={submit} initial={savedTask()} />);
    fireEvent.click(
      screen.getByRole("button", { name: "Replace webhook URL" }),
    );
    fireEvent.change(screen.getByLabelText("New webhook URL"), {
      target: { value: "https://receiver.example.com/next" },
    });
    fireEvent.click(screen.getByText("Save"));
    await vi.waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    await screen.findByText("Webhook set");
    expect(screen.queryByLabelText("New webhook URL")).toBeNull();
    expect(screen.queryByDisplayValue(/receiver\.example\.com/)).toBeNull();
  });

  it("shows a webhook added after a cleared one as set", async () => {
    const submit = vi.fn();
    render(<SavingForm submit={submit} initial={savedTask()} />);
    fireEvent.click(screen.getByRole("button", { name: "Clear webhook" }));
    fireEvent.click(screen.getByText("Save"));
    await vi.waitFor(() =>
      expect(submit).toHaveBeenCalledWith({
        webhook_url: "",
        webhook_condition: null,
      }),
    );
    expect(screen.queryByText("Webhook will be removed")).toBeNull();
    fireEvent.change(await screen.findByLabelText("Webhook URL"), {
      target: { value: "https://receiver.example.com/again" },
    });
    fireEvent.click(screen.getByText("Save"));
    await vi.waitFor(() =>
      expect(submit).toHaveBeenLastCalledWith({
        webhook_url: "https://receiver.example.com/again",
        webhook_condition: rule,
      }),
    );
    await screen.findByText("Webhook set");
    expect(screen.queryByText("Webhook will be removed")).toBeNull();
  });

  it("disables Replace and Clear on a read-only form", () => {
    render(<Form submit={vi.fn()} initial={savedTask()} disabled />);
    expect(
      screen.getByRole("button", { name: "Replace webhook URL" }).disabled,
    ).toBe(true);
    expect(screen.getByRole("button", { name: "Clear webhook" }).disabled).toBe(
      true,
    );
  });

  it("does not copy a saved webhook into a duplicate", () => {
    expect(webhookPayload(savedTask(), { copy: true })).toEqual({});
    expect(
      webhookPayload(
        { ...savedTask(), webhook_url: "https://receiver.example.com/copy" },
        { copy: true },
      ),
    ).toEqual({
      webhook_url: "https://receiver.example.com/copy",
      webhook_condition: rule,
    });
  });

  it("checks a saved webhook's rule without a URL", () => {
    const schema = NewTaskValidationSchema();
    expect(
      schema.safeParse({
        ...base,
        ...savedTask(),
        webhook_condition: { ...rule, value: "" },
      }).success,
    ).toBe(false);
    expect(schema.safeParse({ ...base, ...savedTask() }).success).toBe(true);
    // A cleared webhook has no rule to check.
    expect(
      schema.safeParse({
        ...base,
        ...savedTask(),
        webhook_clear: true,
        webhook_condition: { ...rule, value: "" },
      }).success,
    ).toBe(true);
  });

  it("does not require a threshold for fail", () => {
    render(
      <Form
        submit={vi.fn()}
        initial={{
          webhook_url: url,
          webhook_condition: { ...rule, operator: "fail" },
        }}
      />,
    );
    expect(screen.queryByLabelText("Webhook value")).toBeNull();
    const parsed = NewTaskValidationSchema().parse({
      ...base,
      webhook_url: url,
      webhook_condition: { ...rule, operator: "fail" },
    });
    expect(parsed.webhook_condition).toEqual({
      ...rule,
      operator: "fail",
      value: null,
    });
  });

  it("preserves webhook fields through schema and edit defaults", () => {
    const parsed = NewTaskValidationSchema().parse({
      ...base,
      webhook_url: url,
      webhook_condition: rule,
    });
    expect(parsed.webhook_url).toBe(url);
    expect(parsed.webhook_condition).toEqual(rule);
    const defaults = getDefaultTaskValues({
      webhook_configured: true,
      webhook_url: url,
      webhook_condition: rule,
      run_type: "continuous",
    });
    expect(defaults.webhook_url).toBeNull();
    expect(defaults.webhook_saved).toBe(true);
    expect(defaults.webhook_condition).toEqual(rule);
  });

  it("preserves numeric-looking equality strings when editing", () => {
    const saved = { eval_config_id: evalId, operator: "eq", value: "0" };
    const defaults = getDefaultTaskValues({
      webhook_configured: true,
      webhook_condition: saved,
      run_type: "continuous",
    });
    expect(webhookPayload(defaults).webhook_condition.value).toBe("0");
  });

  it.each([
    { webhook_url: "invalid", webhook_condition: rule },
    { webhook_url: url, webhook_condition: { ...rule, value: "" } },
    { webhook_url: url, webhook_condition: { ...rule, value: null } },
    { webhook_url: url, webhook_condition: { ...rule, value: "not a number" } },
    {
      webhook_url: url,
      webhook_condition: { ...rule, eval_config_id: "missing" },
    },
  ])("rejects incomplete or invalid webhook rules", (fields) => {
    expect(
      NewTaskValidationSchema().safeParse({ ...base, ...fields }).success,
    ).toBe(false);
  });
  it("omits webhook fields a task never had, so existing payloads keep their shape", () => {
    expect(
      webhookPayload(getDefaultTaskValues({ run_type: "continuous" })),
    ).toEqual({});
    expect(
      webhookPayload({
        webhook_url: null,
        webhook_condition: { eval_config_id: "", operator: "", value: "" },
      }),
    ).toEqual({});
    // An empty URL input on a task that never had a webhook is not a clear.
    expect(
      webhookPayload({
        ...getDefaultTaskValues({ run_type: "continuous" }),
        webhook_url: "",
        webhook_condition: { eval_config_id: "", operator: "", value: "" },
      }),
    ).toEqual({});
    // Clearing a saved webhook still sends the explicit clear.
    const saved = getDefaultTaskValues({
      run_type: "continuous",
      webhook_configured: true,
      webhook_condition: { eval_config_id: "e", operator: "fail", value: null },
    });
    expect(
      webhookPayload({
        ...saved,
        webhook_clear: true,
        webhook_condition: { eval_config_id: "", operator: "", value: "" },
      }),
    ).toEqual({ webhook_url: "", webhook_condition: null });
    // An empty input on a saved webhook keeps it: webhook_url is omitted.
    expect(webhookPayload({ ...saved, webhook_url: "" })).toEqual({
      webhook_condition: { eval_config_id: "e", operator: "fail", value: null },
    });
  });
});
