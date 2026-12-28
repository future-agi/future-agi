import React, {
  lazy,
  Suspense,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { enqueueSnackbar } from "notistack";
import { nameOf } from "src/sections/projects/TracesDrawer/reading/readingWords";
import { preloadReading } from "src/sections/projects/TracesDrawer/ReadingPlace";
import TracesDrawer from "src/sections/projects/TracesDrawer/TracesDrawer";
import { copyToClipboard } from "src/utils/utils";
import { ListContext, TopicList } from "../../conversation/ReaderList";
import { unitOf } from "../../conversation/readAhead";
import useConversationWalk, {
  ALL,
  useOpened,
} from "../../conversation/useConversationWalk";
import { liveTopicHref } from "../live/liveModel";
import useFocusBack, { focusAgain } from "../useFocusBack";
import { conversationLink, focusConversation } from "./conversationMark";

// One conversation of a topic in the session screen. This file brings what the
// screen does not know: the list the person came from (Prev, Next, J, K and
// "2 of 441"), and what can be done with the conversation here: open the
// topic's fix plan, move it out of the topic, open the topic's sessions in
// Sessions (Trace for a project read by traces or calls), copy a link to it.
// The traces of a session the screen itself adds to a dataset; a run or a
// call is one trace, which is added from here.

const AddDataset = lazy(
  () => import("src/components/traceDetailDrawer/addToDataset/add-dataset"),
);

/**
 * The conversation on the screen and the part of the list it is gone through
 * in, `{id, only}`, one step ahead of the address: `[shown, show]`. The whole
 * page behind it is drawn again when the address changes, so the next
 * conversation is on the screen first, and the address follows once whoever
 * goes through them rests on one.
 */
const REST_MS = 400;
const isSame = (a, b) => a.id === b.id && a.only === b.only;
function useAhead({ id, only }, openedTimes, open) {
  const [shown, show] = useState({ id, only });
  const told = useRef(shown);
  const times = useRef(openedTimes);
  const tell = useRef(open);
  tell.current = open;
  // Back, Forward, a link or the page behind changed it, not this. The page
  // counts also where it opens the one again that the address still names.
  useEffect(() => {
    const there = { id, only };
    if (times.current === openedTimes && isSame(there, told.current)) return;
    times.current = openedTimes;
    told.current = there;
    show((was) => (isSame(was, there) ? was : there));
  }, [id, only, openedTimes]);
  useEffect(() => {
    if (isSame(shown, told.current)) return undefined;
    const timer = setTimeout(() => {
      told.current = shown;
      tell.current(shown.id, shown.only);
    }, REST_MS);
    return () => clearTimeout(timer);
  }, [shown]);
  return [shown, show];
}

/**
 * `open(id, only)` changes the conversation and the part of the topic's list
 * Next goes through (`only` of useConversationWalk), both of which stand in
 * the address. `known` is its row where it was opened from, `turn` or `trace`
 * the turn a link names. `listName` is the list
 * the topic's sessions open in ("Sessions" or "Trace") and `openAll` that
 * list's address for the topic. `fixPlan` ({fix, endedBadly, onOpen}) is the
 * topic's suggested fix, with how many of its conversations ended badly in
 * words. `moved` holds the conversations moved out of the topic here.
 */
export default function TopicTranscript({
  projectId,
  lens,
  id: addressed,
  open,
  close,
  topicId,
  topicName,
  range,
  known: from = null,
  turn: named = null,
  trace = null,
  only: part = ALL,
  openedTimes = 0,
  unitOne = "session",
  labels,
  canEdit = false,
  onRemove,
  moved = {},
  onUndo,
  listName = "Sessions",
  openAll,
  fixPlan,
}) {
  const [{ id, only }, show] = useAhead(
    { id: addressed, only: part },
    openedTimes,
    open,
  );
  // What a link says is of the opened one, not of the next one.
  const linked = id === addressed;
  // The same object while the page is drawn again, for the screen looks for
  // the turn only once.
  const at = useMemo(
    () =>
      linked && (trace || named)
        ? { traceId: trace ?? undefined, turn: named ?? undefined }
        : undefined,
    [linked, trace, named],
  );
  const one = unitOf(unitOne);
  const [opened, onOpened] = useOpened(topicId);
  const walk = useConversationWalk({
    projectId,
    topicId,
    range,
    id,
    lens,
    only,
    one,
    labels,
  });
  useEffect(preloadReading, []);
  // The run or the call somebody adds to a dataset.
  const [adding, setAdding] = useState(null);

  const row =
    (walk.index >= 0 && walk.rowAt(walk.index)) || (linked ? from : null);
  const reading = row?.diagnosis;
  const isMoved = Boolean(moved[id]);
  const name = nameOf(reading, { ask: row?.ask, id, one });
  const actions = [
    one !== "session" && {
      id: "dataset",
      text: "Add to dataset",
      tip: `Adds the trace of this ${one} to a dataset`,
      onClick: () => setAdding({ traces: [id], name }),
    },
    !isMoved &&
      reading?.failure_present &&
      fixPlan?.fix && {
        id: "plan",
        text: "Fix plan",
        tip: `${fixPlan.endedBadly ? `${fixPlan.endedBadly} ` : ""}Suggested fix: ${fixPlan.fix} Opens the 4-step plan on the topic page.`,
        onClick: fixPlan.onOpen,
      },
  ].filter(Boolean);
  // Closed, also by Back, one is where one opened it: at a card, a row or a
  // quoted sentence. Whoever went on to another conversation is at that one's.
  const last = useRef(id);
  last.current = id;
  const first = useRef(null);
  if (first.current?.times !== openedTimes) {
    first.current = { times: openedTimes, id: addressed };
  }
  useFocusBack(openedTimes, (from) => {
    if (last.current === first.current.id && focusAgain(from)) return;
    focusConversation(last.current, from);
  });
  // The topic's address, for it brings the list along.
  const copyLink = (traceId, turn) => {
    const { start: since, end } = range;
    copyToClipboard(
      conversationLink(window.location.href, {
        id,
        only,
        trace: traceId,
        turn,
        start: since,
        end,
      }),
    );
    enqueueSnackbar(traceId ? "Link to this turn copied" : "Link copied", {
      variant: "success",
    });
  };
  const list = {
    walk,
    only,
    onOnly: (next) => show((was) => ({ ...was, only: next })),
    name: topicName,
    labels,
    one,
    opened,
  };
  const topic = useMemo(
    () => ({
      id: topicId,
      name: topicName ?? "",
      href: liveTopicHref(projectId, lens, topicId),
      lens,
    }),
    [projectId, lens, topicId, topicName],
  );
  const onUndoMove = typeof moved[id] === "string" ? () => onUndo?.(id) : null;
  return (
    <ListContext.Provider value={list}>
      <TracesDrawer
        open
        // The page's address names it, with a step in the history (`open` in
        // LiveTopicDetail).
        addressed
        onClose={close}
        projectId={projectId}
        unit={one}
        rowData={{ session_id: String(id) }}
        at={at}
        topic={topic}
        known={row}
        labels={labels}
        // Every conversation of a topic was read.
        awaitsReading
        walk={{
          ...walk,
          List: TopicList,
          onOpen: (next) => show((was) => ({ ...was, id: next })),
        }}
        actions={actions}
        more={
          openAll
            ? [
                {
                  id: "all",
                  text: `Open the topic in ${listName}`,
                  to: openAll.to,
                },
              ]
            : []
        }
        removal={
          canEdit && onRemove
            ? {
                topicId,
                run: (unitId) => onRemove({ unit_id: unitId }),
                movedFrom: isMoved ? topicName : null,
                onUndo: onUndoMove,
              }
            : null
        }
        copyLink={copyLink}
        onSeen={onOpened}
      />
      {adding && (
        <Suspense fallback={null}>
          <AddDataset
            actionToDataset
            handleClose={() => setAdding(null)}
            // What broke stays in sight beside it.
            overlay
            about={`Adds the ${one} “${adding.name}”.`}
            selectedTraces={adding.traces}
            onSuccess={() => setAdding(null)}
          />
        </Suspense>
      )}
    </ListContext.Provider>
  );
}
TopicTranscript.propTypes = {
  projectId: PropTypes.string.isRequired,
  lens: PropTypes.string.isRequired,
  id: PropTypes.string.isRequired,
  open: PropTypes.func.isRequired,
  close: PropTypes.func.isRequired,
  topicId: PropTypes.string.isRequired,
  topicName: PropTypes.string,
  // The page's window and filters: {start, end, cohort, filters}.
  range: PropTypes.object.isRequired,
  known: PropTypes.object,
  // The turn a link names, by its trace, or in a link sent before by the
  // number the reading gives it.
  turn: PropTypes.number,
  trace: PropTypes.string,
  // The part of the topic's list Next goes through, as the address names it.
  only: PropTypes.string,
  // Another number whenever the page opens one here.
  openedTimes: PropTypes.number,
  unitOne: PropTypes.string,
  labels: PropTypes.object,
  canEdit: PropTypes.bool,
  // Moves the conversation out; resolves truthy once moved.
  onRemove: PropTypes.func,
  // By unit id: the edit that moved it, which Undo takes back.
  moved: PropTypes.object,
  onUndo: PropTypes.func,
  listName: PropTypes.string,
  // {to, tip}: the topic's sessions in Sessions (or Trace).
  openAll: PropTypes.object,
  fixPlan: PropTypes.object,
};
