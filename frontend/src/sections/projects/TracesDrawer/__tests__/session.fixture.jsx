/* eslint-disable react/prop-types -- stand-ins for parts with their own tests */
import React from "react";
import { act, configure, screen, waitFor } from "@testing-library/react";
import { expect, vi } from "vitest";
import axios from "src/utils/axios";

// The first request of a file loads the app's contracts, which takes a while.
configure({ asyncUtilTimeout: 20_000 });

// The session screen over a small server that stands in for the API: sessions
// with their traces, ten a page, the list they stand in, their evals, the
// project's labels and what was answered. The requests go through the app's
// own axios, so its contract check reads each of them.

const app = vi.hoisted(() => ({
  workspace: null,
  canEdit: true,
  user: { email: "me@example.com" },
  comments: null,
  trace: null,
  dataset: null,
  labelsChanged: null,
}));
export { app };

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: app.workspace,
    currentWorkspaceDisplayName: "Support",
    isReady: true,
  }),
}));
vi.mock("src/sections/project/useObserveProjectPermissions", () => ({
  default: () => ({ canEdit: app.canEdit, canDelete: false }),
}));
vi.mock("src/auth/hooks/use-auth-context", async (original) => ({
  ...(await original()),
  useSafeAuthContext: () => ({ user: app.user }),
}));
vi.mock("src/components/observeComments/ObserveCommentsButton", () => ({
  default: (props) => {
    app.comments = props;
    return <button type="button">Comments</button>;
  },
}));
vi.mock("src/components/share-dialog", () => ({
  ShareDialog: ({ resourceType, resourceId, projectId }) => (
    <div
      data-testid="share-dialog"
      data-project-id={projectId || ""}
    >{`${resourceType}:${resourceId}`}</div>
  ),
}));
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: (props) => {
    app.trace = props;
    return props.open ? (
      <div data-testid="trace-detail-drawer" data-trace-id={props.traceId}>
        <button type="button" onClick={props.onClose}>
          Close trace
        </button>
      </div>
    ) : null;
  },
}));
vi.mock("src/components/traceDetailDrawer/AddLabelDrawer", () => ({
  default: ({ open, onLabelsChanged }) => {
    app.labelsChanged = onLabelsChanged;
    return open ? <div data-testid="add-label-drawer" /> : null;
  },
}));
vi.mock("src/components/traceDetailDrawer/addToDataset/add-dataset", () => ({
  default: (props) => {
    app.dataset = props;
    return <div data-testid="add-dataset">{props.about}</div>;
  },
}));

const uuid = (kind, n) =>
  `${kind}0000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
export const SESSION = (n) => uuid("a", n);
export const TRACE = (n) => uuid("b", n);
export const LABEL = (n) => uuid("c", n);
export const PROJECT = uuid("d", 1);
export const WORKSPACE = uuid("e", 1);
export const OTHER_WORKSPACE = uuid("e", 2);

const START = Date.parse("2026-12-01T10:00:00Z");

/** One trace of a session as the session query sends it. `k`: its place. */
export const traceRow = (k, over = {}) => {
  const { metrics, ...others } = over;
  return {
    trace_id: TRACE(k + 1),
    input: `Question ${k + 1}`,
    output: `Reply ${k + 1}`,
    system_metrics: {
      start_time: new Date(START + k * 2000).toISOString(),
      total_latency_ms: 500,
      total_cost: 0,
      total_tokens: 0,
      user_id: null,
      ...metrics,
    },
    evals_metrics: {},
    tool_count: 0,
    failed_tool_count: 0,
    failed_tools: [],
    run_failed: false,
    ...others,
  };
};
export const traceRows = (n, over = () => ({})) =>
  Array.from({ length: n }, (_, k) => traceRow(k, over(k)));

/** The list a session was opened from. */
export const LIST = {
  workspace_id: WORKSPACE,
  project_id: null,
  user_id: "public-user",
  filters: [
    {
      column_id: "company_id",
      property_id: "custom_attribute:company_id",
      source: "traces",
      filter_config: {
        col_type: "SPAN_ATTRIBUTE",
        filter_type: "text",
        filter_op: "in",
        filter_value: [2, 5, 10],
        attribute_value_types: ["number", "number", "number"],
      },
    },
  ],
  sort_params: [{ column_id: "total_tokens", direction: "asc" }],
  cursor_mode: false,
};

const pathOf = (config) => String(config.url).split("?")[0];
const bodyOf = (config) =>
  typeof config.data === "string" ? JSON.parse(config.data) : config.data;

/**
 * `sessions`: the traces by session, `{[id]: rows}` or `{[id]: {rows, ...what
 * the session query says of it}}`, in the order of the list. What it was asked
 * stands in `asked`; `hold` keeps answers back until they are let go, `refuse`
 * answers with an error.
 */
export function serve({
  sessions,
  evals = [],
  labels = [],
  scores = [],
  details = {},
}) {
  const order = Object.keys(sessions);
  const of = (id) =>
    Array.isArray(sessions[id]) ? { rows: sessions[id] } : sessions[id];
  const rules = [];
  const server = {
    asked: [],
    scores: [...scores],
    labels,
    details,
    evals,
    /** What was asked of the session query, in short. */
    words: () =>
      server.asked
        .filter(({ path }) => path.endsWith("/query/"))
        .map(({ path, body }) =>
          body.navigation === "only"
            ? `beside ${order.indexOf(path.split("/")[3])}`
            : `page ${body.page_number} of ${order.indexOf(path.split("/")[3])}`,
        ),
    /** Of which sessions the answers that were given were asked for. */
    answersOf: () =>
      server.asked
        .filter(({ path }) => path.endsWith("/scores/for-source/"))
        .map(({ url }) =>
          order.indexOf(
            new URL(url, "http://app").searchParams.get("source_id"),
          ),
        ),
    /** How often the results of a session's evals were asked for. */
    evalsAsked: () =>
      server.asked.filter(({ path }) => path.endsWith("/eval_logs/")).length,
    /** Keeps what fits back; the answer lets it go. */
    hold: (fits) => {
      let go;
      const rule = {
        fits,
        gate: new Promise((resolve) => {
          go = resolve;
        }),
      };
      rules.push(rule);
      return async () => {
        rules.splice(rules.indexOf(rule), 1);
        await act(async () => {
          go();
          await new Promise((resolve) => {
            setTimeout(resolve, 0);
          });
        });
      };
    },
    refuse: (fits, status = 500, data = { status: false, result: "Error" }) => {
      const rule = { fits, status, data };
      rules.push(rule);
      return () => rules.splice(rules.indexOf(rule), 1);
    },
  };

  const sessionPage = (id, body) => {
    const session = of(id);
    if (!session) return null;
    const { rows, coverage, ...facts } = session;
    const at = order.indexOf(id);
    const beside = {
      session_id: id,
      previous_session_id: order[at - 1] ?? null,
      next_session_id: order[at + 1] ?? null,
    };
    if (body.navigation === "only") {
      return { session_metadata: beside, response: [], next: false };
    }
    const from = body.page_number * body.page_size;
    return {
      session_metadata: {
        session_id: id,
        total_traces: rows.length,
        start_time: rows[0]?.system_metrics.start_time ?? null,
        duration: 12,
        total_cost: 0,
        total_tokens: 0,
        user_id: null,
        ...(body.navigation === "none" && body.page_number === 0
          ? { total_evals: server.evals.length }
          : {}),
        ...facts,
      },
      ...(coverage ? { capture_coverage: coverage } : {}),
      response: rows.slice(from, from + body.page_size),
      next: from + body.page_size < rows.length,
    };
  };

  const answer = ({ method, path, body, params }) => {
    const parts = path.split("/").filter(Boolean);
    if (path.endsWith("/query/")) return sessionPage(parts[2], body);
    if (path.endsWith("/eval_logs/")) {
      const from = params.page * params.page_size;
      return {
        total: server.evals.length,
        page: params.page,
        page_size: params.page_size,
        items: server.evals.slice(from, from + params.page_size),
      };
    }
    if (path.endsWith("/scores/for-source/")) return server.scores;
    if (path.endsWith("/get-or-create-default/")) {
      return {
        queue: { id: uuid("f", 1), name: "Default", is_default: true },
        labels: server.labels,
        action: "fetched",
        created: false,
      };
    }
    if (path.endsWith("/scores/bulk/")) {
      const saved = body.scores.map((one) => {
        const label = server.labels.find(({ id }) => id === one.label_id);
        const was = server.scores.find(
          (score) => score.label_id === one.label_id,
        );
        const score = scoreOf(label, one.value, {
          id: was?.id,
          notes: one.notes,
          source_id: body.source_id,
        });
        server.scores = [
          ...server.scores.filter((other) => other !== was),
          score,
        ];
        return score;
      });
      return { scores: saved, errors: [] };
    }
    if (method === "delete" && path.includes("/scores/")) {
      server.scores = server.scores.filter(({ id }) => !path.includes(id));
      return { deleted: true };
    }
    if (parts[0] === "tracer" && parts[1] === "trace") {
      return server.details[parts[2]] ?? null;
    }
    throw new Error(`Nobody answers ${method} ${path}`);
  };

  axios.defaults.adapter = async (config) => {
    const one = {
      method: config.method,
      url: String(config.url),
      path: pathOf(config),
      body: bodyOf(config),
      params: config.params,
    };
    server.asked.push(one);
    const reply = (status, data) => ({
      status,
      data,
      headers: {},
      config,
      request: {},
    });
    const held = rules.find((rule) => rule.gate && rule.fits(one));
    if (held) await held.gate;
    const refused = rules.find((rule) => rule.status && rule.fits(one));
    const result = refused ? null : answer(one);
    if (refused || result === null) {
      const { status, data } = refused ?? {
        status: 400,
        data: { status: false, result: "Trace session not found" },
      };
      throw Object.assign(new Error(`Request failed with ${status}`), {
        isAxiosError: true,
        config,
        response: reply(status, data),
      });
    }
    return reply(200, { status: true, result });
  };
  return server;
}

/** Fits the page `n` of the words of a session. */
export const page = (n, id) => (one) =>
  one.path.endsWith("/query/") &&
  one.body.page_number === n &&
  (!id || one.path.includes(id));
export const beside = (one) =>
  one.path.endsWith("/query/") && one.body.navigation === "only";

export const label = (n, name, type, settings = {}, over = {}) => ({
  id: LABEL(n),
  name,
  type,
  settings,
  description: "",
  allow_notes: true,
  ...over,
});
export const scoreOf = (one, value, over = {}) => ({
  source_type: "trace_session",
  source_id: SESSION(1),
  label_id: one.id,
  label_name: one.name,
  label_type: one.type,
  label_settings: one.settings,
  value,
  score_source: "human",
  notes: "",
  annotator_name: "Me",
  annotator_email: "me@example.com",
  updated_at: "2026-12-01T10:00:00Z",
  queue_id: null,
  queue_item: null,
  ...over,
  id: over.id ?? uuid("9", Number(one.id.slice(-12))),
});

// ---- What jsdom has not: the end of the words coming near ----

const observers = new Set();
/** Before each test: a browser in which nothing is near its end. */
export function resetApp() {
  Object.assign(app, {
    workspace: WORKSPACE,
    canEdit: true,
    user: { email: "me@example.com" },
    comments: null,
    trace: null,
    dataset: null,
    labelsChanged: null,
  });
  observers.clear();
  localStorage.clear();
  globalThis.IntersectionObserver = class {
    constructor(callback) {
      this.callback = callback;
    }

    observe(el) {
      this.el = el;
      observers.add(this);
    }

    unobserve() {
      observers.delete(this);
    }

    disconnect() {
      observers.delete(this);
    }
  };
  Element.prototype.scrollIntoView = vi.fn();
}
/** Scrolls so far that the end of the words is near. */
export const nearEnd = () =>
  act(async () => {
    [...observers].forEach(
      (one) => one.el.isConnected && one.callback([{ isIntersecting: true }]),
    );
  });

/** The moments the screen itself waits for, those of `moment` ms, pass only
 * when they are let go. The test takes the stand-ins back
 * (`vi.restoreAllMocks`). */
export const holdMoments = (moment = 1000) => {
  const { setTimeout: set, clearTimeout: clear } = globalThis;
  const held = new Map();
  vi.spyOn(globalThis, "setTimeout").mockImplementation((call, ms, ...more) => {
    if (ms !== moment) return set(call, ms, ...more);
    const id = set(() => {}, 0);
    held.set(id, call);
    return id;
  });
  vi.spyOn(globalThis, "clearTimeout").mockImplementation((id) => {
    held.delete(id);
    clear(id);
  });
  return () =>
    act(async () => {
      const calls = [...held.values()];
      held.clear();
      calls.forEach((call) => call());
    });
};

// ---- What is on the screen ----

export const turnsShown = () =>
  screen
    .queryAllByTestId("session-trace")
    .map((el) => Number(el.dataset.traceIndex) + 1);
export const upTo = (n, from = 1) =>
  Array.from({ length: n - from + 1 }, (_, k) => from + k);
/** Waits until these turns are the ones on the screen. */
export const showsTurns = (turns) =>
  waitFor(() => expect(turnsShown()).toEqual(turns));
export const showsSession = (id) =>
  waitFor(() =>
    expect(screen.getByTestId("session-screen").dataset.sessionId).toBe(id),
  );
