import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import {
  errorCode,
  errorMessage,
  errorStatus,
  readingQuery,
  tracesQuery,
  transcriptQuery,
} from "src/sections/topics/explore/api/topicSessionsApi";
import { topicsKeys } from "src/sections/topics/explore/api/topicsKeys";
import {
  retryVerdict,
  saveVerdict,
  verdictsQuery,
} from "src/sections/topics/explore/api/verdictsApi";
import { nameOf } from "./readingWords";
import { counted, isPlaced, withMine } from "./verdictModel";

// What people say of the reading of the conversation that is open, and a
// person's own word on it. A word that is still on its way is not lost when
// one goes on to the next conversation, or closes the screen: it is sent to
// its end all the same. It shows at once, in the lists behind as well; when it
// can't be kept it is taken off again, and one is told, by the conversation's
// name.

// What was said outlives the words of its conversation in the cache.
const KEPT_MS = 30 * 60_000;
const NOBODY = [];

// The lists of the topic say the newest word on each conversation and how
// many are checked: they are told, not read again. One that is being read
// right now may have missed it.
function tellLists(client, { projectId, topicId, id }, was, now) {
  if (!topicId) return;
  const lists = { queryKey: topicsKeys.sessions(projectId, topicId) };
  client.setQueriesData(lists, (data) => {
    if (!data) return data;
    const rows = data.rows?.map((row) =>
      row.unit_id === id && row.diagnosis
        ? { ...row, diagnosis: { ...row.diagnosis, verdict: now } }
        : row,
    );
    const checked = data.ids?.includes(id)
      ? counted(data.checked, was, now)
      : data.checked;
    return { ...data, rows, checked };
  });
  client.invalidateQueries({
    ...lists,
    predicate: (query) => query.state.fetchStatus === "fetching",
  });
}

const failureWords = (error) =>
  errorStatus(error)
    ? errorMessage(error, "Try again.")
    : "Check your connection and try again.";

/**
 * `reading` (screenTypes) is that of the open conversation, null while there
 * is none, `at` when it came; `topicId` the topic whose lists are told. `can`:
 * this person may write. Returns `{list, mine, say, turnOf}`: `list` is
 * everybody's word, the newest first, `say(word)` keeps one's own (null takes
 * it back), and `turnOf(traceId)` is the number the reading gives the turn of
 * this trace, for a word that names it.
 */
export default function useVerdicts({
  projectId,
  topicId = null,
  reading,
  at,
}) {
  const client = useQueryClient();
  const id = reading?.unitId ?? null;
  const lens = reading?.lens ?? null;
  const readAt = reading?.diagnosis.read_at ?? null;
  // The row it was opened by knows the newest word alone.
  const whole = Boolean(reading) && !reading.partial;
  const query = useQuery({
    ...verdictsQuery({ projectId, lens, id, readAt }),
    enabled: whole && Boolean(readAt),
    gcTime: KEPT_MS,
    // The reading brought them; others are looked for from then on.
    initialData: () =>
      whole ? { read_at: readAt, verdicts: reading.verdicts } : undefined,
    initialDataUpdatedAt: at,
  });
  const { mutateAsync } = useMutation({
    mutationFn: saveVerdict,
    retry: retryVerdict,
    // Without a connection it fails and says so, instead of waiting for one.
    networkMode: "always",
    meta: { errorHandled: true },
  });

  // The words that are on their way, by conversation, and of each the next
  // one: only the last of what one pressed in a hurry is sent.
  const [asked, setAsked] = useState(() => new Map());
  const waiting = useRef(new Map());
  const busy = useRef(new Set());
  // What the lists were told last of a conversation whose word is on its way.
  const told = useRef(new Map());
  const tell = (job, now) => {
    tellLists(client, job, told.current.get(job.id) ?? null, now);
    told.current.set(job.id, now);
  };

  const keep = async (key) => {
    busy.current.add(key);
    while (waiting.current.has(key)) {
      const job = waiting.current.get(key);
      waiting.current.delete(key);
      const { queryKey } = verdictsQuery(job);
      const kept = () => client.getQueryData(queryKey)?.verdicts ?? NOBODY;
      try {
        const answer = await mutateAsync(job);
        await client.cancelQueries({ queryKey });
        client.setQueryData(queryKey, answer);
        if (!waiting.current.has(key)) tell(job, answer.verdicts[0] ?? null);
      } catch (error) {
        // A newer word is on its way: that one is told of, if it fails too.
        if (waiting.current.has(key)) continue;
        tell(job, kept()[0] ?? null);
        enqueueSnackbar(
          `Not saved: what you said of “${job.name}”. ${failureWords(error)}`,
          { variant: "error" },
        );
        if (errorCode(error) === "reading_changed") {
          client.invalidateQueries({
            queryKey: transcriptQuery(projectId, job.id, job.lens).queryKey,
          });
        }
      }
    }
    busy.current.delete(key);
    told.current.delete(key);
    setAsked((was) => {
      const next = new Map(was);
      next.delete(key);
      return next;
    });
  };

  // The words are of one reading: when the conversation was read again since,
  // nothing is said of the one that is on the screen.
  const sent = useMemo(() => {
    if (!reading) return NOBODY;
    if (!whole) return reading.verdicts;
    return query.data?.read_at === readAt ? query.data.verdicts : NOBODY;
  }, [reading, whole, query.data, readAt]);
  const job = asked.get(id);
  const list = useMemo(
    () => (job ? withMine(sent, job.word, job.at) : sent),
    [job, sent],
  );

  const latest = useRef(null);
  latest.current = (word) => {
    if (!whole) return;
    const next = {
      projectId,
      topicId,
      lens,
      id,
      readAt,
      word,
      name: nameOf(reading.diagnosis, { id }),
      at: new Date().toISOString(),
    };
    if (!told.current.has(id)) told.current.set(id, list[0] ?? null);
    tell(next, withMine(sent, word, next.at)[0] ?? null);
    waiting.current.set(id, next);
    setAsked((was) => new Map(was).set(id, next));
    if (!busy.current.has(id)) keep(id);
  };
  const say = useCallback((word) => latest.current(word), []);

  // The reading counts the turns in its own way, and sends the numbers of
  // those it names. Of any other the server is asked.
  const turnOf = async (traceId) => {
    const mine = reading?.named.find((one) => one.traceId === traceId);
    if (mine) return mine.turn;
    try {
      const every = await client.fetchQuery(tracesQuery(projectId, id));
      return every.find((one) => one.trace_id === traceId)?.turn ?? null;
    } catch {
      return null;
    }
  };

  // Somebody named a turn since: which trace that is comes with the reading.
  const named = list.find(isPlaced)?.turn ?? null;
  const missing =
    whole &&
    named !== null &&
    reading.named.length > 0 &&
    !reading.named.some((one) => one.turn === named);
  useEffect(() => {
    if (!missing) return;
    client.invalidateQueries({
      queryKey: readingQuery(projectId, id, lens).queryKey,
    });
  }, [client, projectId, id, lens, named, missing]);

  return {
    list,
    mine: list.find((said) => said.mine) ?? null,
    say,
    turnOf,
  };
}
