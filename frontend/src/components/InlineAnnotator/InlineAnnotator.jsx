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
  useGetOrCreateDefaultQueue,
} from "src/api/annotation-queues/annotation-queues";
import ContentSkeleton from "src/components/content-skeleton";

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
  { sourceType, sourceId, projectId, onScoresChanged, editTrigger = 0 },
  ref,
) {
  const [editing, setEditing] = useState(false);
  const [values, setValues] = useState({});
  const [labelNotes, setLabelNotes] = useState({});
  const [addLabelDrawerOpen, setAddLabelDrawerOpen] = useState(false);
  const [queueLabels, setQueueLabels] = useState([]);
  const [queueError, setQueueError] = useState("");
  const [labelsFetchKey, setLabelsFetchKey] = useState(0);
  const getOrCreateDefault = useGetOrCreateDefaultQueue();

  useImperativeHandle(ref, () => ({
    startEditing: () => setEditing(true),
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
    if (editTrigger > 0) setEditing(true);
  }, [editTrigger]);

  // Fetch labels from the project's default annotation queue
  useEffect(() => {
    if (!projectId) return;
    getOrCreateDefault.mutate(
      { projectId },
      {
        onSuccess: (response) => {
          const result = response.data?.result || response.data;
          setQueueError("");
          setQueueLabels(result?.labels || []);
        },
        // Without the queue the labels are unknown, not absent.
        onError: (error) => {
          setQueueError(
            extractErrorMessage(error, "Couldn't load the annotation labels."),
          );
        },
      },
    );
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectId, labelsFetchKey]);

  const refetchQueueLabels = useCallback(() => {
    setLabelsFetchKey((k) => k + 1);
  }, []);

  const labels = queueLabels;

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

  // Loading state
  if (scoresLoading) {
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
          {queueError || "No annotation labels added to this project."}
        </Typography>
        {projectId && (
          <>
            <Button
              size="small"
              variant="outlined"
              startIcon={<Iconify icon="solar:add-linear" width={14} />}
              onClick={() => setAddLabelDrawerOpen(true)}
              sx={{ mt: 1 }}
            >
              Add Label
            </Button>
            <AddLabelDrawer
              open={addLabelDrawerOpen}
              onClose={() => setAddLabelDrawerOpen(false)}
              projectId={projectId}
              onLabelsChanged={() => {
                refetchQueueLabels();
                onScoresChanged?.();
              }}
            />
          </>
        )}
      </Box>
    );
  }

  // ── Read mode: show existing scores ──────────────────────────────────
  if (!editing || labels.length === 0) {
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
            {projectId && (
              <Button
                size="small"
                variant="outlined"
                startIcon={<Iconify icon="solar:add-linear" width={13} />}
                onClick={() => setAddLabelDrawerOpen(true)}
              >
                Add Label
              </Button>
            )}
            {labels.length > 0 && (
              <Button
                size="small"
                variant="outlined"
                data-inline-annotator-edit
                startIcon={<Iconify icon="solar:pen-linear" width={13} />}
                onClick={() => setEditing(true)}
              >
                {hasScores ? "Edit" : "Annotate"}
              </Button>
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
        {projectId && (
          <AddLabelDrawer
            open={addLabelDrawerOpen}
            onClose={() => setAddLabelDrawerOpen(false)}
            projectId={projectId}
            onLabelsChanged={() => {
              refetchQueueLabels();
              onScoresChanged?.();
            }}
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
          onLabelsChanged={() => {
            refetchQueueLabels();
            onScoresChanged?.();
          }}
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
};

export default InlineAnnotator;
