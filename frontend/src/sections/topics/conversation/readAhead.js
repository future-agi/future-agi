import {
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useSyncExternalStore,
} from "react";
import {
  notifyManager,
  QueryClientContext,
  useQueryClient,
} from "@tanstack/react-query";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { preloadReading } from "src/sections/projects/TracesDrawer/ReadingPlace";
import { readAhead as readWordsAhead } from "src/sections/projects/TracesDrawer/useSessionWords";
import { readingQuery, transcriptQuery } from "../explore/api/topicSessionsApi";

// Reading a conversation before it is opened, so that its words are there when
// it is: the next one of a walk, and the one of a card the mouse rests on.
//
// A session's words come from the session query, as the screen itself reads
// them, and beside them its reading. A run or a call has both in one answer.

const REST_MS = 150;

/** What a topic counts, as the screen calls the thing it shows. */
export const unitOf = (one) =>
  ["session", "run", "call"].includes(one) ? one : "session";

// The one place that knows what the screen reads a conversation by.
const isSession = ({ one }) => unitOf(one) === "session";
const answerOf = ({ projectId, lens, ...scope }, id) =>
  (isSession(scope) ? readingQuery : transcriptQuery)(projectId, id, lens);
const wordsKey = (id) => ["traceSession", "words", id];

/** Asks for the words and the reading of a conversation ahead, and for what
 * draws them. */
export function readAhead(client, scope, id) {
  preloadReading();
  if (isSession(scope)) {
    // Asked as the screen asks from a topic: the list is not the server's.
    readWordsAhead(client, { sessionId: id }, scope.workspaceId);
  }
  client.prefetchQuery(answerOf(scope, id));
}

/** Stops what is still on its way of it. The words of a session can't be
 * called back once they were asked for: they stay for whoever comes back. */
export function dropAhead(client, scope, id) {
  const { queryKey } = answerOf(scope, id);
  client.cancelQueries({ queryKey, exact: true }, { silent: true });
}

/** What readAhead goes by: whose conversations they are and what they are. */
export function useAheadScope({ projectId, lens, one }) {
  const { currentWorkspaceId } = useWorkspace();
  return useMemo(
    () => ({ projectId, lens, one, workspaceId: currentWorkspaceId }),
    [projectId, lens, one, currentWorkspaceId],
  );
}

/** Whether the first words of a conversation are here: nothing is read ahead
 * of another one before that. */
export function useWordsThere(scope, id) {
  const client = useQueryClient();
  const subscribe = useCallback(
    (tell) => client.getQueryCache().subscribe(notifyManager.batchCalls(tell)),
    [client],
  );
  return useSyncExternalStore(subscribe, () =>
    isSession(scope)
      ? client
          .getQueriesData({ queryKey: wordsKey(id) })
          .some(([, data]) => data !== undefined)
      : client.getQueryData(answerOf(scope, id).queryKey) !== undefined,
  );
}

/**
 * For a card or a row that opens a conversation: `ahead(id)` gives the handlers
 * that ask for it once the mouse, or the focus, rests there. `one` is what the
 * topic counts.
 */
export function useRestAhead({ projectId, lens, one }) {
  // A topic's cards are also drawn where nothing can be asked for.
  const client = useContext(QueryClientContext);
  const scope = useAheadScope({ projectId, lens, one });
  const timer = useRef(0);
  const stop = useCallback(() => clearTimeout(timer.current), []);
  useEffect(() => stop, [stop]);
  return useCallback(
    (id) => {
      if (!client) return {};
      const start = () => {
        stop();
        timer.current = setTimeout(
          () => readAhead(client, scope, String(id)),
          REST_MS,
        );
      };
      return {
        onMouseEnter: start,
        onMouseLeave: stop,
        onFocus: start,
        onBlur: stop,
      };
    },
    [client, scope, stop],
  );
}
