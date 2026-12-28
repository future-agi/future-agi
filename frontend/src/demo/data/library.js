/* Personas and evals, the libraries the simulate screens pick from. */
import { DAY, ago, newId, nowIso, uid } from "../ids";
import { on, reply } from "../router";
import { ENVIRONMENTS } from "./world/environments";
import { PERSONAS } from "./world/people";

const TRAITS = {
  voice: {
    conversation_speed: ["1.0"],
    finished_speaking_sensitivity: ["5"],
    interrupt_sensitivity: ["5"],
    background_sound: false,
  },
  text: {
    punctuation: "clean",
    slang_usage: "light",
    typos_frequency: "rare",
    emoji_usage: "never",
    tone: "neutral",
    verbosity: "balanced",
  },
};
const persona = (one, type, custom, i) => ({
  id: uid(`persona:${one.name}:${type}`),
  persona_type: custom ? "workspace" : "system",
  persona_type_display: custom ? "Custom" : "System",
  name: one.name,
  description: `${one.personality} ${one.occupation.toLowerCase()}. ${one.style}.`,
  gender: [one.gender],
  age_group: [one.age],
  occupation: [one.occupation],
  location: [one.location],
  personality: [one.personality],
  communication_style: [one.style],
  accent: [one.accent],
  multilingual: false,
  languages: ["English"],
  keywords: [],
  metadata: {},
  additional_instruction: "",
  is_default: !custom,
  simulation_type: type,
  created_at: ago((40 - i) * DAY),
  updated_at: ago((20 - i) * DAY),
  ...TRAITS[type],
});
const personas = PERSONAS.map((one, i) =>
  persona(one, i % 2 ? "voice" : "text", i > 4, i),
);

const listPersonas = ({ query }) => {
  const search = String(query.search ?? "").toLowerCase();
  const built = ["prebuilt", "system"].includes(query.type);
  const rows = personas.filter(
    (one) =>
      (!query.type || (one.persona_type === "system") === built) &&
      (!query.simulation_type ||
        one.simulation_type === query.simulation_type) &&
      `${one.name} ${one.description}`.toLowerCase().includes(search),
  );
  const limit = Number(query.limit ?? query.page_size) || 25;
  const page = Number(query.page) || 1;
  const answer = {
    count: rows.length,
    next: null,
    previous: null,
    results: rows.slice((page - 1) * limit, page * limit),
  };
  // Screens read the list both bare and under `result`.
  return { ...answer, status: true, result: { ...answer, current_page: page } };
};
const createPersona = ({ body }) => {
  const one = {
    ...persona(PERSONAS[0], body.simulation_type ?? "text", true, 0),
    ...body,
    id: newId("persona"),
    created_at: nowIso(),
    updated_at: nowIso(),
  };
  personas.unshift(one);
  return reply(201, one);
};
const withPersona = (handler) => (request) => {
  const one = personas.find((p) => p.id === request.params.id);
  return one
    ? handler(one, request)
    : reply(404, { detail: "This persona was not found." });
};
const editPersona = withPersona((one, { body }) =>
  Object.assign(one, body, { id: one.id, updated_at: nowIso() }),
);

const evals = [
  ...new Map(
    ENVIRONMENTS.flatMap((env) => env.evals).map((one) => [one.name, one]),
  ).values(),
];
const listEvals = ({ body }) => {
  const search = String(body.search ?? "").toLowerCase();
  const rows = evals.filter((one) => one.name.toLowerCase().includes(search));
  return {
    status: true,
    result: {
      items: rows.map((one, i) => ({
        id: one.id,
        name: one.name,
        template_type: "single",
        eval_type: "llm",
        output_type: "percentage",
        owner: "user",
        created_by_name: "Demo user",
        version_count: 1,
        current_version: "V1",
        last_updated: ago((i + 3) * DAY),
        thirty_day_chart: [],
        thirty_day_error_rate: [],
        thirty_day_run_count: 0,
        tags: ["Simulation"],
      })),
      total: rows.length,
      page: Number(body.page) || 0,
      page_size: Number(body.page_size) || 25,
    },
  };
};

export const libraryRoutes = [
  on("get /simulate/api/personas/", listPersonas),
  on("post /simulate/api/personas/", createPersona),
  on(
    "get /simulate/api/personas/{id}/",
    withPersona((one) => one),
  ),
  on("patch /simulate/api/personas/{id}/", editPersona),
  on("put /simulate/api/personas/{id}/", editPersona),
  on(
    "delete /simulate/api/personas/{id}/",
    withPersona((one) => {
      personas.splice(personas.indexOf(one), 1);
      return reply(204, null);
    }),
  ),
  on("post /model-hub/eval-templates/list/", listEvals),
  on("post /model-hub/eval-templates/list-charts/", () => ({
    status: true,
    result: {
      charts: {},
      query_complete: true,
      query_status: "complete",
      query_sampled: false,
      data_stale: false,
    },
  })),
  on("get /agentcc/gateways/{id}/config/", () => ({
    status: true,
    result: { providers: {} },
  })),
  on("get /agentcc/gateways/{id}/providers/", () => ({
    status: true,
    result: { providers: [] },
  })),
  on("get /agentcc/account-pools/models", () => ({ status: true, result: [] })),
  on("get /agentcc/gateways/", () => ({
    status: true,
    result: [
      {
        id: uid("gateway"),
        name: "Default gateway",
        base_url: "https://gateway.example.com",
        status: "healthy",
        last_health_check: nowIso(),
        provider_count: 0,
        model_count: 0,
      },
    ],
  })),
  on("post /model-hub/get-eval-template-names", () => ({
    status: true,
    result: evals.map((one) => ({
      id: one.id,
      name: one.name,
      description: one.description,
    })),
  })),
  on("post /model-hub/skills/search/", () => ({
    status: true,
    result: {
      count: 0,
      page: 1,
      page_size: 25,
      total_pages: 1,
      results: [],
      stats: { total: 0, in_production: 0, fetches_7d: 0, my_drafts: 0 },
    },
  })),
];
