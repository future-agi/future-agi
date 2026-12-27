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
import { whenIdle } from "src/sections/develop-detail/DataTab/whenIdle";
import { preloadReading } from "src/sections/projects/TracesDrawer/ReadingPlace";
import {
  dropAhead as dropWordsAhead,
  readAhead as readWordsAhead,
} from "src/sections/projects/TracesDrawer/useSessionWords";
import { readingQuery, transcriptQuery } from "../explore/api/topicSessionsApi";

// Reading a conversation before it is opened, so that its words are there when
// it is: the next one of a walk, the one of a card the mouse rests on, and the
// first cards in sight once the page has nothing else to do.
//
// A session's words come from the session query, as the screen itself reads
// them, and beside them its reading. A run or a call has both in one answer.

const REST_MS = 150;
// A page waits this long at most for the browser to be idle.
const IDLE_MS = 2000;
const MOST_IN_SIGHT = 3;

/** What a topic counts, as the screen calls the thing it shows. */
export const unitOf = (one) =>
  ["session", "run", "call"].includes(one) ? one : "session";

// The one place that knows what the screen reads a conversation by.
const isSession = ({ one }) => unitOf(one) === "session";
const answerOf = ({ projectId, lens, ...scope }, id) =>
  (isSession(scope) ? readingQuery : transcriptQuery)(projectId, id, lens);
const wordsKey = (id) => ["traceSession", "words", id];

/** Asks for the words and the reading of a conversation ahead, and for what
 * draws them. Resolves once they are here, or can't be had. */
export function readAhead(client, scope, id) {
  preloadReading();
  return Promise.all([
    // Asked as the screen asks from a topic: the list is not the server's.
    isSession(scope)
      ? readWordsAhead(client, { sessionId: id }, scope.workspaceId)
      : undefined,
    client.prefetchQuery(answerOf(scope, id)),
  ]);
}

/** Takes back what is still on its way of it, unless a screen waits for it by
 * now. Whoever opens it later asks anew. */
export function dropAhead(client, scope, id) {
  if (isSession(scope)) {
    dropWordsAhead(client, { sessionId: id }, scope.workspaceId);
  }
  const { queryKey } = answerOf(scope, id);
  const query = client.getQueryCache().find({ queryKey, exact: true });
  if (query && !query.getObserversCount()) {
    client.cancelQueries({ queryKey, exact: true });
  }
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

/** Runs once the page has nothing on its way any more and the browser is
 * idle; returns what calls it off. */
function whenQuiet(client, run) {
  let cancel = null;
  let isOver = false;
  let stop = () => {};
  const look = () => {
    if (isOver) return;
    if (client.isFetching()) {
      cancel?.();
      cancel = null;
    } else if (!cancel) {
      cancel = whenIdle(
        () => {
          stop();
          run();
        },
        { timeout: IDLE_MS },
      );
    }
  };
  const forget = client.getQueryCache().subscribe(look);
  stop = () => {
    isOver = true;
    forget();
    cancel?.();
  };
  look();
  return stop;
}

/**
 * Reads the first cards in sight ahead, one after the other and each once, when
 * the page is quiet. `box` holds the elements marked with these `ids`
 * (conversationMark). A card that leaves the sight, and every one while another
 * conversation is `opened`, is not wanted: what is still on its way of it is
 * taken back. Returns the ids it asked for, which nobody else takes back.
 */
export function useSightAhead(
  { projectId, lens, one },
  { box, ids, opened = null },
) {
  const client = useContext(QueryClientContext);
  const scope = useAheadScope({ projectId, lens, one });
  const asked = useRef(new Set());
  const openedNow = useRef(opened);
  openedNow.current = opened;
  const first = ids.slice(0, MOST_IN_SIGHT).map(String);
  const isPaused = Boolean(opened);
  useEffect(() => {
    if (!client || isPaused || !box.current || !first.length) return undefined;
    if (typeof IntersectionObserver !== "function") return undefined;
    const sight = new Set();
    let current = null;
    let callOff = null;
    const next = () =>
      first.find((id) => sight.has(id) && !asked.current.has(id));
    const wait = () => {
      if (callOff || current || !next()) return;
      callOff = whenQuiet(client, async () => {
        callOff = null;
        const id = next();
        if (!id) return;
        current = id;
        asked.current.add(id);
        await readAhead(client, scope, id);
        if (current !== id) return;
        current = null;
        wait();
      });
    };
    const drop = () => {
      const id = current;
      current = null;
      // The one that was opened goes on.
      if (!id || id === String(openedNow.current)) return;
      asked.current.delete(id);
      dropAhead(client, scope, id);
    };
    const observer = new IntersectionObserver(
      (entries) => {
        entries.forEach(({ target, isIntersecting }) => {
          const id = target.dataset.conversation;
          if (isIntersecting) sight.add(id);
          else sight.delete(id);
        });
        if (current && !sight.has(current)) drop();
        wait();
      },
      { threshold: 0.5 },
    );
    box.current
      .querySelectorAll("[data-conversation]")
      .forEach((card) => observer.observe(card));
    return () => {
      observer.disconnect();
      callOff?.();
      callOff = null;
      drop();
    };
    // The ids are another array in every drawing.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [client, scope, box, isPaused, first.join()]);
  return asked;
}

/**
 * For a card or a row that opens a conversation: `ahead(id)` gives the handlers
 * that ask for it once the mouse, or the focus, rests there, and take back what
 * is still on its way when that goes on to something else. `one` is what the
 * topic counts, `kept` what useSightAhead asked for.
 */
export function useRestAhead({ projectId, lens, one }, kept = null) {
  // A topic's cards are also drawn where nothing can be asked for.
  const client = useContext(QueryClientContext);
  const scope = useAheadScope({ projectId, lens, one });
  const timer = useRef(0);
  const rests = useRef(null);
  const stop = useCallback(() => {
    clearTimeout(timer.current);
    const id = rests.current;
    rests.current = null;
    if (id && !kept?.current.has(id)) dropAhead(client, scope, id);
  }, [client, scope, kept]);
  useEffect(() => stop, [stop]);
  return useCallback(
    (id) => {
      if (!client) return {};
      const start = () => {
        clearTimeout(timer.current);
        timer.current = setTimeout(() => {
          rests.current = String(id);
          readAhead(client, scope, String(id));
        }, REST_MS);
      };
      return {
        onMouseEnter: start,
        onMouseLeave: stop,
        onFocus: start,
        onBlur: stop,
        // It is being opened: the screen comes over the page, and what it
        // waits for is not taken back when the mouse finds itself elsewhere.
        onPointerDown: () => {
          clearTimeout(timer.current);
          rests.current = null;
        },
      };
    },
    [client, scope, stop],
  );
}
