import PropTypes from "prop-types";
import {
  useState,
  useEffect,
  useCallback,
  useMemo,
  useRef,
  forwardRef,
  useImperativeHandle,
} from "react";
import {
  Box,
  Button,
  Chip,
  CircularProgress,
  IconButton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { useScoresForSource, useBulkCreateScores } from "src/api/scores/scores";
import LabelInput from "src/sections/annotations/queues/annotate/label-input";
import AddLabelDrawer from "src/components/traceDetailDrawer/AddLabelDrawer";
import {
  extractErrorMessage,
  useQueueItemsForSource,
} from "src/api/annotation-queues/annotation-queues";
import ContentSkeleton from "src/components/content-skeleton";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { viewerCant } from "src/utils/rolePermissionMapping";

// ---------------------------------------------------------------------------
// Score value display (read-only chip for existing scores)
// ---------------------------------------------------------------------------
ScoreValueChip.propTypes = {
  score: PropTypes.object.isRequired,
};

function ScoreValueChip({ score }) {
  const { label_type: type, label_settings: settings } = score;
  const val = score.value;

  let display = "—";
  if (type === "star" && val?.rating != null) {
    display = `${"★".repeat(val.rating)}${"☆".repeat(Math.max(0, (settings?.no_of_stars || 5) - val.rating))}`;
  } else if (type === "categorical" && val?.selected) {
    display = Array.isArray(val.selected)
      ? val.selected.join(", ")
      : val.selected;
  } else if (type === "numeric" && val?.value != null) {
    display = String(val.value);
  } else if (type === "text" && val?.text) {
    display = val.text.length > 40 ? `${val.text.slice(0, 40)}…` : val.text;
  } else if (type === "thumbs_up_down" && val?.value) {
    display = val.value === "up" ? "👍" : "👎";
  }

  return (
    <Tooltip title={score.annotator_name || "Unknown"} placement="top">
      <Chip label={display} size="small" variant="soft" />
    </Tooltip>
  );
}

// ---------------------------------------------------------------------------
// Main InlineAnnotator component
// ---------------------------------------------------------------------------
const InlineAnnotator = forwardRef(function InlineAnnotator(
  {
    sourceType,
    sourceId,
    projectId,
    onScoresChanged,
    editTrigger = 0,
    canEdit = true,
  },
  ref,
) {
  const [editing, setEditing] = useState(false);
  const [values, setValues] = useState({});
  const [labelNotes, setLabelNotes] = useState({});
  const [addLabelDrawerOpen, setAddLabelDrawerOpen] = useState(false);
  const readOnly = !useCanStartRuns();

  useImperativeHandle(ref, () => ({
    startEditing: () => {
      if (canEdit) setEditing(true);
    },
    stopEditing: () => {
      setEditing(false);
      setValues({});
      setLabelNotes({});
    },
  }));

  // Reset when source changes
  useEffect(() => {
    setEditing(false);
    setValues({});
    setLabelNotes({});
  }, [sourceId]);

  // Allow parent to trigger edit mode via incrementing editTrigger
  useEffect(() => {
    if (editTrigger > 0 && canEdit) setEditing(true);
  }, [editTrigger, canEdit]);

  // The labels of the default queues that cover this source: the ones a saved
  // score belongs to. This only reads, so opening a session creates nothing;
  // AddLabelDrawer makes the default queue when somebody opens it to add a
  // label, and a label added or removed there refreshes this list. Somebody who
  // may not annotate here needs the saved scores only.
  const {
    data: queueEntries,
    error: queueReadError,
    isLoading: labelsLoading,
  } = useQueueItemsForSource([{ sourceType, sourceId }], {
    projectId,
    enabled: Boolean(canEdit && projectId && sourceType && sourceId),
  });
  const labels = useMemo(() => {
    const byId = new Map();
    for (const entry of queueEntries || []) {
      if (!entry.queue?.is_default) continue;
      for (const label of entry.labels || [])
        if (!byId.has(label.id)) byId.set(label.id, label);
    }
    return [...byId.values()];
  }, [queueEntries]);
  // Without that answer the labels are unknown, not absent.
  const queueError = queueReadError
    ? extractErrorMessage(
        queueReadError,
        "Couldn't load the annotation labels.",
      )
    : "";

  // Fetch existing scores for this source
  const { data: existingScores, isLoading: scoresLoading } = useScoresForSource(
    sourceType,
    sourceId,
  );

  const { mutate: bulkCreate, isPending: isSaving } = useBulkCreateScores();

  // Build lookup: label_id → score
  const scoresByLabel = useMemo(() => {
    const map = {};
    if (existingScores) {
      for (const s of existingScores) {
        const lid = s.label_id || s.labelId;
        if (lid) map[lid] = s;
      }
    }
    return map;
  }, [existingScores]);

  // Pre-fill form from existing scores when entering edit mode — only once per edit session
  const editInitializedRef = useRef(false);
  useEffect(() => {
    if (editing && !editInitializedRef.current) {
      editInitializedRef.current = true;
      const initial = {};
      const initialNotes = {};
      for (const [labelId, score] of Object.entries(scoresByLabel)) {
        initial[labelId] = score.value;
        if (score.notes) initialNotes[labelId] = score.notes;
      }
      setValues(initial);
      setLabelNotes(initialNotes);
    }
    if (!editing) {
      editInitializedRef.current = false;
    }
  }, [editing, scoresByLabel]);

  const handleChange = useCallback((labelId, value) => {
    setValues((prev) => ({ ...prev, [labelId]: value }));
  }, []);

  const handleNotesChange = useCallback((labelId, note) => {
    setLabelNotes((prev) => ({ ...prev, [labelId]: note }));
  }, []);

  const handleSubmit = useCallback(() => {
    const scores = labels
      .filter(({ id }) => values[id] != null)
      .map(({ id }) => ({
        label_id: id,
        value: values[id],
        notes: labelNotes[id] || "",
      }));

    if (scores.length === 0) return;

    bulkCreate(
      { sourceType, sourceId, scores },
      {
        onSuccess: (response) => {
          // Inspect errors[] before exiting edit mode. The mutation hook
          // already shows a partial-failure snackbar; here we just keep the
          // user in edit mode so they can retry the failed labels without
          // having to re-open the annotator.
          const result = response?.data?.result || {};
          const errors = result.errors || [];
          if (errors.length > 0) {
            // Keep editing open; values stay populated for retry.
            onScoresChanged?.();
            return;
          }
          setEditing(false);
          setLabelNotes({});
          onScoresChanged?.();
        },
      },
    );
  }, [
    labels,
    values,
    labelNotes,
    sourceType,
    sourceId,
    bulkCreate,
    onScoresChanged,
  ]);

  const handleCancel = () => {
    setEditing(false);
    setValues({});
    setLabelNotes({});
  };

  const hasValues = labels.some(
    ({ id }) => values[id] != null && values[id] !== "",
  );
  const hasScores = Boolean(existingScores?.length);
  // A disabled button fires no pointer events, so the reason a Viewer can't
  // use it sits on a wrapper.
  const addLabelButton = (sx) => (
    <Tooltip title={readOnly ? viewerCant("add labels") : ""} arrow>
      <span>
        <Button
          size="small"
          variant="outlined"
          startIcon={<Iconify icon="solar:add-linear" width={13} />}
          onClick={() => setAddLabelDrawerOpen(true)}
          disabled={readOnly}
          sx={sx}
        >
          Add Label
        </Button>
      </span>
    </Tooltip>
  );

  // Loading state
  if (scoresLoading || (labelsLoading && !hasScores)) {
    return (
      <Box sx={{ display: "flex", justifyContent: "center", py: 3 }}>
        <ContentSkeleton variant="panel" />
      </Box>
    );
  }

  // No labels configured
  if (labels.length === 0 && !hasScores) {
    return (
      <Box sx={{ textAlign: "center", py: 3 }}>
        <Typography variant="body2" color="text.secondary">
          {canEdit
            ? queueError || "No annotation labels added to this project."
            : "No annotations on this session yet."}
        </Typography>
        {projectId && canEdit && (
          <>
            {addLabelButton({ mt: 1 })}
            <AddLabelDrawer
              open={addLabelDrawerOpen}
              onClose={() => setAddLabelDrawerOpen(false)}
              projectId={projectId}
              onLabelsChanged={() => onScoresChanged?.()}
            />
          </>
        )}
      </Box>
    );
  }

  // ── Read mode: show existing scores ──────────────────────────────────
  if (!editing || !canEdit || readOnly || labels.length === 0) {
    return (
      <Box>
        {/* Header */}
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          sx={{ mb: 1.5 }}
        >
          <Typography variant="subtitle2" color="text.secondary">
            Annotations
          </Typography>
          <Stack direction="row" spacing={0.5}>
            {projectId && canEdit && addLabelButton()}
            {canEdit && labels.length > 0 && (
              <Tooltip
                title={readOnly ? viewerCant("save annotations here") : ""}
                arrow
              >
                <span>
                  <Button
                    size="small"
                    variant="outlined"
                    data-inline-annotator-edit
                    startIcon={<Iconify icon="solar:pen-linear" width={13} />}
                    onClick={() => setEditing(true)}
                    disabled={readOnly}
                  >
                    {hasScores ? "Edit" : "Annotate"}
                  </Button>
                </span>
              </Tooltip>
            )}
          </Stack>
        </Stack>

        {hasScores ? (
          <Stack spacing={1}>
            {existingScores.map((score) => (
              <Stack
                key={score.id}
                spacing={0.5}
                sx={{
                  px: 1.5,
                  py: 0.75,
                  borderRadius: "4px",
                  bgcolor: "background.neutral",
                }}
              >
                <Stack
                  direction="row"
                  alignItems="center"
                  justifyContent="space-between"
                >
                  <Typography variant="caption" fontWeight={600}>
                    {score.label_name}
                  </Typography>
                  <ScoreValueChip score={score} />
                </Stack>
                {score.notes && (
                  <Typography
                    variant="caption"
                    color="text.secondary"
                    sx={{ whiteSpace: "pre-wrap", wordBreak: "break-word" }}
                  >
                    {score.notes}
                  </Typography>
                )}
              </Stack>
            ))}
          </Stack>
        ) : (
          <Box
            sx={{
              textAlign: "center",
              py: 2,
              bgcolor: "background.neutral",
              borderRadius: 1,
            }}
          >
            <Typography variant="body2" color="text.disabled">
              No annotations yet
            </Typography>
          </Box>
        )}
        {projectId && canEdit && (
          <AddLabelDrawer
            open={addLabelDrawerOpen}
            onClose={() => setAddLabelDrawerOpen(false)}
            projectId={projectId}
            onLabelsChanged={() => onScoresChanged?.()}
          />
        )}
      </Box>
    );
  }

  // ── Edit mode: annotation form ───────────────────────────────────────
  return (
    <Box>
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        sx={{ mb: 1.5 }}
      >
        <Typography variant="subtitle2" color="text.secondary">
          Annotate
        </Typography>
        <IconButton size="small" onClick={handleCancel}>
          <Iconify icon="solar:close-linear" width={18} />
        </IconButton>
      </Stack>

      <Stack spacing={1.5}>
        {labels.map((label) => (
          <LabelInput
            key={label.id}
            label={{
              name: label.name,
              type: label.type,
              settings: label.settings || {},
              description: label.description,
              required: label.required,
              allow_notes: label.allow_notes,
            }}
            value={values[label.id] ?? null}
            onChange={(val) => handleChange(label.id, val)}
            labelNotes={labelNotes[label.id] || ""}
            onLabelNotesChange={(note) => handleNotesChange(label.id, note)}
          />
        ))}

        <Stack direction="row" justifyContent={"flex-end"} spacing={1}>
          <Button
            variant="contained"
            size="small"
            onClick={handleSubmit}
            disabled={isSaving || !hasValues}
            startIcon={
              isSaving ? <CircularProgress size={14} color="inherit" /> : null
            }
          >
            Save
          </Button>
          <Button
            variant="outlined"
            size="small"
            onClick={handleCancel}
            disabled={isSaving}
          >
            Cancel
          </Button>
        </Stack>
      </Stack>
      {projectId && (
        <AddLabelDrawer
          open={addLabelDrawerOpen}
          onClose={() => setAddLabelDrawerOpen(false)}
          projectId={projectId}
          onLabelsChanged={() => onScoresChanged?.()}
        />
      )}
    </Box>
  );
});

InlineAnnotator.propTypes = {
  sourceType: PropTypes.string.isRequired,
  sourceId: PropTypes.string.isRequired,
  projectId: PropTypes.string,
  onScoresChanged: PropTypes.func,
  editTrigger: PropTypes.number,
  canEdit: PropTypes.bool,
};

export default InlineAnnotator;
