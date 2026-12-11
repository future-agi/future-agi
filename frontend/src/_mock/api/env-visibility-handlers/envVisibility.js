// Mock of the backend half of env values that are not secrets, laid
// over the real API. Only values sent unlocked are kept here; a secret's value
// never is, so no decorated response can carry one.

const EMPTY = { agents: {}, envs: {} };

const unwrap = (data) => data?.result ?? data;

// The store after a request sent `sent` ({ NAME: value }) for one agent or
// environment: unlocked values kept, locked and removed names dropped.
export function record(
  store,
  group,
  id,
  sent = {},
  visibleNames = [],
  removeNames = [],
) {
  if (!id) return store;
  const visible = new Set(visibleNames);
  const held = { ...(store[group]?.[id] ?? {}) };
  Object.entries(sent).forEach(([name, value]) => {
    if (visible.has(name)) held[name] = value;
    else delete held[name];
  });
  removeNames.forEach((name) => delete held[name]);
  return { ...EMPTY, ...store, [group]: { ...store[group], [id]: held } };
}

// `/values/` with `secret` and `value` on each name.
export function decorateValues(store, agentId, data) {
  const visible = store.agents?.[agentId] ?? {};
  const body = unwrap(data);
  const listed = (body?.names ?? []).map((one) => one.name);
  const names = [
    ...(body?.names ?? []),
    // shortcut: the mock keeps values per agent, not per version; fine for a demo, gone with the mock.
    ...Object.keys(visible)
      .filter((name) => !listed.includes(name))
      .map((name) => ({
        name,
        required: false,
        made_by_environment: false,
        provider_key: false,
      })),
  ].map((one) =>
    one.name in visible
      ? { ...one, secret: false, value: visible[one.name] }
      : { ...one, secret: true, value: null },
  );
  const next = { ...body, names };
  return data?.result ? { ...data, result: next } : next;
}

// Environment detail with `settings.agent.env`; its names leave `secrets`.
export function decorateEnvironment(store, data) {
  const body = unwrap(data);
  const agent = body?.settings?.agent;
  if (!agent) return data;
  const env = {
    ...(store.agents?.[body.overview?.agent?.id] ?? {}),
    ...(store.envs?.[body.id] ?? {}),
  };
  const next = {
    ...body,
    settings: {
      ...body.settings,
      agent: {
        ...agent,
        env,
        secrets: (agent.secrets ?? []).filter((name) => !(name in env)),
        secret_refs: (agent.secret_refs ?? []).filter((name) => !(name in env)),
      },
    },
  };
  return data?.result ? { ...data, result: next } : next;
}

export const withoutVisibleNames = ({ visible_names: _names, ...body } = {}) =>
  body;

const KEY = "mock.envVisibility";

export const readStore = () => {
  try {
    return { ...EMPTY, ...JSON.parse(localStorage.getItem(KEY) || "{}") };
  } catch {
    return EMPTY;
  }
};

export const writeStore = (store) =>
  localStorage.setItem(KEY, JSON.stringify(store));
