// The dataset a knowledge base was built from. The server indexes the
// dataset's rows but answers with neither the dataset nor the rows (they are
// not files), so the browser that built it remembers the dataset. Kept per
// signed-in person: another account on this browser never reads the name.
import { useContext, useMemo } from "react";
import { AuthContext } from "src/auth/context/jwt/auth-context";

const storageKey = (userId, knowledgeId) =>
  `fa.knowledge-base.dataset-source.v1:${JSON.stringify([userId, knowledgeId])}`;

function read(key) {
  try {
    const source = JSON.parse(window.localStorage.getItem(key));
    return source?.id && source?.name
      ? { id: String(source.id), name: String(source.name) }
      : null;
  } catch {
    return null;
  }
}

const useUserId = () => useContext(AuthContext)?.user?.id ?? null;

/** Returns `(knowledgeId, {id, name}) => void`, for a build that succeeded. */
export function useRememberDatasetSource() {
  const userId = useUserId();
  return (knowledgeId, dataset) => {
    if (!userId || !knowledgeId || !dataset?.id || !dataset?.name) return;
    try {
      window.localStorage.setItem(
        storageKey(userId, knowledgeId),
        JSON.stringify({ id: dataset.id, name: dataset.name }),
      );
    } catch {
      // Storage full or blocked: the page says "a dataset" without its name.
    }
  };
}

/** The remembered dataset `{id, name}`, or null. */
export function useDatasetSource(knowledgeId) {
  const userId = useUserId();
  return useMemo(
    () =>
      userId && knowledgeId ? read(storageKey(userId, knowledgeId)) : null,
    [userId, knowledgeId],
  );
}
