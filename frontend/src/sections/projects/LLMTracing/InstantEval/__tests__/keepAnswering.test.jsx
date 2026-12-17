import React from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));

vi.mock("src/components/iconify", () => ({ default: () => null }));
// The real endpoint map: every request below goes to the path the generated
// contract serves, and a path missing from it fails before any request.
vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return { ...actual, default: { get: http.get, post: http.post } };
});

import { AuthContext } from "src/auth/context/jwt/auth-context";
import KeepAnswering from "../results/KeepAnswering";

const CONFIGS_URL = "/tracer/custom-eval-config/list_custom_eval_configs/";
const TASKS_URL = "/tracer/eval-task/list_eval_tasks/";
const CREATE_URL = "/tracer/eval-task/";
const resumeUrl = (id) =>
  `/tracer/eval-task/unpause_eval_task/?eval_task_id=${id}`;

const ok = (result) => ({ data: { status: true, result } });
const PROJECT = "3f6c2b1a-8d4e-4c5f-9a7b-1e2d3c4b5a69";
const QUESTION = "Did the user get help?";
const EXISTING_ID = "11111111-1111-4111-8111-111111111111";
const NEW_ID = "22222222-2222-4222-8222-222222222222";
const OTHER_ID = "33333333-3333-4333-8333-333333333333";
const CONFIG = {
  id: "c1",
  name: QUESTION,
  eval_template: "t1",
  config: {
    instant_eval: {
      question: QUESTION,
      answer_type: "yes_no",
      labels: ["Yes", "No"],
      reads: "input_output",
      unit: "traces",
    },
  },
};
// The run page's questions: from the run's summary, without evaluator names.
const ITEMS = [
  {
    configId: "c1",
    question: QUESTION,
    fullQuestion: QUESTION,
    answerType: "yes_no",
    labels: ["Yes", "No"],
    definitions: {},
  },
];
// A row of list_eval_tasks as the backend serializes it.
const LIVE_ROW = {
  id: EXISTING_ID,
  name: `Instant eval (live) · ${QUESTION}`,
  status: "running",
  run_type: "continuous",
  row_type: "traces",
  filters_applied: { project_id: PROJECT },
  created_at: "2026-10-15T10:00:00Z",
  evals_applied: [QUESTION],
  sampling_rate: 100,
  last_run: null,
};

const serve = ({
  tasks = [],
  configs = [CONFIG],
  created = { id: NEW_ID },
} = {}) => {
  http.get.mockImplementation((url, { params } = {}) => {
    if (url === CONFIGS_URL) return Promise.resolve(ok(configs));
    if (url === TASKS_URL) {
      const offset = params.page_number * params.page_size;
      return Promise.resolve(
        ok({
          metadata: { total_rows: tasks.length },
          table: tasks.slice(offset, offset + params.page_size),
        }),
      );
    }
    return Promise.reject(new Error(`unexpected GET ${url}`));
  });
  http.post.mockResolvedValue(ok(created));
};

const postsTo = (url) => http.post.mock.calls.filter(([to]) => to === url);

const start = async ({
  billed = true,
  scopeFilters = [],
  navigate = vi.fn(),
  unit = "traces",
  user = null,
  ...props
} = {}) => {
  // The signed-in user, through the provider the app mounts.
  render(
    <AuthContext.Provider value={{ authenticated: Boolean(user), user }}>
      <KeepAnswering
        projectId={PROJECT}
        run={{ items: ITEMS, scopeFilters }}
        navigate={navigate}
        billed={billed}
        unit={unit}
        {...props}
      />
    </AuthContext.Provider>,
  );
  await act(async () => {
    fireEvent.click(
      screen.getByRole("button", { name: `Keep answering new ${unit}` }),
    );
  });
  // What the confirm said, before it gives way to the outcome.
  const confirm =
    screen.queryByText(/^(Jev will answer|Resume the stopped)/)?.textContent ??
    null;
  const go = screen.queryByRole("button", { name: /^(Start|Resume)$/ });
  if (go) await act(async () => fireEvent.click(go));
  return confirm;
};

// The card alone, for a test that steps through it by hand.
const mount = ({ navigate = vi.fn(), ...props } = {}) =>
  render(
    <AuthContext.Provider value={{ authenticated: false, user: null }}>
      <KeepAnswering
        projectId={PROJECT}
        run={{ items: ITEMS, scopeFilters: [] }}
        navigate={navigate}
        billed
        {...props}
      />
    </AuthContext.Provider>,
  );
const keepAnswering = () =>
  act(async () =>
    fireEvent.click(
      screen.getByRole("button", { name: "Keep answering new traces" }),
    ),
  );
// Fills out a page of the task list with tasks over other questions.
const others = (count) =>
  Array.from({ length: count }, (_, n) => ({
    ...LIVE_ROW,
    id: `other-${n}`,
    evals_applied: ["Why did they call?"],
  }));

beforeEach(() => {
  vi.clearAllMocks();
});

describe("Keep answering", () => {
  it.each(["running", "pending", "paused"])(
    "finds the matching %s task without claiming live execution or creating another",
    async (status) => {
      const navigate = vi.fn();
      serve({ tasks: [{ ...LIVE_ROW, status }] });
      await start({ navigate });
      expect(screen.getByRole("alert")).toHaveTextContent(
        "A matching task is already saved. Check its status on the task page.",
      );
      expect(screen.getByRole("alert")).not.toHaveTextContent(
        /Live\.|already being answered/,
      );
      fireEvent.click(screen.getByRole("button", { name: "View task" }));
      expect(navigate).toHaveBeenCalledWith(`/dashboard/tasks/${EXISTING_ID}`);
      expect(http.post).not.toHaveBeenCalled();
    },
  );

  it("shows a matching paused session task as paused, and resumes it only when asked", async () => {
    const navigate = vi.fn();
    serve({
      tasks: [{ ...LIVE_ROW, row_type: "sessions", status: "paused" }],
    });
    await start({ navigate, unit: "sessions" });
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent(
      "A matching task is saved but paused. Resume it to keep answering.",
    );
    expect(alert).not.toHaveTextContent(/Task saved|already saved/);
    // Neither saved again nor resumed by Start.
    expect(http.post).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "View task" }));
    expect(navigate).toHaveBeenCalledWith(`/dashboard/tasks/${EXISTING_ID}`);

    http.post.mockResolvedValue(ok({ message: "resumed" }));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Resume" }));
    });
    expect(http.post).toHaveBeenCalledTimes(1);
    expect(http.post).toHaveBeenCalledWith(resumeUrl(EXISTING_ID), {});
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Task resumed. Check its status on the task page.",
    );
  });

  it.each([
    [
      true,
      " Every answer is billed as one eval run; TypeSafe bills its tokens to your own key.",
    ],
    [false, " TypeSafe bills its tokens to your own key."],
  ])(
    "says what resuming a paused session task answers and costs before Resume is clicked (billed: %s)",
    async (billed, billing) => {
      serve({
        tasks: [{ ...LIVE_ROW, row_type: "sessions", status: "paused" }],
      });
      await start({ unit: "sessions", billed });
      // Resumed, it answers what had activity while it was paused too: the
      // notice says so, and what answers cost, before anything is resumed.
      expect(screen.getByRole("alert")).toHaveTextContent(
        "A matching task is saved but paused. Resume it to keep answering. Besides new sessions, it answers the sessions that had activity while it was stopped and any it hadn't answered yet." +
          billing,
      );
      expect(screen.getByRole("button", { name: "Resume" })).toBeEnabled();
      expect(http.post).not.toHaveBeenCalled();
    },
  );

  it("resumes a stopped matching task where asked to, and creates none", async () => {
    serve({ tasks: [{ ...LIVE_ROW, status: "paused" }] });
    const onSaved = vi.fn();
    const navigate = vi.fn();
    const confirm = await start({ navigate, onSaved, resumeStopped: true });
    expect(confirm).toMatch(/traces that arrived while it was stopped/);
    expect(confirm).toMatch(/Every answer is billed as one eval run/);
    expect(http.post).toHaveBeenCalledTimes(1);
    expect(http.post).toHaveBeenCalledWith(resumeUrl(EXISTING_ID), {});
    expect(onSaved).toHaveBeenCalledExactlyOnceWith(EXISTING_ID);
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Task resumed. Check its status on the task page.",
    );
    fireEvent.click(screen.getByRole("button", { name: "View task" }));
    expect(navigate).toHaveBeenCalledWith(`/dashboard/tasks/${EXISTING_ID}`);
  });

  it("leaves a running matching task alone where resuming is on", async () => {
    serve({ tasks: [LIVE_ROW] });
    const onSaved = vi.fn();
    await start({ onSaved, resumeStopped: true });
    expect(http.post).not.toHaveBeenCalled();
    expect(onSaved).not.toHaveBeenCalled();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "A matching task is already saved.",
    );
  });

  it("says what a resume answers before it resumes anything", async () => {
    serve({ tasks: [{ ...LIVE_ROW, status: "paused" }] });
    mount({ resumeStopped: true });
    await keepAnswering();
    const confirm = screen.getByText(/^Resume the stopped task/).textContent;
    // What came while it was stopped is answered too, and billed.
    expect(confirm).toMatch(
      /Besides new traces, it answers the traces that arrived while it was stopped and any it hadn't answered yet\./,
    );
    expect(confirm).toMatch(/Every answer is billed as one eval run;/);
    expect(screen.getByRole("button", { name: "Resume" })).toBeInTheDocument();
    expect(http.post).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(http.post).not.toHaveBeenCalled();
  });

  it.each(["running", "pending"])(
    "leaves a stopped match stopped when a %s one is on a later page, and starts nothing",
    async (status) => {
      const navigate = vi.fn();
      serve({
        tasks: [
          { ...LIVE_ROW, id: OTHER_ID, status: "paused" },
          ...others(49),
          // Saved without a rate (every row, to the server), its project id
          // in capitals: the same task over the same view.
          {
            ...LIVE_ROW,
            status,
            sampling_rate: null,
            filters_applied: { project_id: PROJECT.toUpperCase() },
          },
        ],
      });
      await start({ navigate, resumeStopped: true });
      expect(http.post).not.toHaveBeenCalled();
      expect(screen.getByRole("alert")).toHaveTextContent(
        "A matching task is already saved.",
      );
      fireEvent.click(screen.getByRole("button", { name: "View task" }));
      expect(navigate).toHaveBeenCalledWith(`/dashboard/tasks/${EXISTING_ID}`);
      expect(
        http.get.mock.calls.some(
          ([url, { params } = {}]) =>
            url === TASKS_URL && params.page_number === 1,
        ),
      ).toBe(true);
    },
  );

  it("takes a task already answering, saved without a rate, as the one to keep", async () => {
    serve({ tasks: [{ ...LIVE_ROW, sampling_rate: null }] });
    await start({ resumeStopped: true });
    expect(http.post).not.toHaveBeenCalled();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "A matching task is already saved.",
    );
  });

  it("resumes nothing when a task starts answering before the resume is confirmed", async () => {
    const tasks = [{ ...LIVE_ROW, status: "paused" }];
    serve({ tasks });
    const navigate = vi.fn();
    mount({ navigate, resumeStopped: true });
    await keepAnswering();
    expect(screen.getByRole("button", { name: "Resume" })).toBeInTheDocument();
    // Meanwhile a matching task is started elsewhere.
    tasks.push({ ...LIVE_ROW, id: OTHER_ID, status: "running" });
    await act(async () =>
      fireEvent.click(screen.getByRole("button", { name: "Resume" })),
    );
    expect(http.post).not.toHaveBeenCalled();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "A matching task is already saved.",
    );
    fireEvent.click(screen.getByRole("button", { name: "View task" }));
    expect(navigate).toHaveBeenCalledWith(`/dashboard/tasks/${OTHER_ID}`);
  });

  it("resumes nothing when the list is too long to rule out a task already answering", async () => {
    serve({ tasks: [{ ...LIVE_ROW, status: "paused" }, ...others(1000)] });
    await start({ resumeStopped: true });
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Couldn't check whether these questions are already answered live, so nothing was started.",
    );
    expect(http.post).not.toHaveBeenCalled();
  });

  it("leaves a stopped task sampled at a lower rate alone, and saves one over every row", async () => {
    serve({ tasks: [{ ...LIVE_ROW, status: "paused", sampling_rate: 50 }] });
    const confirm = await start({ resumeStopped: true });
    expect(confirm).toMatch(/^Jev will answer this question/);
    expect(postsTo(resumeUrl(EXISTING_ID))).toHaveLength(0);
    expect(http.post).toHaveBeenCalledWith(
      CREATE_URL,
      expect.objectContaining({ sampling_rate: 100 }),
    );
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Task saved. Check its status on the task page.",
    );
  });

  it.each([
    [
      "a copy under another name",
      { name: `Copy of Instant eval (live) · ${QUESTION}` },
    ],
    ["saved without a rate", { sampling_rate: undefined }],
    [
      "sampled by a policy",
      {
        sampling_policy: { version: 1, sampling_unit: "trace", mode: "live" },
      },
    ],
    [
      "kept to some traces",
      { filters_applied: { project_id: PROJECT, trace_id: [NEW_ID] } },
    ],
    ["saved in another project", { filters_applied: { project_id: OTHER_ID } }],
  ])(
    "leaves a stopped task alone when it is %s, and saves one over this view",
    async (_why, extra) => {
      serve({ tasks: [{ ...LIVE_ROW, status: "paused", ...extra }] });
      const confirm = await start({ resumeStopped: true });
      expect(confirm).toMatch(/^Jev will answer this question/);
      expect(postsTo(resumeUrl(EXISTING_ID))).toHaveLength(0);
      expect(postsTo(CREATE_URL)).toEqual([
        [CREATE_URL, expect.objectContaining({ sampling_rate: 100 })],
      ]);
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Task saved. Check its status on the task page.",
      );
    },
  );

  it("resumes a stopped task saved without a rate, whatever its project id's case", async () => {
    serve({
      tasks: [
        {
          ...LIVE_ROW,
          status: "paused",
          sampling_rate: null,
          filters_applied: { project_id: PROJECT.toUpperCase() },
        },
      ],
    });
    await start({ resumeStopped: true });
    expect(postsTo(resumeUrl(EXISTING_ID))).toHaveLength(1);
    expect(postsTo(CREATE_URL)).toHaveLength(0);
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Task resumed. Check its status on the task page.",
    );
  });

  it("says a resume failed, and creates none", async () => {
    serve({ tasks: [{ ...LIVE_ROW, status: "paused" }] });
    http.post.mockRejectedValue(new Error("Network reply lost"));
    const onSaved = vi.fn();
    await start({ onSaved, resumeStopped: true });
    expect(screen.getByRole("alert")).toHaveTextContent(
      "The saved task couldn't be resumed. Try again.",
    );
    expect(http.post).toHaveBeenCalledTimes(1);
    expect(onSaved).not.toHaveBeenCalled();
  });

  it("acknowledges a newly saved task without claiming live execution", async () => {
    serve({
      tasks: [
        { ...LIVE_ROW, id: "other", evals_applied: ["Why did they call?"] },
      ],
    });
    const navigate = vi.fn();
    const onSaved = vi.fn();
    const confirm = await start({ navigate, onSaved });
    expect(confirm).toMatch(/billed as one eval run/);
    expect(http.post).toHaveBeenCalledTimes(1);
    expect(onSaved).toHaveBeenCalledExactlyOnceWith(NEW_ID);
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Task saved. Check its status on the task page.",
    );
    expect(screen.getByRole("alert")).not.toHaveTextContent(
      /Live\.|already being answered/,
    );
    fireEvent.click(screen.getByRole("button", { name: "View task" }));
    expect(navigate).toHaveBeenCalledWith(`/dashboard/tasks/${NEW_ID}`);
  });

  it("starts one over this view when the live task keeps to another", async () => {
    const STATUS = {
      column_id: "status",
      filter_config: {
        filter_type: "text",
        filter_op: "equals",
        filter_value: "ERROR",
      },
    };
    serve({ tasks: [LIVE_ROW] });
    await start({ scopeFilters: [STATUS] });
    expect(http.post).toHaveBeenCalledWith(
      CREATE_URL,
      expect.objectContaining({
        evals: ["c1"],
        filters: { filters: [STATUS] },
        run_type: "continuous",
      }),
    );
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Task saved. Check its status on the task page.",
    );
  });

  it.each([
    {},
    ok({}),
    ok({ id: "" }),
    ok({ id: "   " }),
    ok({ id: 123 }),
    ok({ id: {} }),
    ok({ id: "not-a-task-id" }),
    { data: { status: false, result: { id: NEW_ID } } },
    { data: { result: { id: NEW_ID } } },
  ])(
    "does not claim saving or live execution for an unreadable create reply %#",
    async (reply) => {
      serve();
      http.post.mockResolvedValue(reply);
      await start();
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Creation unconfirmed. Check Tasks before creating another.",
      );
      expect(screen.getByRole("alert")).not.toHaveTextContent(
        /Live\.|try again|retry|nothing was started/i,
      );
      expect(
        screen.queryByRole("button", { name: "View task" }),
      ).not.toBeInTheDocument();
      expect(http.post).toHaveBeenCalledTimes(1);
    },
  );

  it.each([
    new Error("Network reply lost"),
    new Error("Unreadable API contract response"),
    { statusCode: 503, result: "private provider payload" },
  ])(
    "treats a lost or rejected unreadable response as creation unconfirmed %#",
    async (error) => {
      serve();
      http.post.mockRejectedValue(error);
      await start();
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Creation unconfirmed. Check Tasks before creating another.",
      );
      expect(screen.getByRole("alert")).not.toHaveTextContent(
        /Live\.|try again|retry|nothing was started|private provider/i,
      );
      expect(
        screen.queryByRole("button", { name: "View task" }),
      ).not.toBeInTheDocument();
      expect(http.post).toHaveBeenCalledTimes(1);
    },
  );

  it("keeps safe explicit validation rejection feedback", async () => {
    serve();
    http.post.mockRejectedValue({
      statusCode: 400,
      result: "Eval configs not found for project",
    });
    await start();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Eval configs not found for project",
    );
    expect(
      screen.queryByRole("button", { name: "View task" }),
    ).not.toBeInTheDocument();
    expect(http.post).toHaveBeenCalledTimes(1);
  });

  it("distinguishes lookup failure before any create attempt", async () => {
    serve();
    http.get.mockRejectedValue(new Error("Lookup unavailable"));
    await start();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Could not check for an existing task. No new task was created.",
    );
    expect(http.post).not.toHaveBeenCalled();
  });

  it("preserves the permission gate", () => {
    serve();
    render(
      <KeepAnswering
        projectId={PROJECT}
        run={{ items: ITEMS, scopeFilters: [] }}
        navigate={vi.fn()}
        disabled
      />,
    );
    expect(
      screen.getByRole("button", { name: "Keep answering new traces" }),
    ).toBeDisabled();
    expect(http.get).not.toHaveBeenCalled();
    expect(http.post).not.toHaveBeenCalled();
  });

  it("starts nothing when it can't tell, and says why", async () => {
    serve({ tasks: [LIVE_ROW], configs: [] });
    await start();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "One of these questions' evaluators is gone, so it can't be answered live.",
    );
    expect(http.post).not.toHaveBeenCalled();
  });

  it("keeps answering a session question over new sessions", async () => {
    // The same questions are answered live per trace, which isn't this task.
    serve({ tasks: [LIVE_ROW] });
    render(
      <KeepAnswering
        projectId={PROJECT}
        run={{ items: ITEMS, scopeFilters: [] }}
        navigate={vi.fn()}
        unit="sessions"
      />,
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Keep answering new sessions" }),
    );
    // An existing session qualifies once it has new activity, so the confirm
    // doesn't promise new sessions only.
    const confirm = screen.getByText(
      /Jev will answer this question/,
    ).textContent;
    expect(confirm).toMatch(
      /for each session that matches this view's filters the next time it has activity, including sessions that started earlier\. Each session is answered once; later turns don't change its answer\./,
    );
    expect(confirm).not.toMatch(/every new session/);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Start" }));
    });
    expect(http.post).toHaveBeenCalledTimes(1);
    // The server, not this page's lookup, settles two starts at once.
    expect(http.post).toHaveBeenCalledWith(
      CREATE_URL,
      expect.objectContaining({
        row_type: "sessions",
        run_type: "continuous",
        reuse_existing: true,
      }),
    );
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Task saved. Check its status on the task page.",
    );
  });

  it("finds the session task already answering, and starts none", async () => {
    serve({ tasks: [{ ...LIVE_ROW, row_type: "sessions" }] });
    render(
      <KeepAnswering
        projectId={PROJECT}
        run={{ items: ITEMS, scopeFilters: [] }}
        navigate={vi.fn()}
        unit="sessions"
      />,
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Keep answering new sessions" }),
    );
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Start" }));
    });
    expect(screen.getByRole("alert")).toHaveTextContent(
      "A matching task is already saved. Check its status on the task page.",
    );
    expect(http.post).not.toHaveBeenCalled();
  });

  it.each([
    ["", {}],
    [" where resuming is on", { resumeStopped: true }],
  ])(
    "says what a resume answers before resuming a paused task the server hands back%s",
    async (_where, props) => {
      // A paused task over the same view that this page's lookup doesn't list
      // (another name): the server finds it and hands it back with its status.
      serve({ created: { id: EXISTING_ID, matched_status: "paused" } });
      const onSaved = vi.fn();
      const first = await start({ unit: "sessions", onSaved, ...props });
      expect(first).toMatch(/^Jev will answer this question/);
      expect(postsTo(CREATE_URL)).toHaveLength(1);
      expect(screen.queryByText(/Task saved/)).toBeNull();
      // Its own confirm: what came while it was stopped is answered too, and
      // billed. Nothing is resumed yet.
      const confirm = screen.getByText(/^Resume the stopped task/).textContent;
      expect(confirm).toMatch(
        /Besides new sessions, it answers the sessions that had activity while it was stopped and any it hadn't answered yet\./,
      );
      expect(confirm).toMatch(/Every answer is billed as one eval run;/);
      expect(postsTo(resumeUrl(EXISTING_ID))).toHaveLength(0);
      expect(onSaved).not.toHaveBeenCalled();

      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Resume" }));
      });
      expect(postsTo(resumeUrl(EXISTING_ID))).toEqual([
        [resumeUrl(EXISTING_ID), {}],
      ]);
      expect(postsTo(CREATE_URL)).toHaveLength(1);
      expect(onSaved).toHaveBeenCalledExactlyOnceWith(EXISTING_ID);
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Task resumed. Check its status on the task page.",
      );
    },
  );

  it("resumes nothing the server handed back when a task starts answering before the resume is confirmed", async () => {
    const tasks = [];
    serve({ tasks, created: { id: EXISTING_ID, matched_status: "paused" } });
    const navigate = vi.fn();
    await start({ navigate, unit: "sessions", resumeStopped: true });
    expect(screen.getByText(/^Resume the stopped task/)).toBeInTheDocument();
    // Meanwhile a matching task is started elsewhere.
    tasks.push({
      ...LIVE_ROW,
      id: OTHER_ID,
      row_type: "sessions",
      status: "running",
    });
    await act(async () =>
      fireEvent.click(screen.getByRole("button", { name: "Resume" })),
    );
    expect(postsTo(resumeUrl(EXISTING_ID))).toHaveLength(0);
    expect(postsTo(CREATE_URL)).toHaveLength(1);
    expect(screen.getByRole("alert")).toHaveTextContent(
      "A matching task is already saved.",
    );
    fireEvent.click(screen.getByRole("button", { name: "View task" }));
    expect(navigate).toHaveBeenCalledWith(`/dashboard/tasks/${OTHER_ID}`);
  });

  it("says a running task the server hands back was already saved", async () => {
    serve({ created: { id: EXISTING_ID, matched_status: "running" } });
    await start({ unit: "sessions" });
    expect(screen.getByRole("alert")).toHaveTextContent(
      "A matching task is already saved. Check its status on the task page.",
    );
  });

  it("starts over a reopened My annotations run for the signed-in user", async () => {
    // As the server keeps the run's filters: bound to the user who ran it.
    const bound = {
      column_id: "my_annotations",
      filter_config: {
        filter_type: "boolean",
        filter_op: "equals",
        filter_value: true,
        user_id: "u1",
      },
    };
    serve();
    await start({
      unit: "sessions",
      scopeFilters: [bound],
      user: { id: "u1" },
    });
    expect(postsTo(CREATE_URL)).toHaveLength(1);
    const [, body] = postsTo(CREATE_URL)[0];
    // The filter is kept; the stored user is left for the server to bind.
    expect(body.filters).toEqual({
      filters: [
        {
          column_id: "my_annotations",
          filter_config: {
            filter_type: "boolean",
            filter_op: "equals",
            filter_value: true,
          },
        },
      ],
    });
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Task saved. Check its status on the task page.",
    );
  });

  describe("a My annotations run another member started", () => {
    const MINE = {
      column_id: "my_annotations",
      filter_config: {
        filter_type: "boolean",
        filter_op: "equals",
        filter_value: true,
      },
    };
    // As the server keeps the filter: bound to one user.
    const boundTo = (userId) => ({
      ...MINE,
      filter_config: { ...MINE.filter_config, user_id: userId },
    });
    // A live task over the run's view, as list_eval_tasks returns it, over
    // one user's annotations.
    const taskOver = (userId, extra = {}) => ({
      ...LIVE_ROW,
      filters_applied: { project_id: PROJECT, filters: [boundTo(userId)] },
      ...extra,
    });
    // u1 started the run; u2 opens it.
    const OTHER_MEMBER = { user: { id: "u2" }, startedBy: "u1" };

    it("finds the starter's live task, not the viewer's, and saves none", async () => {
      // The viewer's own task over their annotations is listed first.
      serve({
        tasks: [taskOver("u2", { id: OTHER_ID }), taskOver("u1")],
      });
      const navigate = vi.fn();
      await start({
        ...OTHER_MEMBER,
        navigate,
        scopeFilters: [boundTo("u1")],
      });
      expect(screen.getByRole("alert")).toHaveTextContent(
        "A matching task is already saved. Check its status on the task page.",
      );
      fireEvent.click(screen.getByRole("button", { name: "View task" }));
      expect(navigate).toHaveBeenCalledWith(`/dashboard/tasks/${EXISTING_ID}`);
      expect(postsTo(CREATE_URL)).toHaveLength(0);
    });

    it("resumes the starter's stopped task where resuming is on", async () => {
      serve({ tasks: [taskOver("u1", { status: "paused" })] });
      const confirm = await start({
        ...OTHER_MEMBER,
        resumeStopped: true,
        scopeFilters: [boundTo("u1")],
      });
      expect(confirm).toMatch(/^Resume the stopped task/);
      expect(postsTo(resumeUrl(EXISTING_ID))).toEqual([
        [resumeUrl(EXISTING_ID), {}],
      ]);
      expect(postsTo(CREATE_URL)).toHaveLength(0);
    });

    it.each([
      ["bound to the starter", boundTo("u1")],
      ["that names no one", MINE],
    ])(
      "saves no task over a filter %s when the starter has none, as the server would bind it to the viewer",
      async (_how, filter) => {
        serve();
        await start({ ...OTHER_MEMBER, scopeFilters: [filter] });
        expect(screen.getByRole("alert")).toHaveTextContent(
          "This view filters on another person's annotations, so it can't be answered live for you.",
        );
        expect(postsTo(CREATE_URL)).toHaveLength(0);
      },
    );

    it("saves the task as before when the starter opens their own run", async () => {
      serve();
      await start({
        user: { id: "u1" },
        startedBy: "u1",
        scopeFilters: [boundTo("u1")],
      });
      expect(postsTo(CREATE_URL)).toHaveLength(1);
      // The stored user is left for the server to bind.
      expect(postsTo(CREATE_URL)[0][1].filters).toEqual({ filters: [MINE] });
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Task saved. Check its status on the task page.",
      );
    });
  });

  it("says nothing of billing where answers aren't billed", async () => {
    serve({ tasks: [LIVE_ROW] });
    const confirm = await start({ billed: false });
    expect(confirm).not.toMatch(/billed/);
    expect(confirm).not.toMatch(/answered once/);
    expect(confirm).toMatch(/\. TypeSafe bills its tokens to your own key\.$/);
  });
});
