/* Tracing: two live projects with a week of traces, and their users. */
import { DAY, HOUR, MINUTE, ago, chance, uid } from "../ids";
import { on, reply } from "../router";
import { STORE_SCENARIOS } from "./world/storeScenarios";
import { CLINIC_SCENARIOS } from "./world/otherScenarios";
import { AGENT_IDS, PERSONAS } from "./world/people";

export const ENV_PROJECTS = {
  store: { id: uid("project:store"), name: "store-support-live" },
  clinic: { id: uid("project:clinic"), name: "clinic-line-live" },
};
const PROJECTS = [
  {
    ...ENV_PROJECTS.store,
    asks: STORE_SCENARIOS,
    kind: "chat",
    daily: 220,
    agent: { id: AGENT_IDS.store, name: "Store support agent" },
  },
  {
    ...ENV_PROJECTS.clinic,
    asks: CLINIC_SCENARIOS,
    kind: "voice",
    daily: 64,
    agent: { id: AGENT_IDS.clinic, name: "Appointment line" },
  },
];
const projectById = (id) => PROJECTS.find((one) => one.id === id);

const TRACES = 60;
const traces = new Map();
export const tracesOf = (project) => {
  if (!traces.has(project.id)) {
    traces.set(
      project.id,
      Array.from({ length: TRACES }, (_, i) => {
        const id = uid(`${project.id}:trace:${i}`);
        const start = Date.parse(ago(20 * MINUTE + i * 1.7 * HOUR));
        const latency = 700 + Math.floor(chance(id) * 2600);
        const ask = project.asks[i % project.asks.length];
        const failed = chance(`${id}:f`) > 0.85;
        const tokens = 500 + Math.floor(chance(`${id}:t`) * 1500);
        return {
          id,
          trace_id: id,
          trace_name: "conversation",
          name: "conversation",
          input: ask.opening,
          output: failed ? ask.failure : ask.outcome,
          start_time: new Date(start).toISOString(),
          end_time: new Date(start + latency).toISOString(),
          created_at: new Date(start).toISOString(),
          latency,
          latency_ms: latency,
          total_tokens: tokens,
          cost: Math.round(tokens * 0.03) / 10000,
          total_cost: Math.round(tokens * 0.03) / 10000,
          status: failed ? "ERROR" : "OK",
          session_id: uid(`${project.id}:session:${Math.floor(i / 3)}`),
          user_id: PERSONAS[i % PERSONAS.length].name
            .toLowerCase()
            .replace(" ", "."),
          project_id: project.id,
        };
      }),
    );
  }
  return traces.get(project.id);
};

const listProjects = ({ query }) => {
  const search = String(query.name ?? query.search ?? "").toLowerCase();
  const rows = PROJECTS.filter((one) => one.name.includes(search));
  return {
    status: true,
    result: {
      metadata: {
        total_rows: rows.length,
        page_number: Number(query.page_number) || 0,
        page_size: Number(query.page_size) || 25,
        total_pages: 1,
      },
      table: rows.map((one) => {
        const daily = Array.from({ length: 30 }, (_, i) =>
          Math.round(one.daily * (0.7 + chance(`${one.id}:${i}`) * 0.6)),
        );
        return {
          id: one.id,
          name: one.name,
          last_30_days_vol: daily.reduce((a, b) => a + b, 0),
          daily_volume: daily,
          created_at: ago(60 * DAY),
          updated_at: ago(HOUR),
          last_active: tracesOf(one)[0].start_time,
          activity_query_complete: true,
          activity_error_code: null,
          activity_query_exact: true,
          activity_query_provenance: "rollup",
          run_count: 0,
          issues: 0,
          tags: [],
          kind: one.kind,
        };
      }),
    },
  };
};

const usersOf = () =>
  PROJECTS.flatMap((project) => {
    const byUser = Map.groupBy(tracesOf(project), (one) => one.user_id);
    return [...byUser.entries()].map(([user, list]) => {
      const sum = (key) => list.reduce((all, one) => all + one[key], 0);
      return {
        user_id: user,
        total_cost: Math.round(sum("cost") * 10000) / 10000,
        total_tokens: sum("total_tokens"),
        input_tokens: Math.round(sum("total_tokens") * 0.8),
        output_tokens: Math.round(sum("total_tokens") * 0.2),
        num_traces: list.length,
        num_sessions: new Set(list.map((one) => one.session_id)).size,
        avg_session_duration: 96,
        avg_trace_latency: Math.round(sum("latency") / list.length),
        num_llm_calls: list.length * 2,
        num_guardrails_triggered: 0,
        activated_at: list.at(-1).start_time,
        last_active: list[0].start_time,
        num_active_days: 4,
        num_traces_with_errors: list.filter((one) => one.status === "ERROR")
          .length,
        project_id: project.id,
        project_name: project.name,
        user_id_type: "custom",
        end_user_id: uid(`${project.id}:${user}`),
      };
    });
  });
const listUsers = ({ query, body }) => {
  const ask = { ...query, ...body };
  const rows = usersOf().filter(
    (one) =>
      (!ask.project_id || one.project_id === ask.project_id) &&
      (!ask.search || one.user_id.includes(String(ask.search).toLowerCase())),
  );
  return {
    status: true,
    result: { table: rows, total_count: rows.length, total_pages: 1 },
  };
};

const projectDetail = ({ params }) => {
  const project = projectById(params.id);
  return project
    ? {
        status: true,
        result: {
          id: project.id,
          name: project.name,
          trace_type: "observe",
          source: "prototype",
          config: [],
          session_config: [],
          tags: [],
          model_type: "GenerativeLLM",
          sampling_rate: 1,
          has_traces: true,
          linked_agent: project.agent,
          created_at: ago(60 * DAY),
        },
      }
    : reply(404, { detail: "This project was not found." });
};

const COLUMNS = [
  ["trace_name", "Trace Name"],
  ["input", "Input"],
  ["output", "Output"],
  ["start_time", "Timestamp"],
  ["status", "Status"],
  ["latency", "Latency"],
  ["total_tokens", "Tokens"],
  ["cost", "Cost"],
].map(([id, name]) => ({ id, name, is_visible: true }));

const listTraces = ({ query, body }) => {
  const ask = { ...query, ...body };
  const project = projectById(ask.project_id) ?? PROJECTS[0];
  const rows = tracesOf(project);
  const size = Number(ask.page_size) || 25;
  const page = Number(ask.page_number) || 0;
  return {
    status: true,
    result: {
      metadata: {
        total_rows: rows.length,
        has_more: (page + 1) * size < rows.length,
        query_complete: true,
        query_status: "complete",
        query_exact: true,
      },
      table: rows.slice(page * size, (page + 1) * size),
      config: COLUMNS,
    },
  };
};

const spanOf = (trace, name, type, parent, more = {}) => ({
  id: uid(`${trace.id}:${name}`),
  trace: trace.id,
  project: trace.project_id,
  name,
  observation_type: type,
  parent_span_id: parent,
  start_time: trace.start_time,
  end_time: trace.end_time,
  latency_ms: trace.latency_ms,
  status: trace.status,
  input: trace.input,
  output: trace.output,
  span_attributes: {},
  span_events: [],
  ...more,
});

const traceDetail = ({ params }) => {
  const trace = PROJECTS.flatMap(tracesOf).find((one) => one.id === params.id);
  if (!trace) return reply(404, { detail: "This trace was not found." });
  const root = spanOf(trace, "conversation", "agent", null);
  const answer = spanOf(trace, "reply", "llm", root.id, {
    latency_ms: Math.round(trace.latency_ms * 0.8),
    total_tokens: trace.total_tokens,
    cost: trace.cost,
  });
  const entry = (observation_span, children = []) => ({
    observation_span,
    children,
    eval_scores: [],
    annotations: [],
  });
  return {
    status: true,
    result: {
      trace: { ...trace, project: trace.project_id },
      observation_spans: [entry(root, [entry(answer)])],
      summary: {
        total_spans: 2,
        total_tokens: trace.total_tokens,
        total_cost: trace.cost,
        total_duration_ms: trace.latency_ms,
      },
      graph: {},
      issues: [],
    },
  };
};

const traceGraph = ({ query, body }) => {
  const ask = { ...query, ...body };
  const project = projectById(ask.project_id) ?? PROJECTS[0];
  const byDay = Map.groupBy(tracesOf(project), (one) =>
    one.start_time.slice(0, 10),
  );
  return {
    status: true,
    result: {
      metric_name: "latency",
      data: [...byDay].reverse().map(([day, list]) => ({
        timestamp: `${day}T00:00:00Z`,
        value: Math.round(
          list.reduce((sum, one) => sum + one.latency, 0) / list.length,
        ),
        primary_traffic: list.length,
      })),
      query_complete: true,
      query_exact: true,
      query_status: "complete",
      query_provenance: "exact_snapshot",
      query_sampled: false,
    },
  };
};

export const observeRoutes = [
  on("get /tracer/trace/list_traces_of_session/", listTraces),
  on("post /tracer/trace/list_traces_of_session/", listTraces),
  on("post /tracer/trace/get_graph_methods/", traceGraph),
  on("get /tracer/trace/{id}/", traceDetail),
  on("get /tracer/project/list_projects/", listProjects),
  on("get /tracer/project/{id}/", projectDetail),
  on("get /tracer/users/", listUsers),
  on("post /tracer/users/", listUsers),
];
