import { PROJECT_SOURCE } from "src/utils/constants";

// The trace and span lists wait for the project's source, because simulator
// projects list voice calls instead. Every other source sends the same list
// request. Remembering the source this browser last read for a project lets a
// reload start that request alongside the project detail read instead of
// after it. The project detail response always replaces the remembered value.
const STORAGE_KEY = "observe-project-source-v1";
const MAX_PROJECTS = 50;
// Only sources known today are remembered or read back, including the
// backend's legacy `demo`. Anything else (a corrupted entry, a future source)
// reads as nothing remembered, so the list waits for project detail.
const KNOWN_SOURCES = new Set<string>([
  PROJECT_SOURCE.SIMULATOR,
  PROJECT_SOURCE.PROTOTYPE,
  PROJECT_SOURCE.OBSERVE,
  "demo",
]);

type SourceMap = Record<string, string>;

const isKnownSource = (source: unknown): source is string =>
  typeof source === "string" && KNOWN_SOURCES.has(source);

const readSources = (): SourceMap => {
  try {
    const parsed: unknown = JSON.parse(
      window.localStorage.getItem(STORAGE_KEY) || "{}",
    );
    return parsed && typeof parsed === "object" && !Array.isArray(parsed)
      ? (parsed as SourceMap)
      : {};
  } catch {
    return {};
  }
};

export const readRememberedProjectSource = (
  projectId: string | null | undefined,
): string | null => {
  if (!projectId) return null;
  const source: unknown = readSources()[projectId];
  return isKnownSource(source) ? source : null;
};

export const rememberProjectSource = (
  projectId: string | null | undefined,
  source: unknown,
): void => {
  if (!projectId || !isKnownSource(source)) return;
  try {
    const sources = readSources();
    const ids = Object.keys(sources);
    // Already the most recently read project with this source: nothing moves.
    if (ids[ids.length - 1] === projectId && sources[projectId] === source) {
      return;
    }
    // Re-insert so the most recently read project is last, even when its
    // source is unchanged, then keep the newest MAX_PROJECTS entries.
    delete sources[projectId];
    sources[projectId] = source;
    const kept = Object.entries(sources).slice(-MAX_PROJECTS);
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify(Object.fromEntries(kept)),
    );
  } catch {
    // Storage is unavailable or full: the list waits for project detail.
  }
};
