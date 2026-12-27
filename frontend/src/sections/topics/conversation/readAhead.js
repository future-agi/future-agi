import { useCallback, useContext, useEffect, useRef } from "react";
import { QueryClientContext } from "@tanstack/react-query";
import { preloadReading } from "src/sections/projects/TracesDrawer/ReadingPlace";
import { readingQuery, transcriptQuery } from "../explore/api/topicSessionsApi";

// Reading a conversation before it is opened, so that its words are there when
// it is: the next one of a walk, and the one of a card the mouse rests on.
// What is not wanted any more is cancelled.

const REST_MS = 150;

// The one place that knows by which queries the screen reads a conversation.
const queriesOf = ({ projectId, lens }, id) => [
  transcriptQuery(projectId, id, lens),
  readingQuery(projectId, id, lens),
];

/** Asks for the words and the reading of a conversation ahead, and for what
 * draws them. */
export function readAhead(client, scope, id) {
  preloadReading();
  queriesOf(scope, id).forEach((query) => client.prefetchQuery(query));
}

/** Stops what is still on its way of it. */
export function dropAhead(client, scope, id) {
  queriesOf(scope, id).forEach(({ queryKey }) =>
    client.cancelQueries({ queryKey, exact: true }, { silent: true }),
  );
}

/**
 * For a card or a row that opens a conversation: `ahead(id)` gives the handlers
 * that ask for it once the mouse, or the focus, rests there.
 */
export function useRestAhead({ projectId, lens }) {
  // A topic's cards are also drawn where nothing can be asked for.
  const client = useContext(QueryClientContext);
  const timer = useRef(0);
  const stop = useCallback(() => clearTimeout(timer.current), []);
  useEffect(() => stop, [stop]);
  return useCallback(
    (id) => {
      if (!client) return {};
      const start = () => {
        stop();
        timer.current = setTimeout(
          () => readAhead(client, { projectId, lens }, id),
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
    [client, projectId, lens, stop],
  );
}
