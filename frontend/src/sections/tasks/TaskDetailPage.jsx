import React, { useCallback, useEffect, useRef, useState } from "react";
import { SegmentedTabs } from "src/components/tabs/tabs";
import {
  Alert,
  Box,
  Button,
  MenuItem,
  Stack,
  Tab,
  Typography,
} from "@mui/material";
import { LoadingButton } from "@mui/lab";
import { useForm, useWatch } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useNavigate, useParams } from "react-router";
import axios, { endpoints } from "src/utils/axios";
import { enqueueSnackbar } from "src/components/snackbar";
import Iconify from "src/components/iconify";
import TaskPanels from "./components/task_panels";
import TaskLogsView from "src/sections/common/EvalsTasks/TaskLogsView";
import { useGetTaskData } from "src/sections/common/EvalsTasks/common";
import {
  executionPayload,
  withoutFieldName,
} from "src/sections/common/EvalsTasks/task_execution";
import {
  settleWebhookAfterSave,
  webhookErrors,
  webhookPayload,
} from "src/sections/common/EvalsTasks/task_webhook";
import { SpendNotice } from "src/sections/common/EvalsTasks/TaskExecutionFields";
import {
  isResumableTaskStatus,
  shouldPollTaskStatus,
} from "src/sections/common/EvalsTasks/task_status";
import { useResumeEvalTask } from "src/sections/common/EvalsTasks/useResumeEvalTask";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import CustomPopover, { usePopover } from "src/components/custom-popover";
import TaskHeader from "./components/TaskHeader";
import SavedTaskSelection from "./components/sampling_selection_summary";
import TaskConfigPanel from "./components/TaskConfigPanel";
import TaskLivePreview from "./components/TaskLivePreview";
import TaskUsageTab from "./components/TaskUsageTab";
import SamplingAuditPanel from "./components/SamplingAuditPanel";
import DatasetScoringProgress from "./components/DatasetScoringProgress";
import { extractTaskDatasetSource } from "./datasetSourceApi";
import { samplingPolicyForApi } from "./components/samplingPolicyForm";
import { samplingContextError } from "./components/simpleSamplingPolicy";
import {
  NewTaskValidationSchema,
  getDefaultTaskValues,
  getNewTaskFilters,
  samplingRequestFilterFields,
} from "./schema";
import { getTaskConfigSignature } from "./taskConfigSignature";
import TaskConfirmDialog from "src/sections/common/EvalsTasks/EditTaskDrawer/TaskConfirmBox";
import DuplicateTaskDialog from "./components/DuplicateTaskDialog";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import ContentSkeleton from "src/components/content-skeleton";

const getTaskDetailsErrorMessage = (error) =>
  getSafeActionErrorMessage(error, "Task details could not be loaded.");

const TAB_OPTIONS = [
  { label: "Details", value: "details", icon: "solar:settings-linear" },
  { label: "Logs", value: "logs", icon: "solar:notebook-linear" },
  { label: "Usage", value: "usage", icon: "solar:chart-2-linear" },
];
// Shown only for tasks with a sampling policy: an advisory, read-only audit.
const SAMPLING_AUDIT_TAB = {
  label: "Sampling audit",
  value: "sampling",
  icon: "solar:pie-chart-2-linear",
};

const firstFilterValue = (value) => {
  if (Array.isArray(value)) return value.find(Boolean) || null;
  return value || null;
};

const getLinkedTraceSource = (taskDetails) => {
  const filters = taskDetails?.filters_applied || taskDetails?.filters || {};
  const projectId =
    taskDetails?.project_id ||
    taskDetails?.projectId ||
    filters.project_id ||
    filters.projectId;
  const traceId = firstFilterValue(filters.trace_id || filters.traceId);
  if (!projectId || !traceId) return null;
  return {
    label: "Open source",
    path: `/dashboard/observe/${projectId}/trace/${traceId}`,
  };
};

// The two dates of the window and their preset are one choice.
const TIME_WINDOW = ["startDate", "endDate", "datePreset"];

const editedFields = (dirtyFields) => {
  const names = Object.keys(dirtyFields).filter((name) => dirtyFields[name]);
  return names.some((name) => TIME_WINDOW.includes(name))
    ? [...new Set([...names, ...TIME_WINDOW])]
    : names;
};

// The server's evaluations with what was changed here, by id and never by place:
// edits win, what was removed here stays removed, what was added here stays.
// `savedIds` are the ones of the server's list before.
const joinEvals = (server, shown, savedIds) => {
  const shownById = new Map(shown.map((item) => [item.id, item]));
  const known = new Set([...savedIds, ...server.map(({ id }) => id)]);
  return [
    ...server
      .filter(({ id }) => shownById.has(id) || !savedIds.includes(id))
      .map((item) =>
        shownById.get(item.id)?.pendingUpdate ? shownById.get(item.id) : item,
      ),
    ...shown.filter(({ id }) => !known.has(id)),
  ];
};

const TaskDetailPage = () => {
  const { taskId } = useParams();
  const navigate = useNavigate();
  const { role } = useAuthContext();
  const canEditTask =
    RolePermission.OBSERVABILITY[PERMISSIONS.ADD_TASKS_ALERTS][role];
  const queryClient = useQueryClient();
  const popover = usePopover();
  const [tab, setTab] = useState("details");
  const [confirmMode, setConfirmMode] = useState(null);
  const [duplicateDialogOpen, setDuplicateDialogOpen] = useState(false);

  // Test runner — imperative handle from the live preview
  const previewRef = useRef(null);
  const [testState, setTestState] = useState({
    canTest: false,
    isTesting: false,
  });
  const handleTestStateChange = useCallback((next) => {
    setTestState(next);
  }, []);

  const {
    data: taskDetails,
    isLoading,
    isError,
    error,
    isFetching,
    refetch,
  } = useGetTaskData(taskId, {
    enabled: !!taskId,
    // Poll while non-terminal so the header/badge advance without a refresh.
    // queryFn returns the raw axios response, so status is pre-`select`.
    refetchInterval: (query) =>
      shouldPollTaskStatus(query?.state?.data?.data?.result) ? 4000 : false,
  });

  const {
    control,
    handleSubmit,
    getValues,
    setValue,
    reset,
    formState: { dirtyFields },
  } = useForm({
    defaultValues: getDefaultTaskValues(null, null),
    resolver: zodResolver(NewTaskValidationSchema()),
  });

  const project = useWatch({ control, name: "project" });
  const formValues = useWatch({ control });

  const hydratedConfigRef = useRef(null);
  const hydratedTaskIdRef = useRef(null);
  const savedEvalIdsRef = useRef([]);

  // Populate the form when the task's settings arrive or change. A poll that
  // brings only a new status must not empty what someone is typing.
  useEffect(() => {
    if (!taskDetails) return;
    const key = JSON.stringify([taskId, getTaskConfigSignature(taskDetails)]);
    if (hydratedConfigRef.current === key) return;
    const sameTask = hydratedTaskIdRef.current === taskId;
    // Changed elsewhere, by Falcon perhaps: what was edited here stays.
    const isChangedElsewhere = sameTask && hydratedConfigRef.current !== null;
    hydratedConfigRef.current = key;
    hydratedTaskIdRef.current = taskId;
    const defaults = getDefaultTaskValues(taskDetails, null);
    const server = defaults.evalsDetails || [];
    const shown = sameTask ? getValues("evalsDetails") || [] : [];
    const evalsDetails = isChangedElsewhere
      ? joinEvals(server, shown, savedEvalIdsRef.current)
      : joinEvals(
          server,
          shown.filter((item) => item.pendingUpdate),
          [],
        );
    savedEvalIdsRef.current = server.map(({ id }) => id);
    // Each field as a whole. reset() with keepDirtyValues joins the lists in it
    // place by place.
    const edited = (isChangedElsewhere ? editedFields(dirtyFields) : [])
      .filter((name) => name !== "evalsDetails")
      .map((name) => [name, getValues(name)]);
    reset({ ...defaults, evalsDetails, samplingTaskId: taskId });
    edited.forEach(([name, value]) =>
      setValue(name, value, { shouldDirty: true }),
    );
    // dirtyFields is only read here: an edit alone must not run this.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [taskDetails, taskId, reset, getValues, setValue]);

  // ── Mutations ──
  const { mutate: updateTask, isPending: isUpdating } = useMutation({
    meta: { errorHandled: true },
    mutationFn: ({ payload }) =>
      axios.patch(endpoints.project.patchEvalTask(), {
        ...payload,
        // Confirmation reads raw watched form state, not the resolver's output.
        ...(payload.sampling_policy !== undefined
          ? { sampling_policy: samplingPolicyForApi(payload.sampling_policy) }
          : {}),
      }),
    onSuccess: (_data, { mode, payload }) => {
      const updatedId = payload.eval_task_id;
      // The typed webhook address is write-only again, as after a reload.
      settleWebhookAfterSave(setValue, payload);
      const currentEvals = getValues("evalsDetails");
      if (
        Array.isArray(currentEvals) &&
        currentEvals.some((item) => item?.pendingUpdate)
      ) {
        setValue(
          "evalsDetails",
          currentEvals.map((item) => {
            if (!item?.pendingUpdate) return item;
            const { pendingUpdate: _unused, ...rest } = item;
            return rest;
          }),
          { shouldDirty: false },
        );
      }
      hydratedConfigRef.current = null;
      // A fresh run archives/replaces the cohort. Do not leave its old audit
      // visible while the current cohort is being fetched or has not frozen.
      queryClient.resetQueries({ queryKey: ["samplingAudit", updatedId] });
      queryClient.resetQueries({ queryKey: ["eval-task-logs", updatedId] });
      queryClient.invalidateQueries({ queryKey: ["taskDetails", updatedId] });
      queryClient.invalidateQueries({ queryKey: ["eval-tasks"] });
      enqueueSnackbar(
        mode === "rerun" ? "Re-run started" : "Task updated successfully",
        { variant: "success" },
      );
    },
    onError: (err, { mode }) => {
      enqueueSnackbar(
        withoutFieldName(
          getSafeActionErrorMessage(
            err,
            mode === "rerun"
              ? "Failed to start the re-run"
              : "Task could not be updated. Review the filters and try again.",
          ),
        ),
        { variant: "error" },
      );
    },
  });

  // Optimistically flip the header badge on click. The cache holds the raw
  // axios response, so status lives at data.data.result.
  const setCachedTaskStatus = (status) =>
    queryClient.setQueryData(["taskDetails", taskId], (old) =>
      old?.data?.result
        ? {
            ...old,
            data: { ...old.data, result: { ...old.data.result, status } },
          }
        : old,
    );

  const optimisticStatus = async (status) => {
    await queryClient.cancelQueries({ queryKey: ["taskDetails", taskId] });
    const prev = queryClient.getQueryData(["taskDetails", taskId]);
    setCachedTaskStatus(status);
    return { prev };
  };
  const rollbackStatus = (ctx) => {
    if (ctx?.prev !== undefined)
      queryClient.setQueryData(["taskDetails", taskId], ctx.prev);
  };
  const reconcileStatus = () => {
    queryClient.invalidateQueries({ queryKey: ["samplingAudit", taskId] });
    queryClient.invalidateQueries({ queryKey: ["taskDetails", taskId] });
    queryClient.invalidateQueries({ queryKey: ["eval-tasks"] });
  };

  const { mutate: pauseTask } = useMutation({
    // {} body required — the request-contract interceptor drops a bodyless POST.
    mutationFn: () => axios.post(endpoints.project.pauseEvalTask(taskId), {}),
    meta: { errorHandled: true },
    onMutate: () => optimisticStatus("paused"),
    onError: (_e, _v, ctx) => {
      rollbackStatus(ctx);
      enqueueSnackbar("Failed to pause task", { variant: "error" });
    },
    onSuccess: () => enqueueSnackbar("Task paused", { variant: "success" }),
    onSettled: reconcileStatus,
  });

  const { mutate: resumeTask } = useResumeEvalTask({
    // pending (not running): resume re-queues, so the badge moves forward only.
    onMutate: () => optimisticStatus("pending"),
    onError: (_e, _v, ctx) => {
      rollbackStatus(ctx);
      enqueueSnackbar("Failed to resume task. It may have already finished.", {
        variant: "error",
      });
    },
    onSuccess: () => enqueueSnackbar("Task resumed", { variant: "success" }),
    onSettled: reconcileStatus,
  });

  const { mutate: renameTask } = useMutation({
    mutationFn: (newName) =>
      axios.patch(endpoints.project.updateEvalTask(taskId), {
        name: newName,
      }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["taskDetails", taskId] });
      queryClient.invalidateQueries({ queryKey: ["eval-tasks"] });
      enqueueSnackbar("Task renamed", { variant: "success" });
    },
  });

  // Re-run is reachable from the Logs tab, where an invalid field isn't
  // rendered — a silent validation failure would read as a broken button.
  const openConfirm = useCallback(
    (mode) =>
      handleSubmit(
        () => {
          const samplingError = samplingContextError(getValues());
          if (samplingError) {
            setTab("details");
            enqueueSnackbar(samplingError, { variant: "error" });
          } else setConfirmMode(mode);
        },
        () => {
          setTab("details");
          enqueueSnackbar(
            "Fix the highlighted fields before running this task.",
            { variant: "error" },
          );
        },
      )(),
    [handleSubmit, getValues],
  );

  const { mutate: duplicateTask, isPending: isDuplicating } = useMutation({
    mutationFn: (payload) =>
      axios.post(endpoints.project.createEvalTask(), {
        ...payload,
        ...(payload.sampling_policy !== undefined
          ? { sampling_policy: samplingPolicyForApi(payload.sampling_policy) }
          : {}),
      }),
    meta: { errorHandled: true },
    onSuccess: (resp) => {
      queryClient.invalidateQueries({ queryKey: ["eval-tasks"] });
      enqueueSnackbar("Your task has been duplicated", { variant: "success" });
      const newId = resp?.data?.result?.id;
      navigate(newId ? `/dashboard/tasks/${newId}` : "/dashboard/tasks");
    },
    onError: (err) => {
      enqueueSnackbar(
        err?.response?.data?.result ||
          err?.message ||
          "Failed to duplicate task",
        { variant: "error" },
      );
    },
  });

  const handleOpenDuplicateDialog = () => {
    popover.onClose();
    setDuplicateDialogOpen(true);
  };

  const handleConfirmDuplicate = (taskName) => {
    if (!taskDetails || isDuplicating) return;
    const src = formValues?.name
      ? formValues
      : getDefaultTaskValues(taskDetails, null);

    if ((src.evalsDetails || []).some((item) => item?.pendingUpdate)) {
      enqueueSnackbar(
        "Save the task or discard the evaluator changes before duplicating it.",
        { variant: "error" },
      );
      return;
    }

    const samplingError = samplingContextError(src);
    if (samplingError) {
      enqueueSnackbar(samplingError, { variant: "error" });
      return;
    }
    const isDateDirty = Boolean(dirtyFields?.startDate || dirtyFields?.endDate);
    const hasSavedDateRange = Boolean(
      taskDetails?.filters_applied?.date_range?.length ||
        taskDetails?.filters_applied?.start_date ||
        taskDetails?.filters_applied?.end_date ||
        taskDetails?.start_date ||
        taskDetails?.end_date,
    );
    const includeDateRange = hasSavedDateRange || isDateDirty;

    const { filters: wireFilters, attributeFilters } = getNewTaskFilters(
      src,
      src.project,
      !includeDateRange,
    );

    if (!includeDateRange && wireFilters.date_range) {
      delete wireFilters.date_range;
    }

    const payload = {
      name: taskName,
      project: src.project,
      run_type: src.runType,
      row_type: src.rowType,
      ...(src.runType !== "continuous" &&
      Number.isFinite(Number(src.spansLimit)) &&
      Number(src.spansLimit) > 0
        ? { spans_limit: Number(src.spansLimit) }
        : {}),
      sampling_rate: src.samplingRate,
      ...(src.samplingPolicy ? { sampling_policy: src.samplingPolicy } : {}),
      evals: src.evalsDetails?.map((item) => item.id || item) || [],
      filters: {
        ...wireFilters,
        ...(attributeFilters?.length > 0 ? { filters: attributeFilters } : {}),
      },
      ...executionPayload(src),
      // The saved webhook address cannot be read, so a copy has none (the
      // dialog says so) unless one is typed here.
      ...webhookPayload(src, { copy: true }),
    };
    duplicateTask(payload, {
      onSuccess: () => {
        setDuplicateDialogOpen(false);
      },
    });
  };

  const handleConfirm = useCallback(
    (editType) => {
      const data = formValues;
      const samplingError = samplingContextError(data);
      if (samplingError) {
        enqueueSnackbar(samplingError, { variant: "error" });
        setConfirmMode(null);
        return;
      }
      const firstWebhookError = Object.values(webhookErrors(data))[0];
      if (firstWebhookError) {
        enqueueSnackbar(firstWebhookError, { variant: "error" });
        setConfirmMode(null);
        return;
      }
      let filterFields;
      try {
        filterFields = samplingRequestFilterFields(data, data.project);
      } catch (error) {
        if (!(error instanceof RangeError)) throw error;
        enqueueSnackbar(error.message, { variant: "error" });
        setConfirmMode(null);
        return;
      }

      const windowEdited = Boolean(
        dirtyFields.startDate || dirtyFields.endDate || dirtyFields.datePreset,
      );
      if (
        confirmMode === "save" &&
        !windowEdited &&
        Array.isArray(data.savedHistoricalWindow) &&
        data.savedHistoricalWindow.length === 2 &&
        filterFields.filters?.date_range
      ) {
        const nextFilters = {
          ...filterFields.filters,
          date_range: [...data.savedHistoricalWindow],
        };
        if (data.savedDatePreset !== undefined) {
          nextFilters.date_preset = data.savedDatePreset;
        } else {
          delete nextFilters.date_preset;
        }
        filterFields = { ...filterFields, filters: nextFilters };
      }

      const evalConfigUpdates = (data.evalsDetails || [])
        .filter((item) => item?.pendingUpdate)
        .map((item) => ({ id: item.id, ...item.pendingUpdate }));

      const transformedData = {
        eval_task_id: taskId,
        evals: data.evalsDetails?.map((item) => item.id || item) || [],
        ...(evalConfigUpdates.length
          ? { eval_config_updates: evalConfigUpdates }
          : {}),
        ...filterFields,
        project_id: data.project,
        name: data.name,
        project: data.project,
        run_type: data.runType,
        sampling_rate: data.samplingRate,
        ...(data.samplingPolicy || taskDetails.sampling_policy
          ? { sampling_policy: data.samplingPolicy ?? null }
          : {}),
        spans_limit: data.spansLimit ? Number(data.spansLimit) : undefined,
        ...executionPayload(data),
        ...webhookPayload(data),
        edit_type: editType,
      };
      updateTask({ payload: transformedData, mode: confirmMode });
      setConfirmMode(null);
    },
    [formValues, dirtyFields, updateTask, confirmMode, taskDetails, taskId],
  );

  if (isLoading && !taskDetails) {
    return (
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          height: "100%",
        }}
      >
        <ContentSkeleton variant="panel" />
      </Box>
    );
  }

  if (!taskDetails) {
    const message = getTaskDetailsErrorMessage(error);
    return (
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          minHeight: "100%",
          px: 3,
        }}
      >
        <Stack
          spacing={2}
          alignItems="center"
          sx={{ maxWidth: 420, textAlign: "center" }}
        >
          <Iconify
            icon="solar:clipboard-remove-linear"
            width={38}
            sx={{ color: "text.disabled" }}
          />
          <Box>
            <Typography variant="h6">Task not available</Typography>
            <Typography
              variant="body2"
              sx={{ mt: 0.75, color: "text.secondary" }}
            >
              {message}
            </Typography>
          </Box>
          <Stack direction="row" spacing={1}>
            <Button
              variant="outlined"
              size="small"
              onClick={() => refetch?.()}
              disabled={isFetching}
            >
              Retry
            </Button>
            <Button
              variant="contained"
              size="small"
              onClick={() => navigate("/dashboard/tasks")}
              startIcon={<Iconify icon="solar:arrow-left-linear" width={13} />}
            >
              Back to Tasks
            </Button>
          </Stack>
        </Stack>
      </Box>
    );
  }

  const status = (taskDetails.status || "").toLowerCase();
  // Dataset-source tasks keep their scope in filters_applied. They have no
  // trace project, row type or time window. Saving or re-running through the
  // trace path would drop the dataset scope, and resuming would start a trace
  // run, so they run from the dataset panel instead.
  const datasetSource = extractTaskDatasetSource(taskDetails);
  const canPause = !datasetSource && status === "running";
  const canResume = !datasetSource && isResumableTaskStatus(status);
  const linkedTraceSource = getLinkedTraceSource(taskDetails);

  // A re-run mid-flight would race the live run.
  const rerunBlockedReason = !canEditTask
    ? "You don't have permission to run tasks."
    : status === "running" || status === "pending"
      ? "Wait for the current run to finish."
      : "";

  // Pause/Resume stay in the header
  const headerActions = (
    <>
      {linkedTraceSource && (
        <Button
          variant="outlined"
          size="small"
          onClick={() => navigate(linkedTraceSource.path)}
          startIcon={<Iconify icon="solar:map-point-wave-linear" width={13} />}
        >
          {linkedTraceSource.label}
        </Button>
      )}
      {canPause && (
        <CustomTooltip
          show={!canEditTask}
          title="You don't have permission to manage tasks."
          size="small"
        >
          <span>
            <Button
              variant="outlined"
              size="small"
              disabled={!canEditTask}
              onClick={() => pauseTask()}
              startIcon={
                <Iconify icon="solar:pause-circle-linear" width={13} />
              }
            >
              Pause
            </Button>
          </span>
        </CustomTooltip>
      )}
      {canResume && (
        <CustomTooltip
          show={!canEditTask}
          title="You don't have permission to manage tasks."
          size="small"
        >
          <span>
            <Button
              variant="outlined"
              size="small"
              disabled={!canEditTask}
              onClick={() => resumeTask(taskId)}
              startIcon={<Iconify icon="solar:play-circle-linear" width={13} />}
            >
              Resume
            </Button>
          </span>
        </CustomTooltip>
      )}
      {!datasetSource && (
        <>
          <CustomTooltip
            show={!!rerunBlockedReason}
            title={rerunBlockedReason}
            size="small"
          >
            <span>
              <LoadingButton
                variant="outlined"
                size="small"
                onClick={() => openConfirm("rerun")}
                loading={isUpdating}
                disabled={!!rerunBlockedReason}
                startIcon={<Iconify icon="solar:restart-linear" width={13} />}
              >
                Re-run
              </LoadingButton>
            </span>
          </CustomTooltip>

          <LoadingButton
            variant="outlined"
            size="small"
            onClick={popover.onOpen}
            loading={isDuplicating}
            endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={13} />}
          >
            Actions
          </LoadingButton>

          <CustomPopover
            open={popover.open}
            onClose={popover.onClose}
            arrow="top-right"
            sx={{ width: 140 }}
          >
            <MenuItem
              onClick={handleOpenDuplicateDialog}
              disabled={!canEditTask || isDuplicating}
            >
              <Iconify icon="solar:copy-linear" width={14} />
              Duplicate
            </MenuItem>
          </CustomPopover>
        </>
      )}
    </>
  );

  return (
    <>
      <Box
        sx={{
          minWidth: 0,
          display: "flex",
          flexDirection: "column",
          height: "100%",
        }}
      >
        <TaskHeader
          mode="edit"
          name={taskDetails.name}
          projectName={
            datasetSource
              ? undefined
              : taskDetails.project_name ?? taskDetails.projectName
          }
          datasetName={
            datasetSource ? datasetSource.datasetName || "Dataset" : undefined
          }
          status={taskDetails.status}
          actions={headerActions}
          onNameChange={(newName) => renameTask(newName)}
          selectionSummary={
            datasetSource ? null : <SavedTaskSelection task={taskDetails} />
          }
        />

        {isError && (
          <Alert
            severity="error"
            action={
              <Button
                color="inherit"
                size="small"
                onClick={() => refetch?.()}
                disabled={isFetching}
              >
                Retry
              </Button>
            }
            sx={{ mx: 2, mt: 1, flexShrink: 0 }}
          >
            {getTaskDetailsErrorMessage(error)} Existing task details are still
            shown.
          </Alert>
        )}

        <SpendNotice task={taskDetails} sx={{ mx: 2, mt: 1, flexShrink: 0 }} />

        {/* Segmented-pill tabs — matches EvalDetailPage style */}
        <Box
          sx={{
            px: 2,
            pt: 1.5,
            pb: 1,
            flexShrink: 0,
            backgroundColor: "background.paper",
          }}
        >
          <SegmentedTabs
            value={tab}
            onChange={(_, val) => setTab(val)}
            sx={{ width: "fit-content" }}
          >
            {(taskDetails?.sampling_policy
              ? [...TAB_OPTIONS, SAMPLING_AUDIT_TAB]
              : TAB_OPTIONS
            ).map((t) => (
              <Tab
                key={t.value}
                value={t.value}
                label={
                  <Box
                    sx={{ display: "flex", alignItems: "center", gap: 0.75 }}
                  >
                    <Iconify icon={t.icon} width={13} />
                    {t.label}
                  </Box>
                }
              />
            ))}
          </SegmentedTabs>
        </Box>

        {/* Tab content */}
        <Box sx={{ flex: 1, minHeight: 0, overflow: "hidden" }}>
          {tab === "details" && (
            <TaskPanels
              leftPanel={
                <TaskConfigPanel
                  mode="edit"
                  control={control}
                  getValues={getValues}
                  setValue={setValue}
                  projectLocked
                  initialProjectName={
                    taskDetails.project_name ?? taskDetails.projectName
                  }
                  readOnly={!!datasetSource}
                />
              }
              rightPanel={
                datasetSource ? (
                  <DatasetScoringProgress
                    taskId={taskId}
                    datasetSource={datasetSource}
                    disabled={!canEditTask}
                    onProgressUpdated={reconcileStatus}
                  />
                ) : (
                  <TaskLivePreview
                    ref={previewRef}
                    control={control}
                    projectId={project}
                    onTestStateChange={handleTestStateChange}
                  />
                )
              }
            />
          )}

          {tab === "logs" && (
            <Box sx={{ height: "100%", overflow: "auto", p: 2 }}>
              <TaskLogsView
                evalTaskId={taskId}
                taskStatus={taskDetails?.status}
              />
            </Box>
          )}

          {tab === "usage" && (
            <Box sx={{ height: "100%", overflow: "hidden" }}>
              <TaskUsageTab taskId={taskId} projectId={project} />
            </Box>
          )}

          {tab === "sampling" && taskDetails?.sampling_policy && (
            <Box sx={{ height: "100%", overflow: "auto", p: 2 }}>
              <SamplingAuditPanel taskId={taskId} />
            </Box>
          )}
        </Box>

        {/* Footer with Test + Save — only on Details tab, trace tasks only */}
        {tab === "details" && !datasetSource && (
          <Box
            sx={{
              display: "flex",
              justifyContent: "flex-end",
              alignItems: "center",
              gap: 1,
              flexWrap: "wrap",
              px: 2,
              py: 1.25,
              borderTop: "1px solid",
              borderColor: "divider",
              backgroundColor: "background.paper",
              flexShrink: 0,
            }}
          >
            <LoadingButton
              variant="outlined"
              size="small"
              loading={testState.isTesting}
              disabled={!testState.canTest || !canEditTask}
              onClick={() => previewRef.current?.runTest()}
              startIcon={<Iconify icon="solar:play-circle-linear" width={13} />}
            >
              Test on this row
            </LoadingButton>
            <LoadingButton
              variant="contained"
              size="small"
              onClick={() => openConfirm("save")}
              loading={isUpdating}
              disabled={!canEditTask}
            >
              Save
            </LoadingButton>
          </Box>
        )}

        <TaskConfirmDialog
          title={confirmMode === "rerun" ? "Re-run Task" : "Update Task"}
          content="Select one of the options"
          confirmText={confirmMode === "rerun" ? "Re-run" : "Run task"}
          open={!!confirmMode}
          onClose={() => setConfirmMode(null)}
          onConfirm={handleConfirm}
          isLoading={isUpdating}
        />

        {duplicateDialogOpen && (
          <DuplicateTaskDialog
            open={duplicateDialogOpen}
            onClose={() => setDuplicateDialogOpen(false)}
            defaultName={`${formValues?.name || taskDetails?.name || "Task"}-duplicate`}
            onSubmit={handleConfirmDuplicate}
            isSubmitting={isDuplicating}
            note={
              taskDetails?.webhook_configured &&
              !formValues?.webhook_url?.trim()
                ? "The saved webhook URL is not copied. Add it on the new task to send results."
                : undefined
            }
          />
        )}
      </Box>
    </>
  );
};

export default TaskDetailPage;
