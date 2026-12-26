import React, { lazy, Suspense, useState } from "react";
import PropTypes from "prop-types";
import { enqueueSnackbar } from "notistack";
import SideDrawer from "src/components/side-drawer";
import { copyToClipboard } from "src/utils/utils";
import ConversationReader from "../../conversation/ConversationReader";
import useConversationWalk, {
  useOpened,
} from "../../conversation/useConversationWalk";
import useVerdicts from "../../conversation/useVerdicts";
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
  id,
  open,
  close,
  topicId,
  topicName,
  range,
  known = null,
  turn = null,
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
  const query = useTranscript(projectId, id, lens);
  const [removing, setRemoving] = useState(false);
  const [adding, setAdding] = useState(false);
  const [opened, onOpened] = useOpened(topicId);
  // A conversation with no stored transcript is a 404: there is nothing to
  // retry, so it reads as gone, with the server's message.
  const gone = query.isError && statusOf(query.error) === 404;
  const loaded = Boolean(query.data) && !query.isError && !query.isLoading;
  const data = loaded ? query.data : null;
  const walk = useConversationWalk({
    projectId,
    topicId,
    range,
    id,
    lens,
    endedBadly: endedBadlyOnly,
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
  const leave = () => {
    close();
    // The drawer goes first; it does not look after the focus itself.
    setTimeout(() => focusConversation(id));
  };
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
      onClose={leave}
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
        walk={{ ...walk, rowAt }}
        opened={opened}
        onOpened={onOpened}
        onOpen={open}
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
        onClose={leave}
      />
      {adding && (
        <Suspense fallback={null}>
          <AddDataset
            actionToDataset
            handleClose={() => setAdding(false)}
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
