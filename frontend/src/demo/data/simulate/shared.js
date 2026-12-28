/* Small readers the simulate answers share. */
import { reply } from "../../router";
import { envById, versionOf } from "../world/environments";
import { advanceBuilds } from "../world/builds";
import {
  callsOf,
  resultCounts,
  scenarioPassRate,
  scenarioRowsOf,
} from "../world/results";

const DEFAULT_LIMIT = 25;

/** A page of a list, in the shape every paged endpoint answers with. */
export const paged = (list, query = {}, extra = {}) => {
  const limit = Number(query.limit ?? query.page_size) || DEFAULT_LIMIT;
  const page = Number(query.page) || 1;
  const pages = Math.max(1, Math.ceil(list.length / limit));
  return {
    count: list.length,
    next: page < pages ? `?page=${page + 1}` : null,
    previous: page > 1 ? `?page=${page - 1}` : null,
    total_pages: pages,
    current_page: page,
    results: list.slice((page - 1) * limit, page * limit),
    ...extra,
  };
};

export const has = (text, search) =>
  !search ||
  String(text ?? "")
    .toLowerCase()
    .includes(search.trim().toLowerCase());

export const parse = (text, fallback) => {
  try {
    return text ? JSON.parse(text) : fallback;
  } catch {
    return fallback;
  }
};

/** Runs the handler with the environment, or answers 404. */
export const withEnv =
  (handler, name = "id") =>
  (request) => {
    advanceBuilds();
    const env = envById(request.params[name]);
    return env
      ? handler(env, request)
      : reply(404, { detail: "This environment was not found." });
  };

/** The number behind a version id; the fallback without one. */
export const numberOf = (env, piece, id, fallback) =>
  env[`${piece}Versions`].find((one) => one.id === id)?.n ?? fallback;

/** `{id, label}` of a pinned version. */
export const pin = (env, piece, n) => {
  const version = n ? versionOf(env, piece, n) : null;
  return version
    ? {
        id: version.id,
        label: version.label,
        git_ref: version.ref ?? null,
        commit_sha: version.commit ?? null,
      }
    : null;
};

export const defaultsOf = (env) => ({
  agent: env.defaults?.agent ?? versionOf(env, "agent")?.n ?? null,
  environment:
    env.defaults?.environment ?? versionOf(env, "environment")?.n ?? null,
  suite: env.defaults?.suite ?? versionOf(env, "suite")?.n ?? null,
});

export const runResults = (env, run) => {
  const rows = scenarioRowsOf(callsOf(env, run));
  const counts = resultCounts(rows);
  return { rows, counts, passRate: scenarioPassRate(counts) };
};
