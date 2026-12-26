import React, { Suspense, lazy, useEffect, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, ButtonBase, Typography } from "@mui/material";
import { useAuthContext } from "src/auth/hooks";
import { useCreateScore } from "src/api/scores/scores";
import Iconify from "src/components/iconify";
import useObserveProjectPermissions from "src/sections/project/useObserveProjectPermissions";
import { dsRadius } from "src/theme/ds-tokens";
import { AnswerChip, FOCUS_SX } from "./scoreParts";
import { valueName } from "./scoreText";

// One trace, span or session of a list on the Annotation scores page, opened
// beside the page: the list keeps its place, J and K step through it, and a
// line above the conversation says what was said of it, with a place for the
// reader's own answer.

const TraceDetailDrawer = lazy(
  () => import("src/components/traceDetail/TraceDetailDrawerV2"),
);
const SessionDrawer = lazy(
  () => import("src/sections/projects/TracesDrawer/TracesDrawer"),
);

const SOURCE_ID = {
  trace: "trace_id",
  observation_span: "span_id",
  trace_session: "session_id",
};

const text12 = { fontSize: 12, lineHeight: "18px" };

const isOnePress = (label) =>
  label?.type === "thumbs_up_down" || label?.type === "star";

/** The two kinds of score that one press answers. */
function OwnAnswer({ label, stars, value, onAnswer, isSaving }) {
  const isThumbs = label.type === "thumbs_up_down";
  const choices = isThumbs
    ? [
        ["up", "solar:like-linear", "solar:like-bold"],
        ["down", "solar:dislike-linear", "solar:dislike-bold"],
      ]
    : [...Array(stars).keys()].map((index) => [
        index + 1,
        "solar:star-linear",
        "solar:star-bold",
      ]);
  const isOn = (choice) => (isThumbs ? value === choice : value >= choice);
  return (
    <Box
      role="group"
      aria-label={`Your answer to ${label.name}`}
      sx={{ display: "flex", alignItems: "center", gap: 0.25 }}
    >
      <Typography sx={{ ...text12, color: "text.secondary", mr: 0.5 }}>
        {value == null ? "Your answer" : "You said"}
      </Typography>
      {choices.map(([choice, icon, chosen]) => (
        <ButtonBase
          key={choice}
          disabled={isSaving}
          aria-pressed={value === choice}
          aria-label={
            isThumbs
              ? valueName(label.type, choice)
              : `${choice} ${choice === 1 ? "star" : "stars"}`
          }
          onClick={() => onAnswer(choice)}
          sx={{
            width: isThumbs ? 28 : 24,
            height: 28,
            borderRadius: `${dsRadius.sm}px`,
            color: isOn(choice) ? "text.primary" : "text.tertiary",
            "&:hover": { bgcolor: "action.hover", color: "text.primary" },
            ...FOCUS_SX,
          }}
        >
          <Iconify icon={isOn(choice) ? chosen : icon} width={16} />
        </ButtonBase>
      ))}
    </Box>
  );
}
OwnAnswer.propTypes = {
  label: PropTypes.object.isRequired,
  stars: PropTypes.number,
  value: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
  onAnswer: PropTypes.func.isRequired,
  isSaving: PropTypes.bool,
};

/** What was said of the opened thing, and where it is in its list. */
function Said({
  label,
  scale,
  entry,
  place,
  isPlain,
  canAnswer,
  onSaved,
  annotate,
}) {
  const { user } = useAuthContext();
  const { mutate, isPending } = useCreateScore();
  const { item } = entry;
  const sourceId = item[SOURCE_ID[item.source_type]];
  const [mine, setMine] = useState(null);
  const answers = (entry.answers ?? []).map((answer) =>
    mine && answer.annotator_id === user?.id ? { ...answer, ...mine } : answer,
  );
  const own =
    answers.find((answer) => answer.annotator_id === user?.id) ?? mine;
  const onePress = isOnePress(label);
  const answer = (choice) =>
    mutate(
      {
        sourceType: item.source_type,
        sourceId,
        labelId: label.id,
        value: label.type === "star" ? { rating: choice } : { value: choice },
      },
      {
        onSuccess: () => {
          setMine(
            label.type === "star"
              ? { value: choice, values: [] }
              : { value: null, values: [choice] },
          );
          onSaved?.();
        },
      },
    );
  return (
    <Box
      data-testid="score-said"
      sx={{
        display: "flex",
        flexWrap: "wrap",
        alignItems: "center",
        columnGap: 1.5,
        rowGap: 0.5,
        ...(isPlain
          ? {}
          : {
              px: 2,
              py: 0.75,
              borderBottom: "1px solid",
              borderColor: "divider",
            }),
      }}
    >
      <Typography sx={{ ...text12, fontWeight: 600 }}>{label.name}</Typography>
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
      {answers.length > 0 && (
        <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.5 }}>
          {answers.map((one) => (
            <AnswerChip
              key={`${one.score_source}-${one.annotator_id ?? ""}`}
              answer={one}
              type={label.type}
              scale={scale}
            />
          ))}
        </Box>
      )}
      {canAnswer && onePress && sourceId && (
        <OwnAnswer
          label={label}
          stars={scale?.max ?? 5}
          value={label.type === "star" ? own?.value : own?.values?.[0]}
          onAnswer={answer}
          isSaving={isPending}
        />
      )}
      {canAnswer && !onePress && annotate && (
        <Button size="small" variant="outlined" onClick={annotate}>
          Add your answer
        </Button>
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
        </Typography>
      )}
    </Box>
  );
}
Said.propTypes = {
  label: PropTypes.object.isRequired,
  scale: PropTypes.object,
  entry: PropTypes.object.isRequired,
  place: PropTypes.string,
  isPlain: PropTypes.bool,
  canAnswer: PropTypes.bool,
  onSaved: PropTypes.func,
  annotate: PropTypes.func,
};

/** J and K for the session drawer; the trace drawer has them itself. */
function useStepKeys(isOn, onPrev, onNext) {
  useEffect(() => {
    if (!isOn) return undefined;
    const onKeyDown = (event) => {
      if (
        event.defaultPrevented ||
        event.altKey ||
        event.ctrlKey ||
        event.metaKey ||
        event.shiftKey ||
        event.target.closest?.("input, textarea, [contenteditable=true]")
      )
        return;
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
 * `opened` is { entries, index, annotate }: the list as it was when one of it
 * was pressed, so that it does not reorder under the reader. An entry holds
 * the `item` and what was said of it: `answers`, a `text` with its writer
 * (`who`), or `said` in words.
 */
export default function OpenedItem({
  projectId,
  label,
  scale,
  opened,
  onMove,
  onClose,
  onSaved,
}) {
  const { entries, index } = opened;
  const entry = entries[index];
  const { item } = entry;
  const { canEdit } = useObserveProjectPermissions();
  const isSession = item.source_type === "trace_session";
  const onPrev = index > 0 ? () => onMove(index - 1) : undefined;
  const onNext =
    index < entries.length - 1 ? () => onMove(index + 1) : undefined;
  useStepKeys(isSession, onPrev, onNext);
  const said = ({ annotate } = {}) =>
    label && (
      <Said
        // Another thing, another answer of mine.
        key={`${item.source_type}-${item.trace_id}-${item.span_id}-${item.session_id}`}
        label={label}
        scale={scale}
        entry={entry}
        place={
          entries.length > 1
            ? `${(index + 1).toLocaleString()} of ${entries.length.toLocaleString()}`
            : ""
        }
        isPlain={isSession}
        canAnswer={canEdit}
        onSaved={onSaved}
        annotate={annotate}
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
          steps={{ onPrev, onNext }}
          notice={said()}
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
          // Thumbs and stars are given above the trace: no form is needed.
          initialAnnotate={Boolean(opened.annotate) && !isOnePress(label)}
        />
      )}
    </Suspense>
  );
}
OpenedItem.propTypes = {
  projectId: PropTypes.string,
  label: PropTypes.object,
  scale: PropTypes.object,
  opened: PropTypes.shape({
    entries: PropTypes.array.isRequired,
    index: PropTypes.number.isRequired,
    annotate: PropTypes.bool,
  }).isRequired,
  onMove: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
  onSaved: PropTypes.func,
};
