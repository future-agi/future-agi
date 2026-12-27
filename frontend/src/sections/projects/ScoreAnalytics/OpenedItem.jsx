import React, { Suspense, lazy, useEffect, useRef } from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import useObserveProjectPermissions from "src/sections/project/useObserveProjectPermissions";
import OwnAnswer, { NoAnswer, UnreadAnswer, isTyping } from "./OwnAnswer";
import ReadItem from "./ReadItem";
import { itemKey, withOwn } from "./ownAnswer";
import { ShowMore, text12 } from "./ScorePart";
import { AnswerChip } from "./scoreParts";
import { answerName, giverShort } from "./scoreText";
import useOwnAnswers from "./useOwnAnswers";

// One trace, span or session of a list on the Annotation scores page, opened
// beside the page: the list keeps its place, J and K step through it, and a
// line above the conversation says what was said of it and why, with a place
// for the reader's own answer. An answer leads on to the next one that still
// waits for the reader, with a way back.

const TraceDetailDrawer = lazy(
  () => import("src/components/traceDetail/TraceDetailDrawerV2"),
);
const SessionDrawer = lazy(
  () => import("src/sections/projects/TracesDrawer/TracesDrawer"),
);

const stay = () => {};

const shortTitle = (title) =>
  title.length > 48 ? `${title.slice(0, 47).trimEnd()}…` : title;

/** "thumbs down.", with what it is about once the list has gone on. */
function savedText(type, last, entry, scale) {
  const answer =
    type === "text"
      ? "your answer"
      : answerName(type, last.answer, scale).toLowerCase();
  if (last.key === itemKey(entry.item)) return `${answer}.`;
  return last.title
    ? `${answer} for “${shortTitle(last.title)}”.`
    : `${answer} on the one before.`;
}

/** What was said of the opened thing, and where it is in its list. */
function Said({ label, form, scale, entry, place, isPlain, name, answers }) {
  const { user, own, given, isBusy, answer, last, takeBack, left } = answers;
  // Opening is a step into the drawer: the keys go on from here.
  const ref = useRef(null);
  useEffect(() => {
    ref.current?.focus({ preventScroll: true });
  }, []);
  const said = entry.answers ? withOwn(entry.answers, given, user) : [];
  const reasons = said.filter((one) => one.comment);
  return (
    <Box
      ref={ref}
      role="group"
      aria-label={name}
      tabIndex={-1}
      data-testid="score-said"
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 0.75,
        flexShrink: 0,
        outline: "none",
        ...(isPlain
          ? {}
          : {
              px: 2,
              py: 1,
              borderBottom: "1px solid",
              borderColor: "divider",
            }),
      }}
    >
      <Box
        sx={{
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          columnGap: 1.5,
          rowGap: 0.5,
        }}
      >
        <Typography sx={{ ...text12, fontWeight: 600 }}>
          {label.name}
        </Typography>
        {entry.text && (
          <Typography
            sx={{
              ...text12,
              minWidth: 0,
              flex: "0 1 auto",
              maxWidth: "72ch",
              overflowWrap: "anywhere",
            }}
          >
            “{entry.text}”{" "}
            <Box component="span" sx={{ color: "text.secondary" }}>
              {entry.who}
            </Box>
          </Typography>
        )}
        {entry.said && (
          <Typography sx={{ ...text12, color: "text.secondary" }}>
            {entry.said}
          </Typography>
        )}
        {said.length > 0 && (
          <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.5 }}>
            {said.map((one) => (
              <AnswerChip
                key={`${one.score_source}-${one.annotator_id ?? ""}`}
                answer={one}
                type={label.type}
                scale={scale}
              />
            ))}
          </Box>
        )}
        {place && (
          <Typography
            sx={{
              ...text12,
              ml: "auto",
              color: "text.tertiary",
              whiteSpace: "nowrap",
            }}
          >
            {place}
            {left > 0 && `, ${left.toLocaleString()} open`}
          </Typography>
        )}
      </Box>
      {reasons.length > 0 && (
        <Box component="ul" sx={{ m: 0, p: 0, listStyle: "none" }}>
          {reasons.map((one) => (
            <Typography
              component="li"
              key={`${one.score_source}-${one.annotator_id ?? ""}`}
              data-testid="score-reason"
              sx={{ ...text12, overflowWrap: "anywhere", maxWidth: "84ch" }}
            >
              <Box component="span" sx={{ color: "text.secondary" }}>
                {giverShort(one)},{" "}
                {answerName(label.type, one, scale).toLowerCase()}:
              </Box>{" "}
              “{one.comment}”
            </Typography>
          ))}
        </Box>
      )}
      {answers.readAgain && <UnreadAnswer onRetry={answers.readAgain} />}
      {!answer && !answers.readAgain && <NoAnswer />}
      {answer && (
        <OwnAnswer
          label={label}
          form={form}
          scale={scale}
          own={own}
          onAnswer={answer}
          isBusy={isBusy}
        />
      )}
      {/* There from the start: only then is a change to it read out. */}
      <Typography
        role="status"
        component="div"
        sx={{
          ...text12,
          color: "text.secondary",
          "&:empty": { display: "none" },
        }}
      >
        {last && (
          <>
            Saved: {savedText(label.type, last, entry, scale)}
            {entry.answers && !left && " Nothing is left open."}{" "}
            <ShowMore onClick={takeBack} disabled={isBusy} isInline>
              Undo
            </ShowMore>
          </>
        )}
      </Typography>
    </Box>
  );
}
Said.propTypes = {
  label: PropTypes.object.isRequired,
  form: PropTypes.object,
  scale: PropTypes.object,
  entry: PropTypes.object.isRequired,
  place: PropTypes.string,
  isPlain: PropTypes.bool,
  name: PropTypes.string,
  answers: PropTypes.object.isRequired,
};

/** J and K for the session drawer; the trace drawer has them itself. */
function useStepKeys(isOn, onPrev, onNext) {
  useEffect(() => {
    if (!isOn) return undefined;
    const onKeyDown = (event) => {
      if (isTyping(event)) return;
      const step = { j: onNext, k: onPrev }[event.key.toLowerCase()];
      if (!step) return;
      event.preventDefault();
      step();
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [isOn, onPrev, onNext]);
}

/**
 * `opened` is { entries, index, total, annotate }: the list as it was when one
 * of it was pressed, so that it does not reorder under the reader, and how
 * many there are where only a part of them is listed (`onMore` reads on). An
 * entry holds the `item` and what was said of it: `answers`, a `text` with its
 * writer (`who`), or `said` in words.
 */
export default function OpenedItem({
  projectId,
  label,
  form,
  scale,
  opened,
  onMove,
  onMore,
  onClose,
  onSaved,
}) {
  const { entries, index } = opened;
  const total = opened.total ?? entries.length;
  const entry = entries[index];
  const { item } = entry;
  const { canEdit } = useObserveProjectPermissions();
  const answers = useOwnAnswers({
    label,
    projectId,
    entries,
    index,
    canAnswer: canEdit && Boolean(label),
    onMove,
    onSaved,
  });
  const isSession = item.source_type === "trace_session";
  const ahead = entries[answers.next ?? index + 1];
  const onPrev = index > 0 ? () => onMove(index - 1) : undefined;
  let onNext;
  if (index < entries.length - 1) onNext = () => onMove(index + 1);
  else if (entries.length < total) onNext = onMore;
  useStepKeys(isSession, onPrev, onNext);
  const place =
    total > 1
      ? `${(index + 1).toLocaleString()} of ${total.toLocaleString()}`
      : "";
  const name = [label?.name, place].filter(Boolean).join(", ") || undefined;
  const said = label && (
    <Said
      // Another thing, another answer of mine.
      key={itemKey(item)}
      label={label}
      form={form}
      scale={scale}
      entry={entry}
      place={place}
      isPlain={isSession}
      name={name}
      answers={answers}
    />
  );
  return (
    <Suspense fallback={null}>
      {isSession ? (
        <SessionDrawer
          key={item.session_id}
          open
          rowData={{ session_id: item.session_id }}
          projectId={projectId}
          onClose={onClose}
          // Always both: without a step of its opener the drawer follows the
          // server's order of sessions.
          onPrev={onPrev ?? stay}
          onNext={onNext ?? stay}
          hasPrev={Boolean(onPrev)}
          hasNext={Boolean(onNext)}
          notice={said}
          ariaLabel={name}
        />
      ) : (
        <TraceDetailDrawer
          // A span opens as itself: one trace can hold several listed ones.
          key={item.span_id ?? "trace"}
          open
          traceId={item.trace_id}
          initialSpanId={
            item.source_type === "observation_span" ? item.span_id : null
          }
          projectId={projectId}
          onClose={onClose}
          onPrev={onPrev}
          onNext={onNext}
          hasPrev={Boolean(onPrev)}
          hasNext={Boolean(onNext)}
          refreshParentGrid={onSaved}
          notice={said}
          ariaLabel={name}
          // One is here to judge what was said: that comes first.
          front={
            label
              ? ({ trace, entries: spans, isLoading }) => (
                  <ReadItem
                    key={itemKey(item)}
                    item={item}
                    trace={trace}
                    entries={spans}
                    isLoading={isLoading}
                    projectId={projectId}
                    aheadId={ahead?.item.trace_id}
                  />
                )
              : null
          }
          // An answer to a known score is given above the trace: no form.
          initialAnnotate={Boolean(opened.annotate) && !label}
        />
      )}
    </Suspense>
  );
}
OpenedItem.propTypes = {
  projectId: PropTypes.string,
  label: PropTypes.object,
  form: PropTypes.object,
  scale: PropTypes.object,
  opened: PropTypes.shape({
    entries: PropTypes.array.isRequired,
    index: PropTypes.number.isRequired,
    total: PropTypes.number,
    annotate: PropTypes.bool,
  }).isRequired,
  onMove: PropTypes.func.isRequired,
  onMore: PropTypes.func,
  onClose: PropTypes.func.isRequired,
  onSaved: PropTypes.func,
};
