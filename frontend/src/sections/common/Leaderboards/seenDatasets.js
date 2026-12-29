// A board read counts the datasets the signed-in viewer can't open and
// names none. Only remember names that viewer saw on that same board.
import { useEffect, useMemo } from "react";
import { useAuthContext } from "src/auth/hooks/use-auth-context";

// Never read or migrate the old, viewer-agnostic entry.
const storageKey = (viewerId, boardId) =>
  `fa.leaderboards.seen-datasets.v2:${JSON.stringify([viewerId, boardId])}`;

function read(key) {
  try {
    const parsed = JSON.parse(window.localStorage.getItem(key));
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    return {};
  }
}

const readable = (datasets) =>
  (Array.isArray(datasets) ? datasets : []).filter((d) => d?.id && d?.name);

const UUID = /^[\da-f]{8}-[\da-f]{4}-[\da-f]{4}-[\da-f]{4}-[\da-f]{12}$/i;

function missingNames(key, datasets, count) {
  if (!key || !count) return [];
  const now = new Set(datasets.map((d) => d.id));
  const names = Object.entries(read(key))
    .filter(([id]) => !now.has(id))
    .map(([id, name]) =>
      typeof name === "string" && name !== id ? name.trim() : "",
    );
  // Only name the missing datasets when the record accounts for all of them.
  return names.length === count &&
    names.every((name) => name && !UUID.test(name))
    ? names
    : [];
}

function rememberNames(key, visible, count) {
  // A complete read replaces the record. A partial read retains old names
  // so the next visit can still explain which sources are unavailable.
  const current = Object.fromEntries(visible.map((d) => [d.id, d.name]));
  const next = count > 0 ? { ...read(key), ...current } : current;
  try {
    window.localStorage.setItem(key, JSON.stringify(next));
  } catch {
    // Storage full or blocked: the datasets stay counted, not named.
  }
}

function useViewerId() {
  const { authenticated, user } = useAuthContext();
  return authenticated ? user?.id : null;
}

/** A successful editor save can be the last time the API returns a name. */
export function useRememberSavedDatasets() {
  const viewerId = useViewerId();
  return (saved) => {
    const boardId = saved?.definition?.id;
    if (!viewerId || !boardId || !Array.isArray(saved.datasets)) return;
    rememberNames(
      storageKey(viewerId, boardId),
      readable(saved.datasets),
      saved.unavailable_dataset_count ?? 0,
    );
  };
}

/** Read remembered names and, for a fresh board read, record visible names. */
export function useHiddenDatasetNames(
  boardId,
  datasets,
  count,
  { remember = true } = {},
) {
  const viewerId = useViewerId();
  const key = viewerId && boardId ? storageKey(viewerId, boardId) : null;
  const visible = useMemo(() => readable(datasets), [datasets]);
  const names = useMemo(
    () => missingNames(key, visible, count),
    [key, visible, count],
  );
  const loaded = Array.isArray(datasets);
  useEffect(() => {
    if (!remember || !key || !loaded) return;
    rememberNames(key, visible, count);
  }, [key, visible, count, loaded, remember]);
  return names;
}
