import axios from "src/utils/axios";

// The topic's side of the small server of session.fixture: the list of a
// topic, the readings of its conversations and what people say of them. It is
// put before that one, which answers for the sessions.

export const TOPIC = "f0000000-0000-4000-8000-000000000001";
const BADLY = ["unresolved", "escalated"];
const NONE = {
  unresolved: 0,
  partial: 0,
  unclear: 0,
  escalated: 0,
  resolved: 0,
};

/** `readings`: what the transcript endpoint holds, by conversation, in the
 * order of the topic's list. */
export function serveTopic(readings) {
  const ids = Object.keys(readings);
  const requests = [];
  const said = [];
  const rowOf = (id) => {
    const { diagnosis, outcome, started_at: startedAt } = readings[id];
    return {
      unit_id: id,
      started_at: startedAt,
      outcome,
      user_id: "",
      chips: [],
      ask: "",
      broke_reply: "",
      broke_turn: diagnosis?.broke_turn ?? null,
      summary: "",
      moved_out: false,
      diagnosis,
    };
  };
  const wordsOn = (id) => {
    const last = said.findLast((one) => one.unit_id === id);
    const verdicts = last?.verdict
      ? [
          {
            verdict: last.verdict,
            nothing_broke: last.nothing_broke,
            turn: last.turn,
            by: { id: "me", name: "Me" },
            mine: true,
            at: "2026-12-26T14:02:00Z",
          },
        ]
      : [];
    const { read_at: readAt } = readings[id].diagnosis;
    return { unit_id: id, lens: "want", read_at: readAt, verdicts };
  };
  const answer = (path, params, body) => {
    if (path.endsWith("/sessions/")) {
      const badly = (id) => BADLY.includes(readings[id].outcome);
      const part = ids.filter(
        (id) =>
          (!params.outcome || readings[id].outcome === params.outcome) &&
          (!params.ended_badly || badly(id)),
      );
      const list = { total: part.length, next_cursor: null, daily: null };
      if (params.kind === "ids") {
        const outcomes = { ...NONE };
        part.forEach((id) => {
          outcomes[readings[id].outcome] += 1;
        });
        return {
          ...list,
          ids: part,
          rows: [],
          ...(params.outcomes ? { outcomes } : {}),
        };
      }
      const from = params.offset ?? 0;
      const rows = part.slice(from, from + (params.page_size ?? 20));
      return { ...list, rows: rows.map(rowOf) };
    }
    if (path.endsWith("/verdicts/")) {
      if (body) said.push(body);
      return wordsOn((body ?? params).unit_id);
    }
    if (path.endsWith("/transcript/")) {
      const whole = readings[params.unit_id];
      return params.words === false ? { ...whole, turns: [] } : whole;
    }
    throw new Error(`Nobody answers ${path}`);
  };
  const beside = axios.defaults.adapter;
  axios.defaults.adapter = async (config) => {
    const [path] = String(config.url).split("?");
    if (!path.includes("/tracer/topics/")) return beside(config);
    const params = config.params ?? {};
    const body = config.data ? JSON.parse(config.data) : null;
    if (!body) requests.push({ path, ...params });
    return {
      status: 200,
      data: { status: true, result: answer(path, params, body) },
      headers: {},
      config,
      request: {},
    };
  };
  return {
    /** The words people sent, in their order. */
    said,
    /** What was asked for by paths that end so. */
    asked: (end) => requests.filter(({ path }) => path.endsWith(end)),
  };
}
