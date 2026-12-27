import React, {
  lazy,
  Suspense,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { count } from "src/sections/projects/TracesDrawer/reader/readerText";
import { nameOf } from "src/sections/projects/TracesDrawer/reading/readingWords";
import { preloadReading } from "src/sections/projects/TracesDrawer/ReadingPlace";
import { copyToClipboard } from "src/utils/utils";
import ConversationReader from "../../conversation/ConversationReader";
import { ListContext, TopicList } from "../../conversation/ReaderList";
import useConversationWalk, {
  ALL,
  BADLY,
  useOpened,
} from "../../conversation/useConversationWalk";
import { errorCode, errorMessage, tracesQuery } from "../api/topicSessionsApi";
import { liveTopicHref } from "../live/liveModel";
import { conversationLink, focusConversation } from "./conversationMark";

// One conversation of a topic in the session screen. This file brings what the
// screen does not know: the list the person came from (Prev, Next, J, K and
// "2 of 441"), and what can be done with the conversation here: add it to a
// dataset, open the topic's fix plan, move it out of the topic, open the
// topic's sessions in Sessions (Trace for a project read by traces or calls),
// copy a link to it.

const AddDataset = lazy(
  () => import("src/components/traceDetailDrawer/addToDataset/add-dataset"),
);

/**
 * The conversation on the screen, one step ahead of the address: `[shown,
 * show(id)]`. The whole page behind it is drawn again when the address changes,
 * so the next conversation is on the screen first, and the address follows once
 * whoever goes through them rests on one.
 */
const REST_MS = 400;
function useAhead(id, open) {
  const [shown, show] = useState(id);
  const told = useRef(id);
  const tell = useRef(open);
  tell.current = open;
  // Back, Forward or a link changed it, not this.
  useEffect(() => {
    if (id === told.current) return;
    told.current = id;
    show(id);
  }, [id]);
  useEffect(() => {
    if (shown === told.current) return undefined;
    const timer = setTimeout(() => {
      told.current = shown;
      tell.current(shown);
    }, REST_MS);
    return () => clearTimeout(timer);
  }, [shown]);
  return [shown, show];
}

/** What the screen calls the thing it shows, by what Topics counts. */
export const unitOf = (one) =>
  ["session", "run", "call"].includes(one) ? one : "session";

/**
 * Add to dataset, over every trace of the conversation, also those the screen
 * has not loaded: `[adding, start]`. The traces are asked for when somebody
 * wants to add them.
 */
function useAdding(projectId, one) {
  const client = useQueryClient();
  const [adding, setAdding] = useState(null);
  const [busy, setBusy] = useState(false);
  const start = async (id, name) => {
    if (busy) return;
    // A run or a call is one trace.
    if (one !== "session") {
      setAdding({ traces: [id], name });
      return;
    }
    setBusy(true);
    try {
      const every = await client.fetchQuery(tracesQuery(projectId, id));
      const traces = [
        ...new Set(every.map((item) => item.trace_id).filter(Boolean)),
      ];
      if (traces.length) setAdding({ traces, name });
      else {
        enqueueSnackbar(`Nothing of this ${one} is stored any more.`, {
          variant: "error",
        });
      }
    } catch (error) {
      enqueueSnackbar(
        errorCode(error) === "too_many_traces"
          ? errorMessage(error, "")
          : `Couldn't read the traces of this ${one}. Try again.`,
        { variant: "error" },
      );
    } finally {
      setBusy(false);
    }
  };
  return { adding, busy, start, stop: () => setAdding(null) };
}

/**
 * `open(id)` changes the conversation, `known` is its row where it was
 * opened from, `turn` or `trace` the turn a link names. `listName` is the list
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
  endedBadlyOnly = false,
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
  const [id, show] = useAhead(addressed, open);
  // What a link says is of the opened one, not of the next one.
  const linked = id === addressed;
  const one = unitOf(unitOne);
  const [opened, onOpened] = useOpened(topicId);
  // Which part Next goes through: at first as the list it was opened from,
  // then as the screen's own list says.
  const [only, setOnly] = useState(endedBadlyOnly ? BADLY : ALL);
  // The neighbours are read ahead once somebody rests on this one.
  const [rested, setRested] = useState(null);
  const walk = useConversationWalk({
    projectId,
    topicId,
    range,
    id,
    lens,
    only,
    loaded: rested === id,
    one,
    labels,
  });
  useEffect(() => {
    const timer = setTimeout(() => setRested(id), 0);
    return () => clearTimeout(timer);
  }, [id]);
  useEffect(preloadReading, []);
  const { adding, busy, start, stop } = useAdding(projectId, one);

  const row =
    (walk.index >= 0 && walk.rowAt(walk.index)) || (linked ? from : null);
  const reading = row?.diagnosis;
  const isMoved = Boolean(moved[id]);
  const name = nameOf(reading, { ask: row?.ask, id, one });
  const actions = [
    {
      id: "dataset",
      text: "Add to dataset",
      tip: `Adds the traces of this ${one} to a dataset`,
      busy,
      onClick: () => start(id, name),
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
  // The drawer does not look after the focus itself: once it is gone, also by
  // Back, the conversation last read has it, unless something else took it.
  const last = useRef(id);
  last.current = id;
  useEffect(
    () => () => {
      setTimeout(() => {
        const at = document.activeElement;
        if (!at || at === document.body) focusConversation(last.current);
      });
    },
    [],
  );
  const copyLink = (traceId, turn) => {
    const { start: since, end } = range;
    copyToClipboard(
      conversationLink(window.location.href, {
        id,
        trace: traceId,
        start: since,
        end,
      }),
    );
    enqueueSnackbar(turn ? `Link to turn ${turn} copied` : "Link copied", {
      variant: "success",
    });
  };
  const list = {
    walk,
    only,
    onOnly: setOnly,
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
      <ConversationReader
        open
        onClose={close}
        projectId={projectId}
        unit={one}
        rowData={{ session_id: String(id) }}
        at={
          linked && (trace || named)
            ? { traceId: trace ?? undefined, turn: named ?? undefined }
            : undefined
        }
        topic={topic}
        known={row}
        labels={labels}
        // Every conversation of a topic was read.
        awaitsReading
        walk={{ ...walk, List: TopicList, onOpen: show }}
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
            handleClose={stop}
            // What broke stays in sight beside it.
            overlay
            about={`Adds the ${count(adding.traces.length, one === "session" ? "trace" : one)} of “${adding.name}”.`}
            selectedTraces={adding.traces}
            onSuccess={stop}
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
  // It was opened from the list of those that ended badly.
  endedBadlyOnly: PropTypes.bool,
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
