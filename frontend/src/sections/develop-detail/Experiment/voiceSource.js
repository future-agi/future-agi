// The Voice agent run source (docs/dsx/voice-source.md §7). A voice run is
// saved as an HTTP source with `http.protocol = "voice"`: each row starts one
// simulated call from a scenario to a Simulate agent definition, and the
// call's transcript is the row's output. There is no URL. Pure.
//
//   card   {targetType: "voice", name, voice: {agent_definition_id,
//           agent_name, scenario_id, scenario_name}}
//   entry  {target_type: "http", name, variable_mapping: {},
//           http: {protocol: "voice", agent_definition_id, scenario_id}}

export const VOICE_PROTOCOL = "voice";

/** The run name a voice card starts with, until an agent is picked. */
export const VOICE_RUN_NAME = "Voice agent";

export const DEFAULT_VOICE = Object.freeze({
  agent_definition_id: null,
  agent_name: "",
  scenario_id: null,
  scenario_name: "",
});

export const VOICE_ISSUES = Object.freeze({
  agent: "Pick the voice agent to call",
  scenario: "Pick the scenario the simulated callers follow",
});

const trimmed = (v) => String(v ?? "").trim();

/** Whether stored HTTP settings are a voice source. */
export const isVoiceHttp = (http) => http?.protocol === VOICE_PROTOCOL;

/** What a voice card is missing before it can run (messages, in order). */
export function voiceIssues(item) {
  const v = item?.voice ?? {};
  return [
    ...(trimmed(v.agent_definition_id) ? [] : [VOICE_ISSUES.agent]),
    ...(trimmed(v.scenario_id) ? [] : [VOICE_ISSUES.scenario]),
  ];
}

/** The run's name: the card's own, else the agent's, else `Voice agent`. */
export function voiceRunName(item) {
  const own = trimmed(item?.runName) || trimmed(item?.name);
  if (own && own !== VOICE_RUN_NAME) return own;
  return trimmed(item?.voice?.agent_name) || VOICE_RUN_NAME;
}

/**
 * The create / edit body entry of a voice card (an HTTP source with protocol
 * `voice`): no URL; each id only once it is picked (the server answers
 * 400 naming a missing agent; the card's issues stop Run before that).
 * @param {object} item  form card
 * @param {object} [runRef]  `{run_id}` in edit mode
 */
export function voiceRunPayload(item, runRef = {}) {
  const v = item?.voice ?? {};
  const agent = trimmed(v.agent_definition_id);
  const scenario = trimmed(v.scenario_id);
  return {
    target_type: "http",
    name: voiceRunName(item),
    http: {
      protocol: VOICE_PROTOCOL,
      ...(agent ? { agent_definition_id: agent } : {}),
      ...(scenario ? { scenario_id: scenario } : {}),
    },
    variable_mapping: {},
    ...runRef,
  };
}

/** The voice card fields of stored HTTP settings (readback, copies). */
export function voiceCardOf(http = {}, name = "") {
  return {
    ...DEFAULT_VOICE,
    agent_definition_id: http?.agent_definition_id ?? null,
    agent_name: http?.agent_name ?? trimmed(name),
    scenario_id: http?.scenario_id ?? null,
    scenario_name: http?.scenario_name ?? "",
  };
}

/** `Voice agent · Support line · scenario Refunds` (review, provenance). */
export function voiceSourceLine(voice = {}) {
  const agent = trimmed(voice.agent_name);
  const scenario = trimmed(voice.scenario_name);
  return [
    "Voice agent",
    agent || null,
    scenario ? `scenario ${scenario}` : null,
  ]
    .filter(Boolean)
    .join(" · ");
}
