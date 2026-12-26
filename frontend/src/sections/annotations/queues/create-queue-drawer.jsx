import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import {
  Box,
  Button,
  Checkbox,
  Collapse,
  Drawer,
  FormControl,
  FormControlLabel,
  FormLabel,
  IconButton,
  MenuItem,
  Radio,
  RadioGroup,
  Stack,
  TextField,
  Typography,
  ButtonBase,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { Controller, useForm } from "react-hook-form";
import { useAuthContext } from "src/auth/hooks";
import {
  useCreateAnnotationQueue,
  useUpdateAnnotationQueue,
  useUpdateAnnotationQueueStatus,
} from "src/api/annotation-queues/annotation-queues";
import { useCopyAnnotationQueueItems } from "src/api/annotation-queues/duplicate-queue-items";
import LabelPicker from "./components/label-picker";
import AnnotatorPicker from "./components/annotator-picker";
import {
  AUTOMATIC_ASSIGNMENT_STRATEGIES,
  QUEUE_ROLES,
  QUEUE_STATUS_TRANSITIONS,
  automaticAssignmentError,
  isQueueAnnotatorRole,
  queueRoleList,
} from "./constants";
import { coveredDrawerSx, useDrawerCovered } from "src/hooks/use-drawer-stack";

const STATUS_OPTIONS = [
  { value: "draft", label: "Draft" },
  { value: "active", label: "Active" },
  { value: "paused", label: "Paused" },
  { value: "completed", label: "Completed" },
];

const RESERVATION_TIMEOUT_OPTIONS = [
  { value: 15, label: "15 minutes" },
  { value: 30, label: "30 minutes" },
  { value: 60, label: "1 hour" },
  { value: 240, label: "4 hours" },
];

const DEFAULT_VALUES = {
  mode: "standard",
  name: "",
  description: "",
  instructions: "",
  assignment_strategy: "manual",
  annotations_required: 1,
  reservation_timeout_minutes: 60,
  requires_review: false,
  autoAssign: false,
  label_ids: [],
  annotators: [],
  status: "draft",
};

// ---------------------------------------------------------------------------
// Section card wrapper
// ---------------------------------------------------------------------------
Section.propTypes = {
  title: PropTypes.string.isRequired,
  subtitle: PropTypes.string,
  children: PropTypes.node,
};

function Section({ title, subtitle, children }) {
  return (
    <Box
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "4px",
        overflow: "hidden",
      }}
    >
      <Box
        sx={{
          px: 1.5,
          py: 1,
          bgcolor: "background.neutral",
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Typography variant="subtitle1" fontWeight={600}>
          {title}
        </Typography>
        {subtitle && (
          <Typography variant="caption" color="text.secondary">
            {subtitle}
          </Typography>
        )}
      </Box>
      <Box sx={{ p: 1.5 }}>{children}</Box>
    </Box>
  );
}

// ---------------------------------------------------------------------------
// Main drawer
// ---------------------------------------------------------------------------
CreateQueueDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  editQueue: PropTypes.object,
  onCreated: PropTypes.func,
};

export default function CreateQueueDrawer({
  open,
  onClose,
  editQueue,
  onCreated,
}) {
  const isEdit = editQueue && editQueue.id && !editQueue._isDuplicate;
  const isDuplicate = Boolean(
    editQueue?._isDuplicate && editQueue?._sourceQueueId,
  );
  const { user } = useAuthContext();
  const { mutate: createQueue, isPending: isCreating } =
    useCreateAnnotationQueue();
  const { mutate: updateQueue, isPending: isUpdating } =
    useUpdateAnnotationQueue();
  const { mutate: updateStatus, isPending: isStatusUpdating } =
    useUpdateAnnotationQueueStatus();
  const { mutate: copyQueueItems, isPending: isCopyingItems } =
    useCopyAnnotationQueueItems();
  const isPending =
    isCreating || isUpdating || isStatusUpdating || isCopyingItems;
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [includeItems, setIncludeItems] = useState(true);

  // Status lives behind its own state-machine endpoint, so only offer targets
  // the backend will accept from the queue's current status (plus the current
  // status itself, so the select can show where it stands). Offering an
  // unreachable target like "draft" just produces a guaranteed error.
  const currentStatus = editQueue?.status || "draft";
  const statusOptions = STATUS_OPTIONS.filter(
    (opt) =>
      opt.value === currentStatus ||
      (QUEUE_STATUS_TRANSITIONS[currentStatus] || []).includes(opt.value),
  );

  const { control, handleSubmit, reset, setValue, watch, trigger } = useForm({
    defaultValues: DEFAULT_VALUES,
  });

  const mode = watch("mode");
  const annotators = watch("annotators");
  const autoAssign = watch("autoAssign");
  const assignmentStrategy = watch("assignment_strategy");
  const annotatorCount = annotators.filter(isQueueAnnotatorRole).length;

  // RHF only re-runs field validation on user interaction with that field, so
  // the "Cannot exceed annotator count" error on `annotations_required` would
  // stay stale when annotators are added/removed or have their roles changed.
  // Re-trigger whenever the annotator count shifts so the error clears (or
  // re-appears) in step with the picker. The strategy limits it as well.
  useEffect(() => {
    trigger("annotations_required");
  }, [annotatorCount, assignmentStrategy, trigger]);

  useEffect(() => {
    if (open && editQueue) {
      const qLabels = editQueue.labels?.map((l) => l.label_id || l.id) || [];
      const qAnnotators =
        editQueue.annotators?.map((a) => ({
          userId: a.user_id,
          role: a.role || "annotator",
          roles: queueRoleList(a),
        })) || [];
      reset({
        mode: editQueue.mode || "standard",
        name: editQueue.name || "",
        description: editQueue.description || "",
        instructions: editQueue.instructions || "",
        assignment_strategy: editQueue.assignment_strategy || "manual",
        annotations_required: editQueue.annotations_required ?? 1,
        reservation_timeout_minutes:
          editQueue.reservation_timeout_minutes ?? 60,
        requires_review: editQueue.requires_review ?? false,
        autoAssign: editQueue.auto_assign ?? false,
        label_ids: qLabels,
        annotators: qAnnotators,
        status: editQueue.status || "draft",
      });
      setIncludeItems(
        Boolean(editQueue._isDuplicate && editQueue._sourceQueueId),
      );
      setAdvancedOpen(false);
    } else if (open) {
      // Pre-select the current user as manager for new queues
      const currentUserId = user?.id;
      reset({
        ...DEFAULT_VALUES,
        annotators: currentUserId
          ? [
              {
                userId: String(currentUserId),
                role: QUEUE_ROLES.MANAGER,
                roles: [
                  QUEUE_ROLES.MANAGER,
                  QUEUE_ROLES.REVIEWER,
                  QUEUE_ROLES.ANNOTATOR,
                ],
              },
            ]
          : [],
      });
      setAdvancedOpen(false);
    }
  }, [open, editQueue, reset, user]);

  const onSubmit = (formData) => {
    const payload = {
      name: formData.name,
      description: formData.description || "",
      instructions: formData.instructions || "",
      assignment_strategy: formData.assignment_strategy,
      annotations_required: formData.annotations_required,
      reservation_timeout_minutes: formData.reservation_timeout_minutes,
      requires_review: formData.requires_review,
      auto_assign: formData.autoAssign,
      ...(!isEdit ? { mode: formData.mode } : {}),
      ...(formData.mode === "pairwise"
        ? {}
        : { label_ids: formData.label_ids }),
      annotator_ids: formData.annotators.map((a) => a.userId),
      annotator_roles: Object.fromEntries(
        formData.annotators.map((a) => [a.userId, a.roles || [a.role]]),
      ),
    };

    if (isEdit) {
      // `status` is read-only on the queue serializer; it only moves through the
      // dedicated state-machine endpoint. Save settings first, then transition
      // status separately (and only when it actually changed — a no-op
      // same-status transition is rejected by the state machine).
      const statusChanged = formData.status !== currentStatus;
      updateQueue(
        { id: editQueue.id, ...payload },
        {
          onSuccess: () => {
            if (!statusChanged) {
              onClose();
              return;
            }
            updateStatus(
              { id: editQueue.id, status: formData.status },
              {
                onSuccess: () => onClose(),
                // Keep the drawer open on failure so the user can pick a valid
                // target; the status hook surfaces the backend reason.
              },
            );
          },
        },
      );
    } else {
      createQueue(payload, {
        onSuccess: (data) => {
          const created = data?.data?.result || data?.data;
          const createdId = created?.id;
          if (isDuplicate && includeItems && createdId) {
            copyQueueItems(
              {
                sourceQueueId: editQueue._sourceQueueId,
                targetQueueId: createdId,
                mode: formData.mode,
              },
              {
                onSettled: () => {
                  onCreated?.(created);
                  onClose();
                },
              },
            );
            return;
          }
          onCreated?.(created);
          onClose();
        },
      });
    }
  };

  const covered = useDrawerCovered(open);

  return (
    <Drawer
      sx={coveredDrawerSx(covered)}
      anchor="right"
      open={open}
      onClose={onClose}
      PaperProps={{
        sx: {
          width: { xs: "100%", sm: "45vw" },
          minWidth: { xs: "100%", sm: 640 },
          maxWidth: "100%",
          borderRadius: "0 !important",
        },
      }}
    >
      <Box
        component="form"
        onSubmit={handleSubmit(onSubmit)}
        sx={{ display: "flex", flexDirection: "column", height: "100%" }}
      >
        {/* ── Header ─────────────────────────────────────────── */}
        <Box
          sx={{
            px: 3,
            py: 2,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Stack
            direction="row"
            alignItems="flex-start"
            justifyContent="space-between"
            spacing={1.5}
          >
            <Box sx={{ minWidth: 0, flex: 1 }}>
              <Typography variant="h6">
                {isEdit ? "Edit annotation queue" : "Create annotation queue"}
              </Typography>
              <Typography variant="body2" color="text.secondary">
                Annotation queues let you organize traces for review and
                labeling.
              </Typography>
            </Box>
            <IconButton
              aria-label="Close"
              onClick={onClose}
              size="small"
              sx={{ mt: 0.5, flexShrink: 0 }}
            >
              <Iconify icon="solar:close-linear" />
            </IconButton>
          </Stack>
        </Box>

        {/* ── Body ───────────────────────────────────────────── */}
        <Box sx={{ flex: 1, overflow: "auto", px: 3, py: 2.5 }}>
          <Stack spacing={3}>
            {/* ── Section: Queue Details ───────────────────── */}
            <Section title="Queue Details">
              <Stack spacing={3}>
                <Controller
                  name="name"
                  control={control}
                  rules={{ required: "Please enter a name for this queue" }}
                  render={({ field, fieldState }) => (
                    <TextField
                      {...field}
                      label="Queue Name"
                      size="small"
                      fullWidth
                      required
                      placeholder="eg: Hallucination analysis v2"
                      error={!!fieldState.error}
                      helperText={
                        fieldState.error?.message ||
                        "A short, descriptive name annotators will recognize"
                      }
                      inputProps={{ maxLength: 255 }}
                      FormHelperTextProps={{
                        sx: { ml: 0, color: "text.secondary" },
                      }}
                      sx={{
                        "& .MuiOutlinedInput-root": { borderRadius: "4px" },
                      }}
                    />
                  )}
                />

                <Controller
                  name="description"
                  control={control}
                  render={({ field }) => (
                    <TextField
                      {...field}
                      label="Description"
                      size="small"
                      fullWidth
                      multiline
                      rows={2}
                      placeholder="Brief description of this queue's purpose"
                      sx={{
                        "& .MuiOutlinedInput-root": { borderRadius: "4px" },
                      }}
                    />
                  )}
                />

                <Controller
                  name="mode"
                  control={control}
                  render={({ field }) => (
                    <TextField
                      {...field}
                      select
                      label="Queue mode"
                      size="small"
                      fullWidth
                      // A copy keeps the mode: its items are pairs or single
                      // items by the mode of the original.
                      disabled={!!isEdit || isDuplicate}
                      helperText={
                        mode === "pairwise"
                          ? "Annotators compare two sources and vote A, B or tie. No labels are needed. The mode cannot be changed later."
                          : "Annotators label one item at a time. The mode cannot be changed later."
                      }
                      FormHelperTextProps={{
                        sx: { ml: 0, color: "text.secondary" },
                      }}
                    >
                      <MenuItem value="standard">Standard</MenuItem>
                      <MenuItem value="pairwise">Pairwise</MenuItem>
                    </TextField>
                  )}
                />

                {isEdit && (
                  <Controller
                    name="status"
                    control={control}
                    render={({ field }) => (
                      <TextField
                        {...field}
                        select
                        label="Status"
                        size="small"
                        fullWidth
                        sx={{
                          "& .MuiOutlinedInput-root": { borderRadius: "4px" },
                        }}
                      >
                        {statusOptions.map((opt) => (
                          <MenuItem key={opt.value} value={opt.value}>
                            {opt.label}
                          </MenuItem>
                        ))}
                      </TextField>
                    )}
                  />
                )}
              </Stack>
            </Section>

            {/* ── Section: Annotation Labels ───────────────── */}
            {mode !== "pairwise" && (
              <Section
                title="Annotation Labels"
                subtitle="Choose labels that annotators will assign to items in this queue."
              >
                <Controller
                  name="label_ids"
                  control={control}
                  rules={{
                    validate: (value) =>
                      mode === "pairwise" ||
                      (Array.isArray(value) && value.length > 0) ||
                      "At least one label is required",
                  }}
                  render={({ field, fieldState }) => (
                    <>
                      <LabelPicker
                        selectedIds={field.value}
                        onChange={(ids) => field.onChange(ids)}
                        lockLastSelected={isEdit}
                      />
                      {fieldState.error && (
                        <Typography
                          variant="caption"
                          color="error.main"
                          sx={{ mt: 0.75, display: "block" }}
                        >
                          {fieldState.error.message}
                        </Typography>
                      )}
                    </>
                  )}
                />
              </Section>
            )}

            {/* ── Section: Annotators ──────────────────────── */}
            <Section
              title="Annotators"
              subtitle="Annotators label items; Reviewers approve completed items."
            >
              <Stack spacing={2}>
                <AnnotatorPicker
                  value={annotators}
                  onChange={(a) => setValue("annotators", a)}
                  creatorId={
                    isEdit ? editQueue?.created_by : String(user?.id || "")
                  }
                  highlightAutoAssigned={autoAssign}
                  isManager
                />

                <Controller
                  name="autoAssign"
                  control={control}
                  render={({ field }) => (
                    <FormControlLabel
                      control={
                        <Checkbox
                          size="small"
                          checked={field.value}
                          disabled={
                            assignmentStrategy !== "manual" && !field.value
                          }
                          onChange={(e) => field.onChange(e.target.checked)}
                        />
                      }
                      label={
                        <Box>
                          <Typography
                            variant="body2"
                            fontWeight={500}
                            color="text.primary"
                          >
                            Auto-assign items to all annotators
                          </Typography>
                          <Typography variant="caption" color="text.secondary">
                            When on, all annotators are assigned to every item
                            and anyone can annotate any item
                          </Typography>
                        </Box>
                      }
                      sx={{ alignItems: "flex-start" }}
                    />
                  )}
                />

                <Controller
                  name="annotations_required"
                  control={control}
                  rules={{
                    validate: (value) => {
                      const n = Number(value);
                      if (!value && value !== 0)
                        return "Enter how many submissions each item needs";
                      if (n < 1) return "Each item needs at least 1 submission";
                      if (annotatorCount > 0 && n > annotatorCount)
                        return `Can't be more than the number of annotators added (${annotatorCount})`;
                      return (
                        automaticAssignmentError(
                          assignmentStrategy,
                          n,
                          editQueue,
                        ) ?? true
                      );
                    },
                  }}
                  render={({ field, fieldState }) => (
                    <TextField
                      {...field}
                      onChange={(e) => {
                        const raw = e.target.value;
                        field.onChange(raw === "" ? "" : parseInt(raw, 10));
                      }}
                      label="Submissions per item"
                      type="number"
                      size="small"
                      fullWidth
                      error={!!fieldState.error}
                      inputProps={{ min: 1, max: 10 }}
                      helperText={
                        fieldState.error?.message ||
                        "How many annotators must label each item — at most the number you've added"
                      }
                      FormHelperTextProps={{
                        sx: { ml: 0, color: "text.secondary" },
                      }}
                      sx={{
                        "& .MuiOutlinedInput-root": { borderRadius: "4px" },
                      }}
                    />
                  )}
                />
              </Stack>
            </Section>

            {/* ── Section: Guidelines ──────────────────────── */}
            <Section title="Annotation Guidelines">
              <Controller
                name="instructions"
                control={control}
                render={({ field }) => (
                  <TextField
                    {...field}
                    label="Instructions"
                    size="small"
                    fullWidth
                    multiline
                    rows={4}
                    placeholder="If the response is unclear or incomplete, choose the closest matching label"
                    helperText="Supports markdown formatting"
                    FormHelperTextProps={{
                      sx: { ml: 0, color: "text.secondary" },
                    }}
                    sx={{ "& .MuiOutlinedInput-root": { borderRadius: "4px" } }}
                  />
                )}
              />
            </Section>

            {/* ── Section: Duplicate options ────────────────── */}
            {isDuplicate && (
              <Box
                sx={{
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: "4px",
                  px: 1.5,
                  py: 1,
                }}
              >
                <FormControlLabel
                  control={
                    <Checkbox
                      size="small"
                      checked={includeItems}
                      onChange={(e) => setIncludeItems(e.target.checked)}
                    />
                  }
                  label={
                    <Typography variant="body2">
                      {typeof editQueue?.item_count === "number" &&
                      editQueue.item_count > 0
                        ? `Include items from original queue (${editQueue.item_count})`
                        : "Include items from original queue"}
                    </Typography>
                  }
                />
                <Typography
                  variant="caption"
                  color="text.secondary"
                  sx={{ display: "block", pl: 3.5 }}
                >
                  Copies the original queue&apos;s items without existing
                  annotations or review history.
                </Typography>
              </Box>
            )}

            {/* ── Advanced Settings (collapsible) ──────────── */}
            <Box>
              <ButtonBase
                component="div"
                onClick={() => setAdvancedOpen((v) => !v)}
                sx={{
                  justifyContent: "flex-start",
                  textAlign: "left",
                  display: "flex",
                  alignItems: "center",
                  gap: 0.5,
                  cursor: "pointer",
                  py: 0.5,
                  "&:hover": { opacity: 0.8 },
                }}
              >
                <Iconify
                  icon={
                    advancedOpen
                      ? "solar:alt-arrow-down-linear"
                      : "solar:alt-arrow-right-linear"
                  }
                  width={18}
                  sx={{ color: "text.secondary" }}
                />
                <Typography
                  variant="subtitle2"
                  color="text.secondary"
                  sx={{ fontSize: 11 }}
                >
                  Advanced settings
                </Typography>
                {!advancedOpen && (
                  <Typography
                    variant="caption"
                    color="text.secondary"
                    sx={{ ml: 0.5 }}
                  >
                    Assignment strategy, reservation timeout, review
                  </Typography>
                )}
              </ButtonBase>

              <Collapse in={advancedOpen}>
                <Box
                  sx={{
                    mt: 1,
                    border: "1px solid",
                    borderColor: "divider",
                    borderRadius: "4px",
                    p: 1.5,
                  }}
                >
                  <Stack spacing={3}>
                    {/* Assignment Strategy */}
                    <FormControl>
                      <FormLabel
                        sx={{
                          fontSize: 11,
                          mb: 0.5,
                          color: "text.secondary",
                          fontWeight: "fontWeightMedium",
                        }}
                      >
                        Assignment Strategy
                      </FormLabel>
                      <Controller
                        name="assignment_strategy"
                        control={control}
                        render={({ field }) => (
                          <RadioGroup {...field} row>
                            <FormControlLabel
                              value="manual"
                              control={<Radio size="small" />}
                              label={
                                <Typography variant="body2">Manual</Typography>
                              }
                            />
                            {/* Chosen in the queue's settings; kept here. */}
                            {AUTOMATIC_ASSIGNMENT_STRATEGIES.filter(
                              ({ value }) =>
                                value === editQueue?.assignment_strategy,
                            ).map(({ value, label }) => (
                              <FormControlLabel
                                key={value}
                                value={value}
                                control={<Radio size="small" />}
                                label={
                                  <Typography variant="body2">
                                    {label}
                                  </Typography>
                                }
                              />
                            ))}
                          </RadioGroup>
                        )}
                      />
                    </FormControl>

                    {/* Reservation Timeout */}
                    <Controller
                      name="reservation_timeout_minutes"
                      control={control}
                      render={({ field }) => (
                        <TextField
                          {...field}
                          select
                          label="Reservation timeout"
                          size="small"
                          fullWidth
                          helperText="How long an item stays reserved for an annotator"
                          FormHelperTextProps={{
                            sx: { ml: 0, color: "text.secondary" },
                          }}
                          sx={{
                            "& .MuiOutlinedInput-root": { borderRadius: "4px" },
                          }}
                        >
                          {RESERVATION_TIMEOUT_OPTIONS.map((opt) => (
                            <MenuItem key={opt.value} value={opt.value}>
                              {opt.label}
                            </MenuItem>
                          ))}
                        </TextField>
                      )}
                    />

                    {/* Requires Review */}
                    <Controller
                      name="requires_review"
                      control={control}
                      render={({ field }) => (
                        <FormControlLabel
                          control={
                            <Checkbox
                              size="small"
                              checked={field.value}
                              onChange={(e) => field.onChange(e.target.checked)}
                            />
                          }
                          label={
                            <Typography
                              variant="body2"
                              fontWeight={500}
                              color="text.primary"
                            >
                              Require reviewer approval
                            </Typography>
                          }
                        />
                      )}
                    />
                  </Stack>
                </Box>
              </Collapse>
            </Box>
          </Stack>
        </Box>

        {/* ── Footer ─────────────────────────────────────────── */}
        <Stack
          direction="row"
          spacing={1.5}
          justifyContent="flex-end"
          sx={{ px: 3, py: 2, borderTop: "1px solid", borderColor: "divider" }}
        >
          <Button
            variant="outlined"
            color="primary"
            onClick={onClose}
            disabled={isPending}
            sx={{ minWidth: 160 }}
          >
            Cancel
          </Button>
          <Button
            type="submit"
            variant="contained"
            color="primary"
            disabled={isPending}
            sx={{ minWidth: 160 }}
          >
            {isEdit ? "Save changes" : "Create annotation queue"}
          </Button>
        </Stack>
      </Box>
    </Drawer>
  );
}
