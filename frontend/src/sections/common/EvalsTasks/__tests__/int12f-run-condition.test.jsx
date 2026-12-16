import React from "react";
import PropTypes from "prop-types";
import { describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, within } from "@testing-library/react";
import { useForm, useWatch } from "react-hook-form";
import TaskExecutionFields, { executionPayload } from "../TaskExecutionFields";

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(async (url) => ({
      data: {
        result:
          url === "/tasks/"
            ? { table: [{ id: "task-1", name: "Answer quality gate" }] }
            : {
                name: "Answer quality gate",
                evals_applied: [{ id: "eval-1", name: "Groundedness" }],
              },
      },
    })),
  },
  endpoints: {
    project: {
      getEvalTaskList: () => "/tasks/",
      getEvalTaskDetails: (id) => `/tasks/${id}/`,
    },
  },
}));

function Form({ width }) {
  const { control } = useForm({ defaultValues: { project: "project-1" } });
  const rule = useWatch({ control, name: "run_condition" });
  return (
    <div style={{ width }}>
      <TaskExecutionFields control={control} />
      <output data-testid="payload">
        {JSON.stringify(executionPayload({ run_condition: rule }))}
      </output>
    </div>
  );
}
Form.propTypes = { width: PropTypes.number.isRequired };

async function openRule(width) {
  const user = userEvent.setup();
  render(<Form width={width} />);
  await user.click(
    screen.getByRole("button", {
      name: /Run condition|Run only when another task's result matches/,
    }),
  );
  return user;
}

async function fillThreshold(user) {
  await user.click(
    screen.getByRole("combobox", { name: /^(Upstream )?Task$/i }),
  );
  await user.click(
    await screen.findByRole("option", { name: "Answer quality gate" }),
  );
  await user.click(
    screen.getByRole("combobox", { name: /^(Upstream )?Evaluation$/i }),
  );
  await user.click(await screen.findByRole("option", { name: "Groundedness" }));
  await user.selectOptions(
    screen.getByRole("combobox", { name: "Condition" }),
    "gt",
  );
  await user.type(
    screen.getByRole("textbox", { name: /^(Upstream )?Value$/i }),
    "0.8",
  );
}

describe.each([1440, 390])("Run condition at %i px", (width) => {
  it("gives a complete instruction before a rule is set", async () => {
    await openRule(width);
    expect(
      screen.getByText(
        "Choose a task, its evaluation, and a condition to decide when this task runs.",
      ),
    ).toBeVisible();
  });

  it("states the selected names, comparison, and value in one sentence", async () => {
    const user = await openRule(width);
    await fillThreshold(user);
    expect(
      screen.getByText(
        "Only run when Answer quality gate's Groundedness is above 0.8.",
      ),
    ).toBeVisible();
    expect(JSON.parse(screen.getByTestId("payload").textContent)).toEqual({
      run_condition: {
        task_id: "task-1",
        eval_config_id: "eval-1",
        operator: "gt",
        value: 0.8,
      },
    });
  });

  it("omits the Value field and keeps a null value in the Fail payload", async () => {
    const user = await openRule(width);
    await fillThreshold(user);
    const condition = screen.getByRole("combobox", { name: "Condition" });
    const value = /^(Upstream )?Value$/i;
    await user.selectOptions(condition, "fail");
    expect(
      screen.queryByRole("textbox", { name: value }),
    ).not.toBeInTheDocument();
    const group = within(screen.getByRole("group", { name: /Only run when/ }));
    expect(
      group.getByText(
        "Only run when Answer quality gate's Groundedness is a fail.",
      ),
    ).toBeVisible();
    expect(JSON.parse(screen.getByTestId("payload").textContent)).toEqual({
      run_condition: {
        task_id: "task-1",
        eval_config_id: "eval-1",
        operator: "fail",
        value: null,
      },
    });
    await user.selectOptions(condition, "gt");
    expect(group.getByRole("textbox", { name: value })).toHaveValue("0.8");
  });
});
