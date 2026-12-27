import { useCallback, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import {
  errorCode,
  errorMessage,
  errorStatus,
  transcriptQuery,
} from "src/sections/topics/explore/api/topicSessionsApi";
import { topicsKeys } from "src/sections/topics/explore/api/topicsKeys";
import {
  retryVerdict,
  saveVerdict,
  verdictsQuery,
} from "src/sections/topics/explore/api/verdictsApi";
import { nameOf } from "./readingWords";
import { counted, withMine } from "./verdictModel";

// What people say of the reading of the conversation that is open, and a
// person's own word on it. The drawer holds this, not the open conversation:
// a word that is still on its way is not lost when one goes on to the next
// one, or closes the drawer. It shows at once; when it can't be kept it is
// taken off again, and one is told, by the conversation's name.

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
 * `data` is the transcript endpoint's answer for the conversation `id`, or
 * null while it is not there, `at` when it came. `can`: this person may write.
 * Returns `{verdict, over}`: `verdict` is `{list, newest, mine, can, say}` for
 * the open conversation, null where there is no reading to judge, and
 * `over(row)` a row of the topic's list with a word that is on its way.
 */
export default function useVerdicts({
  projectId,
  topicId = null,
  lens,
  id,
  data,
  at,
  can = false,
}) {
  const client = useQueryClient();
  const readAt = data?.diagnosis?.by_model ? data.diagnosis.read_at : null;
  const query = useQuery({
    ...verdictsQuery({ projectId, lens, id, readAt }),
    enabled: Boolean(readAt),
    gcTime: KEPT_MS,
    // The transcript brought them; others are looked for from then on.
    initialData: () =>
      readAt ? { read_at: readAt, verdicts: data.verdicts ?? [] } : undefined,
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

  const keep = async (key) => {
    busy.current.add(key);
    while (waiting.current.has(key)) {
      const job = waiting.current.get(key);
      waiting.current.delete(key);
      const { queryKey } = verdictsQuery(job);
      try {
        const kept = await mutateAsync(job);
        await client.cancelQueries({ queryKey });
        const was = client.getQueryData(queryKey)?.verdicts ?? NOBODY;
        client.setQueryData(queryKey, kept);
        tellLists(client, job, was[0] ?? null, kept.verdicts[0] ?? null);
      } catch (error) {
        // A newer word is on its way: that one is told of, if it fails too.
        if (waiting.current.has(key)) continue;
        enqueueSnackbar(
          `Not saved: what you said of “${job.name}”. ${failureWords(error)}`,
          { variant: "error" },
        );
        if (errorCode(error) === "reading_changed") {
          client.invalidateQueries({
            queryKey: transcriptQuery(projectId, job.id, lens).queryKey,
          });
        }
      }
    }
    busy.current.delete(key);
    setAsked((was) => {
      const next = new Map(was);
      next.delete(key);
      return next;
    });
  };
  const latest = useRef(null);
  latest.current = (word) => {
    const job = {
      projectId,
      topicId,
      lens,
      id,
      readAt,
      word,
      name: nameOf(data.diagnosis, { id, one: data.unit_label?.one }),
      at: new Date().toISOString(),
    };
    waiting.current.set(id, job);
    setAsked((was) => new Map(was).set(id, job));
    if (!busy.current.has(id)) keep(id);
  };
  const say = useCallback((word) => latest.current(word), []);

  const over = (row) => {
    const job = row?.diagnosis && asked.get(row.unit_id);
    if (!job) return row;
    const { verdict } = row.diagnosis;
    // Taken back: what the others say is known once the answer is there.
    const others = verdict && !verdict.mine ? [verdict] : NOBODY;
    const newest = withMine(others, job.word, job.at)[0] ?? null;
    return { ...row, diagnosis: { ...row.diagnosis, verdict: newest } };
  };
  // The words are of one reading: when the conversation was read again since,
  // nothing is said of the one that is on the screen.
  const sent =
    readAt && query.data?.read_at === readAt ? query.data.verdicts : NOBODY;
  const job = asked.get(id);
  const verdict = useMemo(() => {
    if (!readAt) return null;
    const list = job ? withMine(sent, job.word, job.at) : sent;
    const mine = list.find((said) => said.mine) ?? null;
    return { list, newest: list[0] ?? null, mine, can, say };
  }, [readAt, job, sent, can, say]);
  return { verdict, over };
}
