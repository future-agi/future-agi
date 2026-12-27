import React, { lazy, Suspense, useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { enqueueSnackbar } from "notistack";
import SideDrawer from "src/components/side-drawer";
import { count } from "src/sections/projects/TracesDrawer/reader/readerText";
import { nameOf } from "src/sections/projects/TracesDrawer/reading/readingWords";
import useVerdicts from "src/sections/projects/TracesDrawer/reading/useVerdicts";
import { copyToClipboard } from "src/utils/utils";
import ConversationReader from "../../conversation/ConversationReader";
import useConversationWalk, {
  useOpened,
} from "../../conversation/useConversationWalk";
import { useTranscript } from "../api/topicSessionsApi";
import { conversationLink, focusConversation } from "./conversationMark";

// One conversation of a topic, read in the shared reader, in a wide drawer
// at the right. This file brings what the reader does not know: the
// conversation itself, the list the person came from (Prev, Next, J, K and
// "2 of 441"), and what can be done with it: add it to a dataset, open the
// topic's fix plan, move it out of the topic, open the topic's sessions in
// Sessions (Trace for a project read by traces or calls), copy a link to it.

const AddDataset = lazy(
  () => import("src/components/traceDetailDrawer/addToDataset/add-dataset"),
);

const statusOf = (error) =>
  Number(error?.statusCode ?? error?.response?.status);

/**
 * The conversation in the reader, one step ahead of the address:
 * `[shown, show(id)]`. The whole page behind the drawer is drawn again when
 * the address changes, so the next conversation is on the screen first, and
 * the address follows once whoever goes through them rests on one.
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

/**
 * `open(id)` changes the conversation, `known` is its row where it was
 * opened from, `turn` the turn a link names. `listName` is the list the
 * topic's sessions open in ("Sessions" or "Trace") and `openAll` that list's
 * address for the topic. `fixPlan` ({fix, endedBadly, onOpen}) is the topic's
 * suggested fix, with how many of its conversations ended badly in words.
 * `moved` holds the conversations moved out of the topic here.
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
  // Both are the opened one's, not the next one's.
  const known = id === addressed ? from : null;
  const turn = id === addressed ? named : null;
  const query = useTranscript(projectId, id, lens);
  const [removing, setRemoving] = useState(false);
  const [adding, setAdding] = useState(false);
  const [opened, onOpened] = useOpened(topicId);
  // A conversation with no stored transcript is a 404: there is nothing to
  // retry, so it reads as gone, with the server's message.
  const gone = query.isError && statusOf(query.error) === 404;
  const loaded = Boolean(query.data) && !query.isError && !query.isLoading;
  const data = loaded ? query.data : null;
  // Whether Next goes only through those that ended badly: at first as in the
  // list it was opened from, then as the reader's own list says.
  const [badly, setBadly] = useState(endedBadlyOnly);
  const walk = useConversationWalk({
    projectId,
    topicId,
    range,
    id,
    lens,
    endedBadly: badly,
    loaded: loaded || query.isError,
  });
  const { verdict, over } = useVerdicts({
    projectId,
    topicId,
    lens,
    id,
    data,
    at: query.dataUpdatedAt,
    can: canEdit,
  });
  const rowAt = (k) => over(walk.rowAt(k));
  let status = "loading";
  if (gone) status = "gone";
  else if (query.isError) status = "failed";
  else if (loaded) status = "ready";

  const isMoved = Boolean(moved[id]);
  const row = (walk.index >= 0 && rowAt(walk.index)) || over(known);
  // Until the words are there the same actions stand in the same place, as
  // far as its row in the list knows them, and can't be pressed.
  const waits = status === "loading" || status === "failed";
  const inTopic = waits ? Boolean(row) : data?.topic?.id === topicId;
  // By its reading, also where its words are no longer stored.
  const reading = waits ? row?.diagnosis : data?.diagnosis;
  const broke = Boolean(reading?.failure_present);
  const traces = (data?.exchanges ?? [])
    .map((exchange) => exchange.trace_id)
    .filter(Boolean);
  const name = nameOf(reading, { ask: row?.ask, id, one: unitOne });
  const actions = [
    (waits || traces.length > 0) && {
      id: "dataset",
      text: "Add to dataset",
      tip: `Adds the ${traces.length === 1 ? "trace" : "traces"} of this ${unitOne} to a dataset`,
      busy: waits,
      onClick: () => setAdding(true),
    },
    inTopic &&
      broke &&
      fixPlan?.fix && {
        id: "plan",
        text: "Fix plan",
        tip: `${fixPlan.endedBadly ? `${fixPlan.endedBadly} ` : ""}Suggested fix: ${fixPlan.fix} Opens the 4-step plan on the topic page.`,
        busy: waits,
        onClick: fixPlan.onOpen,
      },
    inTopic &&
      canEdit &&
      onRemove && {
        id: "remove",
        text: "Remove from topic",
        tip: `Moves this ${unitOne} out of ${topicName}. You can undo it.`,
        quiet: true,
        busy: waits || removing,
        onClick: async () => {
          if (removing) return;
          setRemoving(true);
          await onRemove({ unit_id: id });
          setRemoving(false);
        },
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
  const copyLink = (no) => {
    const { start, end } = range;
    copyToClipboard(
      conversationLink(window.location.href, { id, turn: no, start, end }),
    );
    enqueueSnackbar(no ? `Link to turn ${no} copied` : "Link copied", {
      variant: "success",
    });
  };
  return (
    <SideDrawer
      open
      onClose={close}
      size="lg"
      disableRestoreFocus
      PaperProps={{
        "aria-labelledby": "reader-title",
        "aria-describedby": "reader-why reader-state",
        sx: { p: 0 },
      }}
    >
      <ConversationReader
        id={String(id)}
        status={status}
        data={data}
        verdict={verdict}
        message={query.error?.message}
        known={row}
        one={unitOne}
        labels={labels}
        topicName={topicName}
        startTurn={turn}
        walk={{ ...walk, rowAt, badly, onBadly: setBadly }}
        opened={opened}
        onOpened={onOpened}
        onOpen={show}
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
        moved={
          isMoved
            ? {
                from: topicName,
                onUndo:
                  typeof moved[id] === "string" ? () => onUndo?.(id) : null,
              }
            : null
        }
        copyLink={copyLink}
        onRetry={query.refetch}
        onClose={close}
      />
      {adding && (
        <Suspense fallback={null}>
          <AddDataset
            actionToDataset
            handleClose={() => setAdding(false)}
            // What broke stays in sight beside it.
            overlay
            about={`Adds the ${count(traces.length, "turn")} of “${name}”.`}
            selectedTraces={traces}
            onSuccess={() => setAdding(false)}
          />
        </Suspense>
      )}
    </SideDrawer>
  );
}
TopicTranscript.propTypes = {
  projectId: PropTypes.string.isRequired,
  lens: PropTypes.string.isRequired,
  id: PropTypes.string.isRequired,
  open: PropTypes.func.isRequired,
  close: PropTypes.func.isRequired,
  // The topic whose page this is: Remove from topic shows only for a
  // conversation in it.
  topicId: PropTypes.string.isRequired,
  topicName: PropTypes.string,
  // The page's window and filters: {start, end, cohort, filters}.
  range: PropTypes.object.isRequired,
  known: PropTypes.object,
  turn: PropTypes.number,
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
