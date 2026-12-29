import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  useMutation,
  useMutationState,
  useQueryClient,
} from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { useGetOrCreateDefaultQueue } from "src/api/annotation-queues/annotation-queues";
import { scoreKeys, useScoresForSource } from "src/api/scores/scores";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import {
  modelHubScoresBulkCreate,
  modelHubScoresDelete,
} from "src/generated/api-contracts/api";
import {
  isLabelValueEmpty,
  isSameLabelValue,
} from "src/sections/annotations/queues/utils/label-value";

// What people answered about a session (annotation scores), and the labels of
// the project one can answer. An answer is kept the moment it is given: each
// label is saved by itself, one after the other, so that the last answer is
// the one that stays. An answer taken back is deleted, and the server brings the
// item it stood on in the project's queue in line with that.

const SOURCE = "trace_session";
// An answer on its way, from the press until the stored ones are read again,
// also after the screen it was given in was closed.
const ON_ITS_WAY = ["session-answers", "on their way"];
const resultOf = (response) =>
  response?.data?.result ?? response?.result ?? response?.data ?? response;
const keyOf = (sessionId, labelId) => `${sessionId}:${labelId}`;

/** The project's labels, those of its default queue. Asked for once somebody
 * wants to answer, for asking makes that queue where there is none. */
function useLabels(projectId, wanted) {
  const { mutate } = useGetOrCreateDefaultQueue();
  const [held, setHeld] = useState({ projectId: null, labels: null });
  const [asked, setAsked] = useState(0);
  // The labels are those of the project: from session to session they are not
  // asked for again.
  const answered = useRef(null);
  useEffect(() => {
    const question = `${projectId}:${asked}`;
    if (!projectId || !wanted || answered.current === question) return;
    answered.current = question;
    mutate(
      { projectId },
      {
        onSuccess: (response) =>
          setHeld({ projectId, labels: resultOf(response)?.labels ?? [] }),
        onError: () => {
          answered.current = null;
          setHeld((was) =>
            was.projectId === projectId ? was : { projectId, labels: [] },
          );
        },
      },
    );
  }, [projectId, wanted, asked, mutate]);
  return {
    // null: not known yet.
    labels: held.projectId === projectId ? held.labels : null,
    askAgain: useCallback(() => setAsked((n) => n + 1), []),
  };
}

/**
 * `ready`: the words are drawn; nothing is asked for before. `resting`: nor
 * are the next one's on their way, and nobody only goes by. `wanted`: the
 * label form is open, which does not wait for those.
 *
 * `state` is "loading" until the stored answers are here, or "failed" where
 * they can't be read (`readAgain`): until it is "ready" no answer is taken, for
 * it would be given without knowing what it replaces.
 */
export default function useAnswers({
  sessionId,
  projectId,
  canEdit,
  ready,
  resting,
  wanted,
}) {
  const client = useQueryClient();
  const { user } = useSafeAuthContext();
  const me = user?.email ?? null;
  const { labels, askAgain } = useLabels(
    canEdit ? projectId : null,
    ready && wanted,
  );
  const stored = useScoresForSource(SOURCE, sessionId, {
    enabled: Boolean(sessionId) && ready && (wanted || resting),
  });
  // What stands in for them while they are read is another session's.
  const scores = stored.isPlaceholderData ? undefined : stored.data;
  // Nor are they the newest while a screen that was closed still saves one.
  const screen = useId();
  const onTheirWay = useMutationState({
    filters: { mutationKey: ON_ITS_WAY, status: "pending" },
    select: (one) => one.state.variables,
  });
  const isLeft = onTheirWay.some(
    (one) => one?.source === sessionId && one.screen !== screen,
  );
  const isHere = scores !== undefined && !isLeft;
  let state = "loading";
  if (isHere) state = "ready";
  else if (stored.isError) state = "failed";

  // What is being saved or was refused, by session and label, until the
  // stored answers say the same: `{value, notes, state}`.
  const [drafts, setDrafts] = useState({});
  const draft = useCallback(
    (key, change) =>
      setDrafts((was) => {
        const next = change(was[key]);
        if (next) return { ...was, [key]: next };
        const { [key]: _gone, ...others } = was;
        return others;
      }),
    [],
  );

  const mine = useMemo(() => {
    const own = {};
    (scores ?? []).forEach((score) => {
      if (me && score.annotator_email && score.annotator_email !== me) return;
      own[score.label_id] = score;
    });
    return own;
  }, [scores, me]);

  // ---- Saving, one label after the other ----
  const { mutateAsync: save } = useMutation({
    mutationFn: ({ source, labelId, value, notes }) =>
      modelHubScoresBulkCreate({
        source_type: SOURCE,
        source_id: source,
        scores: [{ label_id: labelId, value, notes, score_source: "human" }],
        notes: "",
      }),
    // The card of the label says what failed.
    meta: { errorHandled: true },
  });
  const { mutateAsync: remove } = useMutation({
    mutationFn: ({ scoreId }) => modelHubScoresDelete(scoreId),
    meta: { errorHandled: true },
  });
  const isThere = useRef(true);
  useEffect(() => {
    isThere.current = true;
    return () => {
      isThere.current = false;
    };
  }, []);
  const jobs = useRef(new Map());
  const run = useCallback(
    async (key) => {
      const job = jobs.current.get(key);
      if (job.running) return;
      job.running = true;
      let failed = false;
      while (job.next) {
        const { source, labelId, value, notes } = job.next;
        job.next = null;
        failed = false;
        try {
          if (value === null) {
            if (job.scoreId) {
              // eslint-disable-next-line no-await-in-loop
              await remove({ scoreId: job.scoreId });
            }
            job.scoreId = null;
          } else {
            // eslint-disable-next-line no-await-in-loop
            const answer = await save({ source, labelId, value, notes });
            const { scores: saved = [], errors = [] } = resultOf(answer) ?? {};
            if (errors.length) throw new Error(errors[0]);
            job.scoreId = saved[0]?.id ?? job.scoreId;
          }
        } catch {
          failed = true;
        }
      }
      job.running = false;
      if (failed) {
        draft(key, (was) => was && { ...was, state: "failed" });
        // Its card is gone, which would say so.
        if (!isThere.current) {
          enqueueSnackbar("Your answer could not be saved.", {
            variant: "error",
          });
        }
        return;
      }
      // Also where the screen was closed meanwhile: whoever opens it again finds
      // what was saved, and not the answer before.
      await client.invalidateQueries({
        queryKey: scoreKeys.forSource(SOURCE, job.source),
        refetchType: "all",
      });
      client.invalidateQueries({
        queryKey: ["annotation-queues", "for-source"],
      });
      // The stored answers are the newest word now, unless one more was given
      // meanwhile.
      if (!job.running && !job.next) {
        draft(key, (was) =>
          was?.state === "saving" ? { ...was, state: "saved" } : was,
        );
      }
    },
    [client, draft, remove, save],
  );
  const { mutate: tell } = useMutation({
    mutationKey: ON_ITS_WAY,
    mutationFn: ({ done }) => done,
    meta: { errorHandled: true },
  });

  const answerOf = useCallback(
    (labelId) => {
      const waiting = drafts[keyOf(sessionId, labelId)];
      const stored = mine[labelId];
      if (waiting) return waiting;
      return stored
        ? { value: stored.value, notes: stored.notes ?? "", state: "saved" }
        : null;
    },
    [drafts, mine, sessionId],
  );

  /** `value` null takes the answer back. */
  const put = useCallback(
    (label, value, notes) => {
      if (!isHere) return;
      const key = keyOf(sessionId, label.id);
      const job = jobs.current.get(key) ?? { source: sessionId };
      jobs.current.set(key, job);
      job.scoreId ??= mine[label.id]?.id ?? null;
      job.next = { source: sessionId, labelId: label.id, value, notes };
      draft(key, () => ({ value, notes, state: "saving" }));
      tell({ source: sessionId, screen, done: run(key) });
    },
    [draft, isHere, mine, run, screen, sessionId, tell],
  );

  /** An answer given: the same one again takes it back. */
  const answer = useCallback(
    (label, value) => {
      const was = answerOf(label.id);
      const empty = isLabelValueEmpty(label.type, value);
      const again = was && isSameLabelValue(label.type, was.value, value);
      if (empty && !was?.value) return;
      put(label, empty || again ? null : value, was?.notes ?? "");
    },
    [answerOf, put],
  );
  /** Text and numbers: what stands in the field when one leaves it. */
  const set = useCallback(
    (label, value) => {
      const was = answerOf(label.id);
      const empty = isLabelValueEmpty(label.type, value);
      if (empty ? !was?.value : isSameLabelValue(label.type, was?.value, value))
        return;
      put(label, empty ? null : value, was?.notes ?? "");
    },
    [answerOf, put],
  );
  /** A note goes with its answer; without one it waits for it. */
  const note = useCallback(
    (label, notes) => {
      const was = answerOf(label.id);
      if (!isHere || (was?.notes ?? "") === notes) return;
      if (was?.value) put(label, was.value, notes);
      else {
        draft(keyOf(sessionId, label.id), () => ({
          value: null,
          notes,
          state: "saved",
        }));
      }
    },
    [answerOf, draft, isHere, put, sessionId],
  );
  const retry = useCallback(
    (label) => {
      const was = answerOf(label.id);
      if (was) put(label, was.value, was.notes);
    },
    [answerOf, put],
  );

  // What stands in the column: what the server has, with one's own newest.
  const given = useMemo(() => {
    const prefix = `${sessionId}:`;
    const gone = new Set();
    const newer = new Map();
    Object.entries(drafts).forEach(([key, one]) => {
      if (!key.startsWith(prefix)) return;
      const labelId = key.slice(prefix.length);
      if (one.value) newer.set(labelId, one);
      else gone.add(labelId);
    });
    const rows = (scores ?? []).flatMap((score) => {
      const isMine = mine[score.label_id] === score;
      if (isMine && gone.has(score.label_id)) return [];
      const own = isMine ? newer.get(score.label_id) : null;
      if (isMine) newer.delete(score.label_id);
      return [
        {
          key: score.id,
          name: score.label_name,
          type: score.label_type,
          settings: score.label_settings,
          value: own?.value ?? score.value,
          notes: own ? own.notes : score.notes ?? "",
          who:
            isMine && me
              ? "you"
              : score.annotator_name || score.annotator_email || "somebody",
        },
      ];
    });
    newer.forEach((one, labelId) => {
      const label = labels?.find(({ id }) => id === labelId);
      if (!label) return;
      rows.push({
        key: labelId,
        name: label.name,
        type: label.type,
        settings: label.settings,
        value: one.value,
        notes: one.notes,
        who: "you",
      });
    });
    return rows;
  }, [scores, drafts, mine, labels, me, sessionId]);

  return {
    labels,
    askAgain,
    state,
    readAgain: stored.refetch,
    answerOf,
    answer,
    set,
    note,
    retry,
    given,
  };
}
