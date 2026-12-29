import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, waitFor } from "@testing-library/react";
import { useForm } from "react-hook-form";
import axios from "src/utils/axios";
import TaskExecutionFields from "./TaskExecutionFields";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: {
    project: {
      getEvalTaskList: () => "/eval-tasks/",
      getEvalTaskDetails: (id) => `/eval-task-details/${id}/`,
    },
  },
}));

const PROJECT = "11111111-1111-4111-8111-111111111111";
const UPSTREAM = "22222222-2222-4222-8222-222222222222";
const EVAL_ID = "33333333-3333-4333-8333-333333333333";
// A task past the first page of the list.
const LATER = "55555555-5555-4555-8555-555555555555";
const DISCLOSURE = /Run condition/;
const UUID = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i;

let form;
function Form({ defaults = {} }) {
  form = useForm({ defaultValues: { project: PROJECT, ...defaults } });
  return <TaskExecutionFields control={form.control} />;
}
Form.propTypes = { defaults: PropTypes.object };

beforeEach(() => {
  vi.clearAllMocks();
  axios.get.mockImplementation(async (url, config) => {
    if (url === "/eval-tasks/") {
      const table = config?.params?.name
        ? [{ id: LATER, name: "Tone check" }]
        : [{ id: UPSTREAM, name: "Answer quality gate" }];
      return {
        data: { result: { table, metadata: { total_rows: table.length } } },
      };
    }
    if (url === `/eval-task-details/${LATER}/`)
      return {
        data: {
          status: true,
          result: { id: LATER, name: "Tone check", evals_applied: [] },
        },
      };
    if (url === `/eval-task-details/${UPSTREAM}/`)
      return {
        data: {
          status: true,
          result: {
            id: UPSTREAM,
            name: "Answer quality gate",
            evals_applied: [{ id: EVAL_ID, name: "Groundedness" }],
          },
        },
      };
    throw new Error(`Unexpected GET ${url}`);
  });
});

describe("Run only when: upstream pickers", () => {
  it("picks the upstream task and evaluation by name instead of a pasted ID", async () => {
    const user = userEvent.setup();
    const { container } = render(<Form />);
    await user.click(screen.getByRole("button", { name: DISCLOSURE }));

    expect(screen.queryByPlaceholderText(/Paste/)).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/ID$/)).not.toBeInTheDocument();

    await user.click(screen.getByRole("combobox", { name: "Task" }));
    await user.click(
      await screen.findByRole("option", { name: "Answer quality gate" }),
    );
    expect(form.getValues("run_condition.task_id")).toBe(UPSTREAM);
    expect(axios.get).toHaveBeenCalledWith(
      "/eval-tasks/",
      expect.objectContaining({
        params: expect.objectContaining({ project_id: PROJECT }),
      }),
    );

    await user.click(screen.getByRole("combobox", { name: "Evaluation" }));
    await user.click(
      await screen.findByRole("option", { name: "Groundedness" }),
    );
    expect(form.getValues("run_condition.eval_config_id")).toBe(EVAL_ID);

    expect(screen.getByRole("combobox", { name: "Task" })).toHaveValue(
      "Answer quality gate",
    );
    expect(screen.getByRole("combobox", { name: "Evaluation" })).toHaveValue(
      "Groundedness",
    );
    for (const input of container.querySelectorAll("input")) {
      expect(input.value).not.toMatch(UUID);
    }
    expect(container.textContent).not.toMatch(UUID);
  });

  it("shows a saved condition by name and keeps its IDs", async () => {
    render(
      <Form
        defaults={{
          run_condition: {
            task_id: UPSTREAM,
            eval_config_id: EVAL_ID,
            operator: "eq",
            value: "true",
          },
        }}
      />,
    );
    await waitFor(() =>
      expect(screen.getByRole("combobox", { name: "Task" })).toHaveValue(
        "Answer quality gate",
      ),
    );
    await waitFor(() =>
      expect(screen.getByRole("combobox", { name: "Evaluation" })).toHaveValue(
        "Groundedness",
      ),
    );
    expect(form.getValues("run_condition")).toEqual(
      expect.objectContaining({ task_id: UPSTREAM, eval_config_id: EVAL_ID }),
    );
  });

  it("finds tasks past the first page by name", async () => {
    const user = userEvent.setup();
    render(<Form />);
    await user.click(screen.getByRole("button", { name: DISCLOSURE }));
    await user.type(screen.getByRole("combobox", { name: "Task" }), "Tone");
    await user.click(await screen.findByRole("option", { name: "Tone check" }));
    expect(form.getValues("run_condition.task_id")).toBe(LATER);
    expect(axios.get).toHaveBeenCalledWith(
      "/eval-tasks/",
      expect.objectContaining({
        params: expect.objectContaining({ project_id: PROJECT, name: "Tone" }),
      }),
    );
  });

  it("names a saved task that is outside the loaded list", async () => {
    render(
      <Form
        defaults={{
          run_condition: { task_id: LATER, eval_config_id: "", operator: "" },
        }}
      />,
    );
    const task = screen.getByRole("combobox", { name: "Task" });
    await waitFor(() => expect(task).toHaveValue("Tone check"));
    expect(task.value).not.toMatch(UUID);
  });

  it("labels a saved task that cannot be read without showing its ID", async () => {
    const gone = "44444444-4444-4444-8444-444444444444";
    render(
      <Form
        defaults={{
          run_condition: { task_id: gone, eval_config_id: "", operator: "" },
        }}
      />,
    );
    const task = screen.getByRole("combobox", { name: "Task" });
    await waitFor(() =>
      expect(task).toHaveValue("Saved task (not found in this project)"),
    );
    expect(task.value).not.toMatch(UUID);
    expect(form.getValues("run_condition.task_id")).toBe(gone);
  });
});

describe("Run only when pickers", () => {
  beforeEach(() => {
    axios.get.mockReset();
    axios.get.mockImplementation(async (url) => {
      if (url === "/eval-tasks/") {
        return {
          data: {
            result: {
              table: [
                { id: "task-up-1", name: "Upstream scorer" },
                { id: "task-up-2", name: "Other task" },
              ],
              metadata: { total_rows: 2 },
            },
          },
        };
      }
      // The merged picker reads one task's evaluations from its details.
      const evalsFor = {
        "task-up-1": [{ id: "cfg-9", name: "is_json_task" }],
        "task-up-2": [{ id: "cfg-other", name: "other_eval" }],
      };
      const taskId = Object.keys(evalsFor).find(
        (id) => url === `/eval-task-details/${id}/`,
      );
      if (taskId) {
        return {
          data: {
            status: true,
            result: {
              id: taskId,
              name: taskId,
              evals_applied: evalsFor[taskId],
            },
          },
        };
      }
      throw new Error(`Unexpected GET ${url}`);
    });
  });

  const openBlock = (user) =>
    user.click(screen.getByRole("button", { name: DISCLOSURE }));
  const pick = async (user, label, option) => {
    await user.click(screen.getByRole("combobox", { name: label }));
    await user.click(await screen.findByRole("option", { name: option }));
  };

  it("picks the upstream task by name and then one of its evaluations, storing the ids", async () => {
    const user = userEvent.setup();
    render(<Form />);
    await openBlock(user);

    await user.click(screen.getByRole("combobox", { name: "Task" }));
    // Positive control: the control is a picker of this project's tasks.
    expect(
      await screen.findByRole("option", { name: "Upstream scorer" }),
    ).toBeInTheDocument();
    expect(axios.get).toHaveBeenCalledWith(
      "/eval-tasks/",
      expect.objectContaining({
        params: expect.objectContaining({ project_id: PROJECT }),
      }),
    );
    await user.click(screen.getByRole("option", { name: "Upstream scorer" }));
    expect(form.getValues("run_condition.task_id")).toBe("task-up-1");

    await user.click(screen.getByRole("combobox", { name: "Evaluation" }));
    expect(
      await screen.findByRole("option", { name: "is_json_task" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("option", { name: "other_eval" }),
    ).not.toBeInTheDocument();
    await user.click(screen.getByRole("option", { name: "is_json_task" }));
    expect(form.getValues("run_condition")).toMatchObject({
      task_id: "task-up-1",
      eval_config_id: "cfg-9",
    });
  });

  it("clears the evaluation when another task is picked", async () => {
    const user = userEvent.setup();
    render(<Form />);
    await openBlock(user);
    await pick(user, "Task", "Upstream scorer");
    await pick(user, "Evaluation", "is_json_task");
    expect(form.getValues("run_condition.eval_config_id")).toBe("cfg-9");

    await pick(user, "Task", "Other task");

    await waitFor(() =>
      expect(form.getValues("run_condition.eval_config_id")).toBe(""),
    );
    expect(form.getValues("run_condition.task_id")).toBe("task-up-2");
  });
});
