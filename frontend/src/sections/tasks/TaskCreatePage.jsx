import React, { useCallback, useEffect, useRef, useState } from "react";
import { Box, Button, IconButton, Stack } from "@mui/material";
import { LoadingButton } from "@mui/lab";
import { useForm, useWatch } from "react-hook-form";
import { useMutation } from "@tanstack/react-query";
import { zodResolver } from "@hookform/resolvers/zod";
import { endOfToday, sub } from "date-fns";
import { inferPresetForLegacy } from "src/sections/projects/legacyPresetInference";
import { useNavigate } from "react-router";
import { useSearchParams } from "react-router-dom";
import axios, { endpoints } from "src/utils/axios";
import { closeSnackbar, enqueueSnackbar } from "src/components/snackbar";
import { formatDate } from "src/utils/report-utils";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import { isUUID } from "src/utils/utils";
import { safeInAppPath } from "src/utils/safeInAppPath";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import TaskPanels from "./components/task_panels";
import Iconify from "src/components/iconify";
import TaskHeader from "./components/TaskHeader";
import TaskConfigPanel from "./components/TaskConfigPanel";
import TaskLivePreview from "./components/TaskLivePreview";
import { z } from "zod";
import { NewTaskValidationSchema } from "./schema";
import { useTaskDraft } from "./hooks/useTaskDraft";
import { samplingContextError } from "./components/simpleSamplingPolicy";
import { executionPayload } from "src/sections/common/EvalsTasks/TaskExecutionFields";
import {
  webhookErrors,
  webhookPayload,
} from "src/sections/common/EvalsTasks/task_webhook";
import {
  EVAL_TASK_DATASET_SOURCE_URL,
  parseDatasetSourceParams,
} from "./datasetSourceApi";

const DatasetSourceTaskValidationSchema = z
  .object({
    name: z.string().min(1, { message: "Name is required" }),
    sourceType: z.literal("dataset"),
    datasetId: z.string().min(1, { message: "Dataset is required" }),
  })
  .passthrough();

const buildTaskCreateResolver = () => {
  const traceResolver = zodResolver(NewTaskValidationSchema());
  const datasetResolver = zodResolver(DatasetSourceTaskValidationSchema);
  return (values, context, options) =>
    values?.sourceType === "dataset"
      ? datasetResolver(values, context, options)
      : traceResolver(values, context, options);
};

const TaskCreatePage = () => {
  const navigate = useNavigate();
  const { role } = useAuthContext();
  const canCreateTask =
    RolePermission.OBSERVABILITY[PERMISSIONS.ADD_TASKS_ALERTS][role];
  const [searchParams] = useSearchParams();
  const datasetSourceParams = parseDatasetSourceParams(searchParams);
  const isDatasetPrefill = datasetSourceParams.sourceType === "dataset";
  const preselectedProject = searchParams.get("project") || "";
  const preselectedFilters = (() => {
    try {
      const raw = searchParams.get("filters");
      return raw ? JSON.parse(raw) : null;
    } catch {
      return null;
    }
  })();
  const preselectedStartDate = searchParams.get("startDate") || null;
  const preselectedEndDate = searchParams.get("endDate") || null;
  // `returnTo` — path to go back to when the user cancels, clicks the
  // back arrow or creates the task (set by entrypoints like the dataset
  // toolbar's "New eval task" and the tracing "Add Evals" button).
  // Restricted to same-origin paths to avoid open-redirect risks.
  const returnTo = safeInAppPath(searchParams.get("returnTo"));
  const cancelDestination = returnTo || "/dashboard/tasks";

  // Draft persistence — `useTaskDraft` ensures the URL has a stable
  // `?draft=<uuid>` param and mirrors the form state to localStorage so
  // a reload (or accidental tab close) doesn't lose in-progress work.
  // `initialValues` is read synchronously on mount so useForm's
  // `defaultValues` can hydrate from it directly — no extra reset().
  const {
    initialValues: draftValues,
    save: saveDraft,
    clear: clearDraft,
  } = useTaskDraft();

  // Test runner — imperative handle from the live preview
  const previewRef = useRef(null);
  const [testState, setTestState] = useState({
    canTest: false,
    isTesting: false,
  });
  const handleTestStateChange = useCallback((next) => {
    setTestState(next);
  }, []);

  const baseDefaults = {
    name: "",
    sourceType: datasetSourceParams.sourceType,
    datasetId: datasetSourceParams.datasetId,
    datasetName: datasetSourceParams.datasetName,
    datasetVersionId: datasetSourceParams.datasetVersionId,
    rowIds: datasetSourceParams.rowIds,
    columnMapping: {},
    project: isDatasetPrefill ? "" : preselectedProject,
    rowType: "spans",
    filters: Array.isArray(preselectedFilters) ? preselectedFilters : [],
    spansLimit: 100000,
    samplingRate: 50,
    evalsDetails: [],
    startDate:
      preselectedStartDate || formatDate(sub(new Date(), { months: 12 })),
    endDate: preselectedEndDate || formatDate(endOfToday()),
    // The default range above is twelve months; a preselected one isn't ours.
    datePreset: preselectedStartDate || preselectedEndDate ? "Custom" : "12M",
    runType: "historical",
  };

  // A draft without a preset would inherit the 12M default from the spread
  // below, re-anchoring a hand-picked range. Add Evals still mints such drafts
  // for any window it can't label, so this is not only a legacy path.
  const draft =
    draftValues && !draftValues.datePreset
      ? {
          ...draftValues,
          datePreset: inferPresetForLegacy(
            draftValues.startDate,
            draftValues.endDate,
          ),
        }
      : draftValues || {};

  // Explicit dataset-source URL prefill must open in dataset mode with the
  // requested dataset/version/rowIds instead of falling back to an unrelated
  // live-trace draft.
  const urlDatasetOverrides = isDatasetPrefill
    ? {
        sourceType: "dataset",
        project: "",
        ...(datasetSourceParams.datasetId
          ? { datasetId: datasetSourceParams.datasetId }
          : {}),
        ...(datasetSourceParams.datasetName
          ? { datasetName: datasetSourceParams.datasetName }
          : {}),
        ...(datasetSourceParams.datasetVersionId
          ? { datasetVersionId: datasetSourceParams.datasetVersionId }
          : {}),
        ...(datasetSourceParams.rowIds
          ? { rowIds: datasetSourceParams.rowIds }
          : {}),
      }
    : {};

  const initialFormValues = {
    ...baseDefaults,
    ...draft,
    ...urlDatasetOverrides,
  };
  if (initialFormValues.sourceType === "dataset") {
    initialFormValues.project = "";
  }

  const { control, handleSubmit, getValues, setValue, watch } = useForm({
    // Spread saved draft values OVER the defaults so any new fields
    // we add later still get their defaults when an old draft loads, while
    // explicit dataset prefill params take precedence on entry.
    defaultValues: initialFormValues,
    resolver: buildTaskCreateResolver(),
  });

  // Persist every form change to localStorage (debounced inside the
  // hook so we don't write on every keystroke).
  useEffect(() => {
    const subscription = watch((values) => {
      saveDraft(values);
    });
    return () => subscription.unsubscribe();
  }, [watch, saveDraft]);

  const sourceType = useWatch({ control, name: "sourceType" }) || "trace";
  const project = useWatch({ control, name: "project" });
  const name = useWatch({ control, name: "name" });

  // Dataset mode hides the project control; clear any stale trace-mode project
  // whenever entering dataset mode so it is neither persisted nor submitted.
  useEffect(() => {
    if (sourceType === "dataset" && getValues("project")) {
      setValue("project", "", { shouldDirty: false });
    }
  }, [sourceType, getValues, setValue]);

  const creationUnconfirmed =
    "Creation unconfirmed. Check Tasks before creating another.";
  const { mutate: createTask, isPending } = useMutation({
    meta: { errorHandled: true },
    retry: false,
    mutationFn: ({ endpoint, payload }) => axios.post(endpoint, { ...payload }),
    onSuccess: (resp) => {
      const newTaskId = resp?.data?.result?.id || resp?.data?.result?.task_id;
      if (
        resp?.data?.status !== true ||
        typeof newTaskId !== "string" ||
        !isUUID(newTaskId)
      ) {
        enqueueSnackbar(creationUnconfirmed, { variant: "warning" });
        return;
      }
      // Only a readable success/id confirms saving. Keep the draft if the
      // response is lost or unreadable; repeating create is not deduplicated.
      clearDraft();
      const taskPath = `/dashboard/tasks/${newTaskId}`;
      if (!returnTo) {
        enqueueSnackbar("Task saved. Check its status on the task page.", {
          variant: "success",
        });
        navigate(taskPath);
        return;
      }
      // Opened from another page (e.g. a dataset): go back there and let
      // the toast lead to the new task instead of pulling the user away.
      enqueueSnackbar("Task saved. Check its status on the task page.", {
        variant: "success",
        action: (id) => (
          <Stack direction="row" alignItems="center" gap={0.5}>
            <Button
              size="small"
              color="primary"
              onClick={() => {
                closeSnackbar(id);
                navigate(taskPath);
              }}
            >
              View task
            </Button>
            <IconButton
              size="small"
              aria-label="Dismiss"
              onClick={() => closeSnackbar(id)}
              sx={{ p: 0.5, color: "text.secondary" }}
            >
              <Iconify width={16} icon="solar:close-linear" />
            </IconButton>
          </Stack>
        ),
      });
      navigate(returnTo);
    },
    onError: (err) => {
      enqueueSnackbar(getSafeActionErrorMessage(err, creationUnconfirmed), {
        variant: "error",
      });
    },
  });

  const onSubmit = (data) => {
    if (data.sourceType === "dataset") {
      const evalIds = (data.evalsDetails || [])
        .map((item) => item?.id || item?.eval_id || item?.evalTemplateId)
        .filter(Boolean);
      const datasetPayload = {
        name: data.name,
        dataset_id: data.datasetId,
        ...(data.datasetName ? { dataset_name: data.datasetName } : {}),
        ...(data.datasetVersionId
          ? { dataset_version_id: data.datasetVersionId }
          : {}),
        ...(Array.isArray(data.rowIds) && data.rowIds.length > 0
          ? { row_ids: data.rowIds }
          : {}),
        ...(data.columnMapping && Object.keys(data.columnMapping).length > 0
          ? { column_mapping: data.columnMapping }
          : {}),
        ...(evalIds.length > 0 ? { evals: evalIds } : {}),
        run_immediately: true,
      };
      createTask({
        endpoint: EVAL_TASK_DATASET_SOURCE_URL,
        payload: datasetPayload,
      });
      return;
    }

    const rawValues = getValues();
    const samplingError = samplingContextError(rawValues);
    if (samplingError) {
      enqueueSnackbar(samplingError, { variant: "error" });
      return;
    }
    const firstWebhookError = Object.values(webhookErrors(rawValues))[0];
    if (firstWebhookError) {
      enqueueSnackbar(firstWebhookError, { variant: "error" });
      return;
    }
    const {
      sourceType: _sourceType,
      datasetId: _datasetId,
      datasetName: _datasetName,
      datasetVersionId: _datasetVersionId,
      rowIds: _rowIds,
      columnMapping: _columnMapping,
      runType,
      rowType,
      spansLimit,
      samplingRate,
      samplingPolicy,
      evalsDetails,
      startDate,
      endDate,
      ...restData
    } = data;
    const payload = {
      ...restData,
      run_type: runType,
      row_type: rowType,
      ...(runType !== "continuous" && spansLimit
        ? { spans_limit: spansLimit }
        : {}),
      sampling_rate: samplingRate,
      ...(samplingPolicy ? { sampling_policy: samplingPolicy } : {}),
      evals_details: evalsDetails,
      start_date: startDate,
      end_date: endDate,
      ...executionPayload(rawValues),
      ...webhookPayload(rawValues),
    };
    createTask({
      endpoint: endpoints.project.createEvalTask(),
      payload,
    });
  };

  return (
    <>
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          height: "100%",
          minWidth: 0,
        }}
      >
        <TaskHeader
          mode="create"
          name={name || "Create Task"}
          backTo={cancelDestination}
        />

        <Box sx={{ flex: 1, minHeight: 0 }}>
          <TaskPanels
            leftPanel={
              <TaskConfigPanel
                mode="create"
                control={control}
                getValues={getValues}
                setValue={setValue}
                projectLocked={false}
              />
            }
            rightPanel={
              <TaskLivePreview
                ref={previewRef}
                control={control}
                projectId={sourceType === "dataset" ? "" : project}
                onTestStateChange={handleTestStateChange}
                waitForProjectKind
              />
            }
          />
        </Box>

        {/* Footer actions */}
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
          <Button
            variant="outlined"
            size="small"
            onClick={() => navigate(cancelDestination)}
          >
            Cancel
          </Button>
          <LoadingButton
            variant="outlined"
            size="small"
            loading={testState.isTesting}
            disabled={!testState.canTest || !canCreateTask}
            onClick={() => previewRef.current?.runTest()}
            startIcon={<Iconify icon="solar:play-circle-linear" width={13} />}
          >
            Test on this row
          </LoadingButton>
          <LoadingButton
            variant="contained"
            size="small"
            onClick={handleSubmit(onSubmit)}
            loading={isPending}
            disabled={!canCreateTask}
          >
            Create task
          </LoadingButton>
        </Box>
      </Box>
    </>
  );
};

export default TaskCreatePage;
