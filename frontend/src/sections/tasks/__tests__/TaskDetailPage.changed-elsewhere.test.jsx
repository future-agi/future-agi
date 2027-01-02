// The task changes on the server while somebody edits it on this page: by
// Falcon, a colleague or a rename in the header. The page, its header, panel,
// filter bar and task query are real.
import React from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import {
  act,
  configure,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";
import { formatDate } from "src/utils/report-utils";
import TaskDetailPage from "../TaskDetailPage";

// The whole page is drawn: on a busy machine that takes longer than a second.
configure({ asyncUtilTimeout: 10000 });

const h = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  confirm: vi.fn(),
  nextWindow: null,
}));

vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: {
    get: h.get,
    post: h.post,
    patch: h.patch,
    defaults: { headers: {} },
  },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Admin" }),
}));
vi.mock("src/components/iconify", () => {
  const Icon = ({ icon, onClick }) => (
    // eslint-disable-next-line jsx-a11y/click-events-have-key-events, jsx-a11y/no-static-element-interactions
    <span data-icon={icon} onClick={onClick} />
  );
  Icon.propTypes = { icon: PropTypes.string, onClick: PropTypes.func };
  return { default: Icon };
});
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({ data: undefined, isSuccess: false }),
}));
vi.mock("../components/task_panels", () => {
  const Panels = ({ leftPanel }) => <div>{leftPanel}</div>;
  Panels.propTypes = { leftPanel: PropTypes.node };
  return { default: Panels };
});
vi.mock("../components/TaskUsageTab", () => ({ default: () => null }));
vi.mock("../components/TaskLivePreview", async () => {
  const { forwardRef } = await import("react");
  return { default: forwardRef(() => null) };
});
// The drawer hands over what somebody chose in it.
vi.mock("src/sections/common/EvalPicker", () => {
  const EvalPickerDrawer = ({ open, initialEval, onEvalAdded, onClose }) =>
    open ? (
      <button
        type="button"
        onClick={async () => {
          await onEvalAdded(
            initialEval
              ? { ...initialEval, mapping: { typed: "by me" } }
              : { templateId: "tpl-mine", name: "Eval mine", mapping: {} },
          );
          onClose();
        }}
      >
        {`Keep ${initialEval?.name ?? "new"}`}
      </button>
    ) : null;
  EvalPickerDrawer.propTypes = {
    open: PropTypes.bool,
    initialEval: PropTypes.object,
    onEvalAdded: PropTypes.func,
    onClose: PropTypes.func,
  };
  return {
    EvalPickerDrawer,
    serializeEvalConfig: ({ mapping }) => ({ mapping, config: { mapping } }),
  };
});
vi.mock("src/sections/projects/DateTimeRangePicker", () => {
  const Picker = ({ setParentDateFilter, setDateOption }) => (
    <button
      type="button"
      onClick={() => {
        setParentDateFilter(h.nextWindow);
        setDateOption("Custom");
      }}
    >
      Pick dates
    </button>
  );
  Picker.propTypes = {
    setParentDateFilter: PropTypes.func,
    setDateOption: PropTypes.func,
  };
  return { default: Picker };
});
vi.mock("src/sections/common/EvalsTasks/EditTaskDrawer/TaskConfirmBox", () => {
  const Confirm = (props) => {
    h.confirm(props);
    return props.open ? <div>{props.title}</div> : null;
  };
  Confirm.propTypes = { open: PropTypes.bool, title: PropTypes.string };
  return { default: Confirm };
});

const evaluation = (key) => ({
  id: `cfg-${key}`,
  name: `Eval ${key}`,
  eval_template: `tpl-${key}`,
  mapping: { [key]: `column ${key}` },
  config: { mapping: { [key]: `column ${key}` } },
});
const filter = (column_id, filter_value) => ({
  column_id,
  filter_config: {
    filter_type: "text",
    filter_op: "equals",
    filter_value,
    col_type: "SPAN_ATTRIBUTE",
  },
});
const ENV = filter("env", "prod");
const LANG = filter("lang", "de");
const TIER = filter("tier", "gold");

const task = ({ evals = "AB", filters, ...extra } = {}) => ({
  id: "task-1",
  name: "Saved task",
  project_id: "project-1",
  project_name: "Project",
  status: "completed",
  filters_applied: {
    project_id: "project-1",
    ...(filters ? { filters } : {}),
  },
  created_at: "2026-12-01T00:00:00Z",
  evals_applied: [...evals].map(evaluation),
  spans_limit: null,
  sampling_rate: 100,
  sampling_policy: null,
  run_type: "continuous",
  row_type: "spans",
  weekly_spend_limit_usd: null,
  run_condition: null,
  webhook_configured: false,
  webhook_condition: null,
  ...extra,
});

let saved;
let client;
const user = userEvent.setup();

const open = async (first) => {
  saved = first;
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/dashboard/tasks/task-1"]}>
        <Routes>
          <Route path="/dashboard/tasks/:taskId" element={<TaskDetailPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByText(saved.evals_applied[0].name);
};
const changeElsewhere = async (next) => {
  saved = next;
  await act(async () => {
    await client.invalidateQueries({ queryKey: ["taskDetails"] });
    await new Promise((resolve) => {
      setTimeout(resolve, 20);
    });
  });
};
const rename = async () => {
  await user.click(screen.getByLabelText("Rename"));
  await user.clear(document.activeElement);
  await user.keyboard("New name{Enter}");
  await waitFor(() =>
    expect(screen.queryByText("Saved task")).not.toBeInTheDocument(),
  );
  await waitFor(() => expect(client.isFetching()).toBe(0));
};
const shownEvals = () =>
  screen.getAllByText(/^Eval /).map((name) => name.textContent);
const openDrawer = (key) =>
  user.click(
    screen.getAllByLabelText("Edit evaluation")[
      shownEvals().indexOf(`Eval ${key}`)
    ],
  );
const closeDrawer = () =>
  user.click(screen.getByRole("button", { name: /^Keep / }));
const edit = async (key) => {
  await openDrawer(key);
  await closeDrawer();
};
const remove = (index) =>
  user.click(screen.getAllByLabelText("Remove evaluation")[index]);
const add = async () => {
  await user.click(screen.getByRole("button", { name: "Add evaluation" }));
  await closeDrawer();
  await screen.findByText("Eval mine");
};
const removeFilter = (name) =>
  user.click(
    screen
      .getByText(name)
      .parentElement.querySelector('[data-icon="solar:close-linear"]'),
  );
const save = async () => {
  h.patch.mockClear();
  await user.click(screen.getByRole("button", { name: "Save" }));
  await screen.findByText("Update Task");
  await act(async () => h.confirm.mock.lastCall[0].onConfirm("edit_rerun"));
  await waitFor(() => expect(h.patch).toHaveBeenCalled());
  return h.patch.mock.lastCall[1];
};
const updated = ({ eval_config_updates: updates = [] }) =>
  updates.map(({ id, eval_template, name, mapping }) => [
    id,
    eval_template,
    name,
    mapping,
  ]);
const EDITED_B = ["cfg-B", "tpl-B", "Eval B", { typed: "by me" }];

beforeEach(() => {
  vi.clearAllMocks();
  h.get.mockImplementation(async (url) => ({
    data: {
      status: true,
      result: url.includes("get_eval_details") ? saved : {},
    },
  }));
  h.post.mockResolvedValue({
    data: { result: { id: "cfg-mine", name: "Eval mine" } },
  });
  h.patch.mockImplementation(async (_url, body) => {
    if (Object.keys(body).join() === "name") saved = { ...saved, ...body };
    return { data: { status: true, result: {} } };
  });
});

it.each([
  ["AB", ["cfg-B"]],
  ["ABC", ["cfg-B", "cfg-C"]],
])(
  "a rename leaves an edit on its own evaluation (%s)",
  async (evals, expected) => {
    await open(task({ evals }));
    await edit("B");
    await remove(0);
    await rename();

    expect(shownEvals()).toEqual(
      expected.map((id) => id.replace("cfg-", "Eval ")),
    );
    const body = await save();
    expect(body.evals).toEqual(expected);
    expect(updated(body)).toEqual([EDITED_B]);
  },
);

it("keeps an added evaluation when another one is removed on the server", async () => {
  await open(task());
  await add();
  await changeElsewhere(task({ evals: "B" }));

  expect(shownEvals()).toEqual(["Eval B", "Eval mine"]);
  expect((await save()).evals).toEqual(["cfg-B", "cfg-mine"]);
});

it("keeps additions and removals of both sides through several changes", async () => {
  await open(task());
  await remove(0);
  await add();
  await changeElsewhere(task({ evals: "ABC" }));
  await changeElsewhere(task({ evals: "ABC", sampling_rate: 50 }));

  expect(shownEvals()).toEqual(["Eval B", "Eval C", "Eval mine"]);
  const body = await save();
  expect(body.evals).toEqual(["cfg-B", "cfg-C", "cfg-mine"]);
  expect(body.sampling_rate).toBe(50);
});

it.each([
  ["B", ["cfg-B"], [EDITED_B]],
  // Kept on purpose: it was being edited here.
  ["A", ["cfg-B", "cfg-A"], [["cfg-A", "tpl-A", "Eval A", { typed: "by me" }]]],
])(
  "an open drawer saves %s when A is removed on the server",
  async (key, evals, updates) => {
    await open(task());
    await openDrawer(key);
    await changeElsewhere(task({ evals: "B" }));
    await closeDrawer();

    const body = await save();
    expect(body.evals).toEqual(evals);
    expect(updated(body)).toEqual(updates);
  },
);

it("keeps the edited filters through several changes", async () => {
  const filters = [ENV, LANG, TIER];
  await open(task({ filters }));
  await removeFilter("env");
  await changeElsewhere(task({ filters, sampling_rate: 50 }));
  await changeElsewhere(task({ filters, sampling_rate: 40 }));

  const body = await save();
  expect(body.filters.filters.map((f) => f.column_id)).toEqual([
    "lang",
    "tier",
  ]);
  expect(body.sampling_rate).toBe(40);
});

it("does not put edited filters into the places of a new saved list", async () => {
  const sampling_policy = {
    version: 1,
    sampling_unit: "trace",
    missing_id: "exclude",
    mode: "closed",
    window: { start: "2026-12-01T00:00:00Z", end: "2026-12-02T00:00:00Z" },
    strata: [],
    group_by: [],
    default: { rate: 10 },
  };
  await open(task({ sampling_policy, filters: [ENV, LANG, TIER] }));
  await removeFilter("env");
  await changeElsewhere(
    task({
      sampling_policy,
      filters: [filter("one", "1"), filter("two", "2")],
    }),
  );

  const body = await save();
  expect(body.filters.filters.map((f) => f.column_id)).toEqual([
    "lang",
    "tier",
  ]);
});

it("takes filters from the server that nobody edited here", async () => {
  await open(task({ filters: [ENV, LANG] }));
  await remove(0);
  await changeElsewhere(task({ filters: [TIER] }));

  const body = await save();
  expect(body.filters.filters.map((f) => f.column_id)).toEqual(["tier"]);
  expect(body.evals).toEqual(["cfg-B"]);
});

it("keeps the two dates of a window together", async () => {
  const at = (date_range) => ({
    run_type: "historical",
    spans_limit: 100,
    filters_applied: { project_id: "project-1", date_range },
  });
  const end = "2026-12-10T00:00:00.000Z";
  await open(task(at(["2026-12-01T00:00:00.000Z", end])));
  // Only the start is another one.
  h.nextWindow = ["2026-12-05T00:00:00.000Z", end].map((date) =>
    formatDate(new Date(date)),
  );
  await user.click(screen.getByRole("button", { name: "Pick dates" }));
  await changeElsewhere(
    task(at(["2026-11-01T00:00:00.000Z", "2026-11-02T00:00:00.000Z"])),
  );

  expect((await save()).filters.date_range).toEqual([
    "2026-12-05T00:00:00.000Z",
    end,
  ]);
});

it("keeps a run condition whole, never half of each side", async () => {
  const when = (operator, value) => ({
    run_condition: {
      task_id: "22222222-2222-4222-8222-222222222222",
      eval_config_id: "cfg-up",
      operator,
      value,
    },
  });
  await open(task(when("gt", 0.8)));
  const value = await screen.findByLabelText("Value");
  await user.clear(value);
  await user.type(value, "0.5");
  await changeElsewhere(task(when("lt", 0.1)));

  expect((await save()).run_condition).toMatchObject({
    operator: "gt",
    value: 0.5,
  });
});
