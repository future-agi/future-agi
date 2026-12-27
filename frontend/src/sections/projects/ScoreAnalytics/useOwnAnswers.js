import { useState } from "react";
import { useAuthContext } from "src/auth/hooks";
import {
  useCreateScore,
  useDeleteScore,
  useScoresForSource,
} from "src/api/scores/scores";
import {
  answerOf,
  isWaiting,
  itemKey,
  nextOpen,
  storedValue,
} from "./ownAnswer";

const SOURCE_ID = {
  trace: "trace_id",
  observation_span: "span_id",
  trace_session: "session_id",
};

/**
 * The reader's own answers on the way through a list: what they said of the
 * opened thing before, saving another, the next one that still waits, and
 * taking the last one back.
 */
export default function useOwnAnswers({
  label,
  projectId,
  entries,
  index,
  canAnswer,
  onMove,
  onSaved,
}) {
  const { user } = useAuthContext();
  const { item } = entries[index];
  const key = itemKey(item);
  const sourceId = item[SOURCE_ID[item.source_type]];
  const scores = useScoresForSource(item.source_type, sourceId, {
    projectId,
    enabled: Boolean(canAnswer && label && sourceId),
  });
  const { mutate: save, isPending: isSaving } = useCreateScore();
  const { mutate: remove, isPending: isRemoving } = useDeleteScore();
  // What the server holds now of what was answered on the way, null for
  // nothing: the list the page was opened with stays as it was.
  const [given, setGiven] = useState({});
  const [last, setLast] = useState(null);

  // One person can have scored a thing in two queues: the page counts the
  // answer they gave last.
  const [stored = null] = (Array.isArray(scores.data) ? scores.data : [])
    .filter(
      (score) =>
        score.label_id === label?.id &&
        Boolean(user?.id) &&
        score.annotator === user.id,
    )
    .sort((a, b) => new Date(b.created_at) - new Date(a.created_at));
  const read = (score) =>
    score && {
      ...answerOf(label.type, score.value),
      comment: score.notes?.trim() ?? "",
    };
  const mine = given[key];
  const own = mine === undefined ? read(stored) : mine;
  // The score that a press now takes the place of.
  const held =
    mine === undefined
      ? stored
      : mine && {
          value: storedValue(label.type, mine),
          notes: mine.comment,
          queue_item: stored?.queue_item,
        };

  const answer = (choice, comment) =>
    save(
      {
        sourceType: item.source_type,
        sourceId,
        projectId,
        labelId: label.id,
        value: storedValue(label.type, choice),
        // Left out, the comment that was there before would be emptied.
        notes: comment,
        ...(stored?.queue_item && { queueItemId: stored.queue_item }),
      },
      {
        onSuccess: (response) => {
          const now = { ...given, [key]: { ...choice, comment } };
          setGiven(now);
          setLast({
            key,
            index,
            title: item.title,
            sourceType: item.source_type,
            sourceId,
            answer: choice,
            scoreId: response?.data?.result?.id,
            // What stood there before the first press: a second one on the
            // same thing takes both back.
            stored: last?.key === key ? last.stored : held,
          });
          onSaved?.();
          const next = nextOpen(entries, index, now, user?.id);
          if (next != null) onMove(next);
        },
      },
    );

  const takeBack = () => {
    const undone = last;
    const onSuccess = () => {
      setGiven((now) => ({ ...now, [undone.key]: read(undone.stored) }));
      setLast(null);
      onSaved?.();
      onMove(undone.index);
    };
    const source = {
      sourceType: undone.sourceType,
      sourceId: undone.sourceId,
    };
    if (undone.stored)
      save(
        {
          ...source,
          projectId,
          labelId: label.id,
          value: undone.stored.value,
          notes: undone.stored.notes ?? "",
          ...(undone.stored.queue_item && {
            queueItemId: undone.stored.queue_item,
          }),
        },
        { onSuccess },
      );
    else remove({ ...source, scoreId: undone.scoreId }, { onSuccess });
  };

  return {
    user,
    own: own ?? null,
    given: mine,
    // Until it is known what the reader wrote before, a press could lose it.
    isBusy: isSaving || isRemoving || scores.isLoading,
    answer: canAnswer && sourceId && !scores.isLoadingError ? answer : null,
    // Set where that could not be read: until it is, there is no answering.
    readAgain: scores.isLoadingError ? () => scores.refetch() : null,
    last: last?.scoreId || last?.stored ? last : null,
    takeBack,
    // Where an answer to this one leads.
    next: nextOpen(entries, index, { ...given, [key]: true }, user?.id),
    // How many of the list still wait for the reader; none for one who may
    // give no answer.
    left: canAnswer
      ? entries.filter((entry) => isWaiting(entry, given, user?.id)).length
      : 0,
  };
}
