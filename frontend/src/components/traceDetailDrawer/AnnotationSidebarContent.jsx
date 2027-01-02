import EmptyState from "src/components/empty-state";
import { useState, useCallback, useMemo, useEffect, useRef } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Chip,
  CircularProgress,
  Divider,
  IconButton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { alpha } from "@mui/material/styles";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import { useQueueItemsForSource } from "src/api/annotation-queues/annotation-queues";
import { useBulkCreateScores } from "src/api/scores/scores";
import LabelInput from "src/sections/annotations/queues/annotate/label-input";
import {
  labelProblems,
  problemsText,
} from "src/sections/annotations/queues/utils/label-rules";
import ContentSkeleton from "src/components/content-skeleton";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { viewerCant } from "src/utils/rolePermissionMapping";

const SOURCE_TYPE_LABELS = {
  trace: "Trace",
  observation_span: "Span",
  dataset_row: "Dataset Row",
  call_execution: "Execution",
  prototype_run: "Run",
  trace_session: "Session",
};

const SHORTCUT_ROWS = [
  { keys: ["Tab"], desc: "Next label" },
  { keys: ["Shift", "Tab"], desc: "Previous label" },
  { keys: ["1-9"], desc: "Select option / set rating" },
  { keys: ["\u2318", "Enter"], desc: "Save annotation" },
  { keys: ["N"], desc: "Toggle notes" },
  { keys: ["?"], desc: "Toggle this help" },
];

// The app's axios rejects with { ...body, statusCode, transportCode }.
const TIMEOUT_CODES = new Set(["ECONNABORTED", "ETIMEDOUT"]);
const queueLoadErrorDetail = (error) => {
  const code = error?.transportCode || error?.code;
  if (TIMEOUT_CODES.has(code) || /timeout/i.test(error?.message || "")) {
    return "The server took too long to answer. Try again in a moment.";
  }
  if (error?.statusCode >= 500) {
    return "The server ran into a problem. Try again in a moment.";
  }
  return "Something went wrong. Try again.";
};

const Kbd = ({ children }) => (
  <Box
    component="kbd"
    sx={{
      display: "inline-flex",
      alignItems: "center",
      justifyContent: "center",
      minWidth: 20,
      height: 20,
      px: 0.5,
      borderRadius: "4px",
      bgcolor: "action.hover",
      border: "1px solid",
      borderColor: "divider",
      fontSize: 11,
      fontWeight: 600,
      fontFamily: "inherit",
      color: "text.primary",
      lineHeight: 1,
    }}
  >
    {children}
  </Box>
);

Kbd.propTypes = {
  children: PropTypes.node.isRequired,
};

function ShortcutsHelp({ onClose }) {
  return (
    <Box
      onClick={onClose}
      sx={{
        position: "absolute",
        inset: 0,
        zIndex: 10,
        bgcolor: "rgba(0,0,0,0.3)",
        display: "flex",
        alignItems: "flex-start",
        justifyContent: "center",
        pt: 8,
      }}
    >
      <Box
        onClick={(e) => e.stopPropagation()}
        sx={{
          bgcolor: "background.paper",
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 2,
          p: 2.5,
          width: 280,
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            mb: 2,
          }}
        >
          <Stack direction="row" spacing={0.75} alignItems="center">
            <Iconify
              icon="solar:keyboard-bold-duotone"
              width={18}
              color="primary.main"
            />
            <Typography variant="subtitle2" fontWeight={600}>
              Keyboard Shortcuts
            </Typography>
          </Stack>
          <IconButton size="small" onClick={onClose}>
            <Iconify icon="solar:close-linear" width={14} />
          </IconButton>
        </Box>
        <Stack spacing={1}>
          {SHORTCUT_ROWS.map(({ keys, desc }) => (
            <Box
              key={desc}
              sx={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
              }}
            >
              <Typography variant="caption" color="text.secondary">
                {desc}
              </Typography>
              <Stack direction="row" spacing={0.5}>
                {keys.map((k) => (
                  <Kbd key={k}>{k}</Kbd>
                ))}
              </Stack>
            </Box>
          ))}
        </Stack>
      </Box>
    </Box>
  );
}

ShortcutsHelp.propTypes = {
  onClose: PropTypes.func.isRequired,
};

/**
 * @param {Object} props
 * @param {Array<{sourceType: string, sourceId: string, spanNotesSourceId?: string, projectId?: string}>} props.sources
 * @param {Function} props.onClose
 * @param {Function} props.onScoresChanged
 */
export default function AnnotationSidebarContent({
  sources = [],
  onClose,
  onScoresChanged,
  onAddLabel,
  showHeader = true,
  hideEmpty = false,
}) {
  const validSources = sources.filter((s) => s.sourceId);
  // The drawer's sources all carry the project it shows; list only that copy's
  // queue items, never another project's copy of the same trace / span.
  const projectId = validSources.find((s) => s.projectId)?.projectId;
  const {
    data: queueItems,
    isLoading,
    isError,
    error,
    isFetching,
    refetch,
  } = useQueueItemsForSource(validSources, { projectId });
  const [showShortcuts, setShowShortcuts] = useState(false);
  // A Viewer reads the labels and notes; the server refuses them every score
  // and label.
  const isViewer = !useCanStartRuns();

  if (validSources.length === 0) {
    if (hideEmpty) return null;
    return (
      <Box sx={{ p: 3 }}>
        <Typography color="text.secondary">No item selected.</Typography>
      </Box>
    );
  }

  if (isLoading) {
    if (hideEmpty) return null;
    return (
      <Box sx={{ display: "flex", justifyContent: "center", py: 6 }}>
        <ContentSkeleton variant="panel" />
      </Box>
    );
  }

  if (isError && !queueItems) {
    if (hideEmpty) return null;
    return (
      <Box sx={{ p: 3, textAlign: "center" }}>
        <Typography sx={{ typography: "m3", fontWeight: 600, mb: 0.5 }}>
          Couldn&apos;t load annotation queues
        </Typography>
        <Typography sx={{ typography: "s1", color: "text.secondary", mb: 2 }}>
          {queueLoadErrorDetail(error)}
        </Typography>
        <Button size="small" variant="outlined" onClick={() => refetch()}>
          Retry
        </Button>
      </Box>
    );
  }

  const hasQueues = queueItems && queueItems.length > 0;

  if (hideEmpty && !hasQueues) {
    return null;
  }

  // Build a lookup from source_type → sourceId for saving scores
  const sourceMap = {};
  const spanNotesSourceMap = {};
  const projectMap = {};
  for (const s of validSources) {
    sourceMap[s.sourceType] = s.sourceId;
    if (s.spanNotesSourceId) {
      spanNotesSourceMap[s.sourceType] = s.spanNotesSourceId;
    }
    if (s.projectId) {
      projectMap[s.sourceType] = s.projectId;
    }
  }

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        position: "relative",
      }}
    >
      {showShortcuts && (
        <ShortcutsHelp onClose={() => setShowShortcuts(false)} />
      )}

      {showHeader && (
        <>
          {/* Header */}
          <Box
            sx={{
              display: "flex",
              justifyContent: "space-between",
              alignItems: "center",
              // Even 6px top/bottom (was 16/10); sides stay 16px to line
              // up with the content below.
              px: 2.5,
              py: 1,
            }}
          >
            <Typography variant="subtitle1" fontWeight={600}>
              Annotate
            </Typography>
            <Stack direction="row" spacing={0.5} alignItems="center">
              <Button
                size="small"
                variant="outlined"
                onClick={() => refetch()}
                disabled={isFetching}
                startIcon={
                  <Iconify
                    icon="solar:refresh-linear"
                    width={14}
                    sx={{
                      animation: isFetching
                        ? "spin 1s linear infinite"
                        : "none",
                      "@keyframes spin": {
                        from: { transform: "rotate(0deg)" },
                        to: { transform: "rotate(360deg)" },
                      },
                    }}
                  />
                }
                sx={{ minWidth: 0 }}
              >
                Refresh
              </Button>
              <IconButton
                size="small"
                onClick={() => setShowShortcuts((p) => !p)}
                sx={{
                  color: showShortcuts ? "primary.main" : "text.secondary",
                  bgcolor: (theme) =>
                    showShortcuts
                      ? alpha(theme.palette.primary.main, 0.12)
                      : "transparent",
                  "&:hover": {
                    bgcolor: (theme) =>
                      showShortcuts
                        ? alpha(theme.palette.primary.main, 0.18)
                        : theme.palette.action.hover,
                  },
                }}
              >
                <Iconify icon="solar:keyboard-bold-duotone" width={18} />
              </IconButton>
              <IconButton size="small" onClick={onClose}>
                <Iconify icon="solar:close-linear" />
              </IconButton>
            </Stack>
          </Box>

          <Divider />
        </>
      )}

      {/* Content */}
      <Box sx={{ flex: 1, overflowY: "auto", p: showHeader ? 2.5 : 0 }}>
        {!hasQueues ? (
          <EmptyState
            icon="solar:document-text-linear"
            title="No labels assigned yet"
            description="This item is not part of any annotation queue assigned to you."
            action={
              onAddLabel ? (
                <ViewerLock locked={isViewer} title={viewerCant("add labels")}>
                  <Button
                    variant="contained"
                    color="primary"
                    size="small"
                    disabled={isViewer}
                    onClick={onAddLabel}
                  >
                    Add label
                  </Button>
                </ViewerLock>
              ) : undefined
            }
            sx={{ pt: 4, pb: 4 }}
          />
        ) : (
          <Stack spacing={3}>
            {queueItems.map((queueEntry) => (
              <QueueAnnotationSection
                key={queueEntry.queue.id}
                queueEntry={queueEntry}
                sourceMap={sourceMap}
                spanNotesSourceMap={spanNotesSourceMap}
                projectMap={projectMap}
                onScoresChanged={onScoresChanged}
                showShortcuts={showShortcuts}
                setShowShortcuts={setShowShortcuts}
                isViewer={isViewer}
              />
            ))}
            {onAddLabel && (
              <Box sx={{ alignSelf: "flex-start" }}>
                <ViewerLock locked={isViewer} title={viewerCant("add labels")}>
                  <Button
                    size="small"
                    startIcon={<Iconify icon="solar:add-linear" width={14} />}
                    disabled={isViewer}
                    onClick={onAddLabel}
                  >
                    Add Label
                  </Button>
                </ViewerLock>
              </Box>
            )}
          </Stack>
        )}
      </Box>
    </Box>
  );
}

AnnotationSidebarContent.propTypes = {
  sources: PropTypes.arrayOf(
    PropTypes.shape({
      sourceType: PropTypes.string,
      sourceId: PropTypes.string,
      spanNotesSourceId: PropTypes.string,
      projectId: PropTypes.string,
    }),
  ),
  onClose: PropTypes.func,
  onScoresChanged: PropTypes.func,
  onAddLabel: PropTypes.func,
  showHeader: PropTypes.bool,
  hideEmpty: PropTypes.bool,
};

// ---------------------------------------------------------------------------
// Per-queue annotation section with keyboard navigation
// ---------------------------------------------------------------------------
function QueueAnnotationSection({
  queueEntry,
  sourceMap,
  spanNotesSourceMap,
  projectMap = {},
  onScoresChanged,
  _showShortcuts,
  setShowShortcuts,
  isViewer = false,
}) {
  const {
    queue,
    item,
    labels,
    existing_scores: existingScores,
    existing_notes: existingNotes,
    existing_label_notes: existingLabelNotes,
  } = queueEntry;

  const [values, setValues] = useState({});
  const valuesRef = useRef({});
  // The answers the item was opened with. An answer still equal to its loaded
  // one is not checked against limits its label gained since it was saved.
  const loadedRef = useRef({});
  // Labels whose answer was refused, shown as errors until changed.
  const [errorLabels, setErrorLabels] = useState(() => new Set());
  // The server's reason for each label it did not save, by label id; shown
  // under that label until it is changed or the labels are sent again.
  const [failedReasons, setFailedReasons] = useState({});
  const textFlushRefs = useRef({});
  const [notes, setNotes] = useState("");
  const [notesTouched, setNotesTouched] = useState(false);
  const [labelNotes, setLabelNotes] = useState({});
  const [showNotes, setShowNotes] = useState(false);
  const [focusedIndex, setFocusedIndex] = useState(0);
  // The labels name the ones the server did not save in the save message.
  const { mutate: bulkCreate, isPending: isSaving } = useBulkCreateScores({
    labels,
  });
  const isCompleted = item?.status === "completed";
  const containerRef = useRef(null);
  const hasInitializedScoresRef = useRef(false);
  const hasInitializedNotesRef = useRef(false);
  const itemSourceType =
    item?.sourceType || item?.source_type || Object.keys(sourceMap)[0];
  const sourceId = sourceMap[itemSourceType];
  const spanNotesSourceId =
    spanNotesSourceMap[itemSourceType] ||
    queueEntry.spanNotesSourceId ||
    queueEntry.span_notes_source_id ||
    (itemSourceType === "observation_span" ? sourceId : undefined);
  const sourceLabel = SOURCE_TYPE_LABELS[itemSourceType] || itemSourceType;
  const sourceKey = `${queue.id}:${item?.id || "default"}:${itemSourceType || ""}:${sourceId || ""}`;

  const handleLabelNotesChange = useCallback((labelId, val) => {
    setLabelNotes((prev) => ({ ...prev, [labelId]: val }));
  }, []);

  useEffect(() => {
    hasInitializedScoresRef.current = false;
    hasInitializedNotesRef.current = false;
    valuesRef.current = {};
    loadedRef.current = {};
    setValues(valuesRef.current);
    setErrorLabels(new Set());
    setFailedReasons({});
    setLabelNotes({});
    setNotes("");
    setNotesTouched(false);
    setShowNotes(false);
  }, [sourceKey]);

  // Pre-populate form with existing scores and notes when editing — only once
  useEffect(() => {
    if (
      !hasInitializedScoresRef.current &&
      existingScores &&
      Object.keys(existingScores).length > 0
    ) {
      hasInitializedScoresRef.current = true;
      valuesRef.current = existingScores;
      loadedRef.current = { ...existingScores };
      setValues(existingScores);
      if (existingLabelNotes && Object.keys(existingLabelNotes).length > 0) {
        setLabelNotes(existingLabelNotes);
      }
    }
    if (existingNotes && !hasInitializedNotesRef.current) {
      hasInitializedNotesRef.current = true;
      setNotes(existingNotes);
      setNotesTouched(false);
      setShowNotes(true);
    }
  }, [existingScores, existingNotes, existingLabelNotes]);

  const handleChange = useCallback((labelId, value) => {
    // Flush can publish several labels before React processes state updates.
    valuesRef.current = { ...valuesRef.current, [labelId]: value };
    setValues(valuesRef.current);
    setErrorLabels((prev) => {
      if (!prev.has(labelId)) return prev;
      const next = new Set(prev);
      next.delete(labelId);
      return next;
    });
    setFailedReasons((prev) => {
      if (!(labelId in prev)) return prev;
      const next = { ...prev };
      delete next[labelId];
      return next;
    });
  }, []);

  const hasValues = useMemo(
    () =>
      Object.values(values).some(
        (v) => v !== null && v !== undefined && v !== "",
      ),
    [values],
  );

  const handleSubmit = useCallback(() => {
    // Cmd/Ctrl+Enter saves too, without the button.
    if (isViewer) return;
    Object.values(textFlushRefs.current).forEach((input) => input?.flush?.());

    // The queue's rule: an answer that breaks its label's limits is refused,
    // unless it is the answer the item was opened with. A label left empty is
    // not refused here; the sidebar saves the labels that have answers.
    const problems = labelProblems(
      labels,
      valuesRef.current,
      {},
      loadedRef.current,
    ).filter((problem) => problem.kind !== "empty");
    if (problems.length > 0) {
      enqueueSnackbar(problemsText(problems), { variant: "warning" });
      setErrorLabels(new Set(problems.map((problem) => problem.label_id)));
      return;
    }

    const scores = Object.entries(valuesRef.current)
      .filter(([_, v]) => v !== null && v !== undefined)
      .map(([labelId, value]) => ({
        label_id: labelId,
        value,
        notes: labelNotes[labelId] || "",
      }));

    if (scores.length === 0) return;

    setErrorLabels(new Set());
    setFailedReasons({});
    // Send queue_item_id so the bulk score write lands in *this* queue's
    // review context. Without it the backend falls back to the source's
    // default queue, and every section in this drawer would write to the
    // same row — making cross-queue values collapse into the last one
    // saved.
    bulkCreate(
      {
        sourceType: itemSourceType,
        sourceId,
        queueItemId: item?.id,
        scores,
        notes: "",
        spanNotes: notes,
        spanNotesSourceId,
        includeSpanNotes: Boolean(
          spanNotesSourceId && (notesTouched || notes || existingNotes),
        ),
        projectId: projectMap[itemSourceType],
      },
      {
        onSuccess: (response) => {
          // A refused label keeps what was entered, with the server's reason
          // under it, so it can be fixed and sent again.
          const result = response?.data?.result || {};
          const failedLabels = (result.failed_labels || []).map(String);
          if (failedLabels.length > 0) {
            setErrorLabels(new Set(failedLabels));
            setFailedReasons({ ...(result.failed_reasons ?? {}) });
          }
          onScoresChanged?.();
        },
      },
    );
  }, [
    isViewer,
    labels,
    notes,
    notesTouched,
    existingNotes,
    labelNotes,
    item?.id,
    itemSourceType,
    sourceId,
    spanNotesSourceId,
    projectMap,
    bulkCreate,
    onScoresChanged,
  ]);

  // Keyboard shortcut handler — scoped to this section's container
  useEffect(() => {
    const handleKeyDown = (e) => {
      // Only handle events when focus is within this section
      if (!containerRef.current?.contains(e.target)) return;

      // Skip when typing in a text input
      const tag = e.target.tagName;
      const isInput = tag === "INPUT" || tag === "TEXTAREA";
      const isTextInput = isInput && e.target.type !== "range";

      // Cmd/Ctrl+Enter → submit from anywhere
      if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
        e.preventDefault();
        handleSubmit();
        return;
      }

      // Don't intercept other keys when in a text field
      if (isTextInput) return;

      // ? → toggle shortcuts help
      if (e.key === "?") {
        e.preventDefault();
        setShowShortcuts?.((p) => !p);
        return;
      }

      // N → toggle notes
      if (e.key === "n" || e.key === "N") {
        e.preventDefault();
        setShowNotes((p) => !p);
        return;
      }

      // Tab / Shift+Tab → navigate labels
      if (e.key === "Tab") {
        e.preventDefault();
        setFocusedIndex((prev) => {
          const total = labels.length;
          if (total === 0) return 0;
          if (e.shiftKey) return (prev - 1 + total) % total;
          return (prev + 1) % total;
        });
        return;
      }

      // Number keys → dispatch to focused label
      const num = parseInt(e.key, 10);
      if (num >= 1 && num <= 9 && labels.length > 0) {
        const label = labels[focusedIndex];
        if (!label) return;

        e.preventDefault();
        const currentVal = values[label.id] || null;

        if (label.type === "star") {
          const max = label.settings?.no_of_stars || 5;
          if (num <= max) {
            const current = currentVal?.rating || 0;
            handleChange(label.id, { rating: num === current ? 0 : num });
          }
        } else if (label.type === "thumbs_up_down") {
          if (num === 1) {
            const isUp = currentVal?.value === "up";
            handleChange(label.id, { value: isUp ? null : "up" });
          } else if (num === 2) {
            const isDown = currentVal?.value === "down";
            handleChange(label.id, { value: isDown ? null : "down" });
          }
        } else if (label.type === "categorical") {
          const rawOptions = label.settings?.options || [];
          const options = rawOptions
            .map((opt) =>
              typeof opt === "string" ? opt : opt?.label || opt?.value || "",
            )
            .filter(Boolean);
          const optIndex = num - 1;
          if (optIndex < options.length) {
            const opt = options[optIndex];
            const selected = currentVal?.selected || [];
            const isMulti = label.settings?.multi_choice || false;
            if (isMulti) {
              const next = selected.includes(opt)
                ? selected.filter((v) => v !== opt)
                : [...selected, opt];
              handleChange(label.id, { selected: next });
            } else {
              handleChange(label.id, {
                selected: selected[0] === opt ? [] : [opt],
              });
            }
          }
        }
      }
    };

    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [
    labels,
    focusedIndex,
    values,
    handleChange,
    handleSubmit,
    setShowShortcuts,
  ]);

  return (
    <Box ref={containerRef}>
      {/* Queue header */}
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 1,
          mb: 2,
          px: 1,
          py: 0.75,
          borderRadius: "4px",
          bgcolor: "background.neutral",
        }}
      >
        <Iconify
          icon="solar:clipboard-list-linear"
          width={18}
          color="primary.main"
        />
        <Typography variant="subtitle2" color="text.primary" sx={{ flex: 1 }}>
          {queue.name}
        </Typography>
        {isCompleted && (
          <Chip label="Submitted" size="small" color="success" variant="soft" />
        )}
        <Chip label={sourceLabel} size="small" variant="outlined" />
      </Box>

      {queue.instructions && (
        <Typography
          variant="caption"
          color="text.secondary"
          sx={{ mb: 1.5, display: "block" }}
        >
          {queue.instructions}
        </Typography>
      )}

      {/* Labels */}
      <Stack spacing={1.5}>
        {labels.map((label, i) => (
          <Box
            key={label.id}
            onClick={() => setFocusedIndex(i)}
            sx={{ cursor: "default" }}
          >
            <LabelInput
              label={{
                name: label.name,
                type: label.type,
                settings: label.settings || {},
                description: label.description,
                allow_notes: label.allow_notes ?? false,
              }}
              value={values[label.id] || null}
              loadedValue={loadedRef.current[label.id]}
              hasError={errorLabels.has(label.id)}
              onChange={(val) => handleChange(label.id, val)}
              textFlushRef={
                label.type === "text"
                  ? (input) => {
                      if (input) textFlushRefs.current[label.id] = input;
                      else delete textFlushRefs.current[label.id];
                    }
                  : undefined
              }
              index={i}
              focused={focusedIndex === i}
              labelNotes={labelNotes[label.id] || ""}
              onLabelNotesChange={(val) =>
                handleLabelNotesChange(label.id, val)
              }
            />
            {failedReasons[label.id] && (
              <Typography
                component="p"
                variant="caption"
                color="error.main"
                sx={{ mt: 0.5 }}
              >
                {failedReasons[label.id]}
              </Typography>
            )}
          </Box>
        ))}

        {showNotes ? (
          <Box sx={{ position: "relative" }}>
            <TextField
              fullWidth
              size="small"
              multiline
              minRows={2}
              maxRows={4}
              placeholder="Add your notes here..."
              value={notes}
              onChange={(e) => {
                setNotesTouched(true);
                setNotes(e.target.value);
              }}
              autoFocus
            />
            <IconButton
              size="small"
              onClick={() => {
                setNotesTouched(true);
                setShowNotes(false);
                setNotes("");
              }}
              sx={{
                position: "absolute",
                top: 4,
                right: 4,
                color: "text.disabled",
                "&:hover": { color: "text.secondary" },
              }}
            >
              <Iconify icon="solar:close-linear" width={13} />
            </IconButton>
          </Box>
        ) : (
          <Button
            size="small"
            startIcon={<Iconify icon="solar:add-linear" width={13} />}
            onClick={() => setShowNotes(true)}
            sx={{
              alignSelf: "flex-start",
              color: "text.secondary",
              "&:hover": { color: "text.primary", bgcolor: "transparent" },
            }}
          >
            Notes
          </Button>
        )}

        {/* A Viewer who annotates a queue saves on the queue's own page. */}
        <ViewerLock
          locked={isViewer}
          title={viewerCant("save annotations here")}
        >
          <Button
            variant="contained"
            size="small"
            fullWidth
            onClick={handleSubmit}
            disabled={isViewer || isSaving || !hasValues}
            startIcon={
              isSaving ? <CircularProgress size={14} color="inherit" /> : null
            }
            sx={{ position: "relative" }}
          >
            {isCompleted ? "Update" : "Save"}
            <Box
              component="span"
              sx={{
                ml: 1,
                display: "inline-flex",
                alignItems: "center",
                gap: 0.25,
                opacity: 0.7,
                fontSize: 11,
              }}
            >
              <Kbd>{"\u2318"}</Kbd>
              <Kbd>{"\u23CE"}</Kbd>
            </Box>
          </Button>
        </ViewerLock>
      </Stack>
    </Box>
  );
}

QueueAnnotationSection.propTypes = {
  queueEntry: PropTypes.shape({
    queue: PropTypes.object,
    item: PropTypes.object,
    labels: PropTypes.array,
    existing_scores: PropTypes.object,
    existing_notes: PropTypes.string,
    existing_label_notes: PropTypes.object,
    spanNotesSourceId: PropTypes.string,
    span_notes_source_id: PropTypes.string,
  }).isRequired,
  sourceMap: PropTypes.object.isRequired,
  spanNotesSourceMap: PropTypes.object.isRequired,
  projectMap: PropTypes.object,
  onScoresChanged: PropTypes.func,
  _showShortcuts: PropTypes.bool,
  setShowShortcuts: PropTypes.func,
  isViewer: PropTypes.bool,
};
