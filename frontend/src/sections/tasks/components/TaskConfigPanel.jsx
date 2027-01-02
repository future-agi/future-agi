import React, {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useState,
} from "react";
import { SegmentedTabs } from "src/components/tabs/tabs";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Chip,
  Divider,
  FormHelperText,
  IconButton,
  Link,
  Tab,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { useFieldArray, useFormState, useWatch } from "react-hook-form";
import axios, { endpoints } from "src/utils/axios";
import _ from "lodash";
import Iconify from "src/components/iconify";
import FormTextFieldV2 from "src/components/FormTextField/FormTextFieldV2";
import TaskProjectField from "./TaskProjectField";
import FilterErrorBoundary from "src/components/ComplexFilter/FilterErrorBoundary";
import {
  EvalPickerDrawer,
  serializeEvalConfig,
} from "src/sections/common/EvalPicker";
import { enqueueSnackbar } from "src/components/snackbar";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import TaskSchedulingSection from "./TaskSchedulingSection";
import TaskSamplingSection from "./task_sampling_section";
import TaskExecutionFields from "src/sections/common/EvalsTasks/TaskExecutionFields";
import TaskWebhookFields from "src/sections/common/EvalsTasks/TaskWebhookFields";
import { withoutFieldName } from "src/sections/common/EvalsTasks/task_execution";
import { useGetProjectDetails } from "src/api/project/project-detail";
import { PROJECT_SOURCE } from "src/utils/constants";
import { mappingChipLabel } from "src/sections/evals/utils/evalMappingPath";
import TaskFilterBar from "./TaskFilterBar";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import { nextTaskRowTypeForProject } from "../taskProjectKind";
import { useObserveProjects } from "../hooks/useObserveProjects";
import { scrollCueSx, useMoreBelow } from "./previewCounts";
import TaskSourceSelector from "./TaskSourceSelector";

const NO_OBSERVE_PROJECTS_MESSAGE =
  "No Observe projects yet: send your first trace to create one";
const NO_OBSERVE_PROJECTS_SENTENCE =
  "No Observe projects yet. Send your first trace to create one.";

const ROW_TYPE_OPTIONS = [
  { value: "spans", label: "Spans", icon: "solar:layers-outline" },
  { value: "traces", label: "Traces", icon: "solar:flow-outline" },
  { value: "sessions", label: "Sessions", icon: "solar:chat-line-outline" },
];

// The version a task's evaluator runs is its own field, `pinned_version`. One
// that sits only in the settings comes from an earlier release: no run reads
// it, so it is neither shown as the version that runs nor saved again.
const withoutVersionPick = (value) =>
  _.omit(value, ["version_pin", "pinned_version_id", "pinnedVersionId"]);

const settingsWithoutVersionPick = (config) => ({
  ...withoutVersionPick(config),
  ...(config.run_config && {
    run_config: withoutVersionPick(config.run_config),
  }),
});

// ── Section Header ──
const SectionHeader = ({ title, subtitle, action }) => (
  <Box
    sx={{
      display: "flex",
      justifyContent: "space-between",
      alignItems: "flex-start",
      mb: 1,
    }}
  >
    <Box>
      <Typography
        variant="subtitle2"
        fontWeight={600}
        component="h2"
        sx={{ fontSize: "11px" }}
      >
        {title}
      </Typography>
      {subtitle && (
        <Typography
          variant="caption"
          color="text.secondary"
          sx={{ fontSize: "11px", display: "block", mt: 0.25 }}
        >
          {subtitle}
        </Typography>
      )}
    </Box>
    {action}
  </Box>
);

SectionHeader.propTypes = {
  title: PropTypes.string.isRequired,
  subtitle: PropTypes.string,
  action: PropTypes.node,
};

// ── Output type label ──
const formatOutputType = (ot) => {
  if (!ot) return null;
  const v = String(ot).toLowerCase();
  if (v === "pass_fail" || v === "passfail") return "Pass / Fail";
  if (v === "scoring" || v === "score") return "Score";
  if (v === "choices" || v === "choice") return "Choice";
  return ot;
};

// ── Eval type meta — icon + label per eval type ──
const EVAL_TYPE_META = {
  llm: { icon: "solar:chat-square-code-linear", label: "LLM" },
  agent: { icon: "solar:atom-linear", label: "Agent" },
  code: { icon: "solar:code-square-linear", label: "Code" },
};

// The number of the version the runs use. A version named only in the settings
// is left out: no run reads it (see `withoutVersionPick`).
export const formatEvalVersionLabel = (evalItem) => {
  const raw =
    evalItem?.pinned_version_number ?? evalItem?.pinnedVersionNumber ?? null;
  if (raw === null || raw === undefined || raw === "") return null;
  if (typeof raw === "number") {
    return Number.isInteger(raw) && raw > 0 ? `V${raw}` : null;
  }
  const str = String(raw).trim();
  if (!str || str.toLowerCase() === "latest") return null;
  const match = str.match(/^v?([1-9]\d*)$/i);
  return match ? `V${match[1]}` : null;
};

// ── Configured Eval Card ──
export const ConfiguredEvalCard = ({ evalItem, onEdit, onRemove }) => {
  const name =
    evalItem?.name ||
    evalItem?.evalTemplate?.name ||
    evalItem?.evalTemplateName ||
    "Evaluation";
  const mappedKeys = evalItem?.mapping ? Object.keys(evalItem.mapping) : [];

  const evalType = (
    evalItem?.evalType ||
    evalItem?.evalTemplate?.evalType ||
    "llm"
  ).toLowerCase();
  const typeMeta = EVAL_TYPE_META[evalType] || EVAL_TYPE_META.llm;
  const isCode = evalType === "code";

  const model = evalItem?.model;
  const outputLabel = formatOutputType(
    evalItem?.outputType || evalItem?.evalTemplate?.outputType,
  );
  const codeLang =
    evalItem?.config?.language ||
    evalItem?.evalTemplate?.config?.language ||
    (isCode ? "Python" : null);

  const versionLabel = formatEvalVersionLabel(evalItem);
  const hasError = !evalItem?.id;

  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        p: 1.5,
        borderRadius: 1,
        border: "1px solid",
        borderColor: hasError ? "error.main" : "divider",
        bgcolor: "background.neutral",
        transition: "border-color 0.15s",
        "&:hover": { borderColor: hasError ? "error.main" : "primary.main" },
      }}
    >
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 0.75,
            flexWrap: "wrap",
          }}
        >
          <Iconify
            icon={typeMeta.icon}
            width={13}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          />
          <Typography
            variant="body2"
            fontWeight={500}
            noWrap
            sx={{ fontSize: "11px" }}
          >
            {name}
          </Typography>

          {/* Type-specific metadata — code shows language, llm/agent
              show model. Output type is always informative. */}
          {isCode && codeLang && (
            <Chip
              label={
                codeLang.charAt(0).toUpperCase() +
                codeLang.slice(1).toLowerCase()
              }
              size="small"
              sx={{
                bgcolor: "background.neutral",
                color: "text.secondary",
                "& .MuiChip-label": { px: 0.5 },
              }}
            />
          )}
          {!isCode && model && (
            <Chip
              label={model}
              size="small"
              sx={{
                bgcolor: "background.neutral",
                color: "text.secondary",
                "& .MuiChip-label": { px: 0.5 },
              }}
            />
          )}
          {versionLabel && (
            <Tooltip title="Runs use this saved version. Later edits to the evaluator don't change them.">
              <Chip
                label={`${versionLabel} · pinned`}
                size="small"
                data-testid="configured-eval-version"
                sx={{
                  bgcolor: "background.neutral",
                  color: "text.secondary",
                  "& .MuiChip-label": { px: 0.5 },
                }}
              />
            </Tooltip>
          )}
          {outputLabel && (
            <Chip
              label={outputLabel}
              size="small"
              variant="outlined"
              sx={{
                borderColor: "divider",
                color: "text.secondary",
                "& .MuiChip-label": { px: 0.5 },
              }}
            />
          )}
        </Box>
        {hasError && (
          <Typography
            variant="caption"
            sx={{
              display: "block",
              mt: 0.5,
              fontSize: "11px",
              color: "error.main",
            }}
          >
            Failed to save — remove and re-add this evaluation.
          </Typography>
        )}
        {mappedKeys.length > 0 && (
          <Box sx={{ display: "flex", gap: 0.5, mt: 0.75, flexWrap: "wrap" }}>
            {mappedKeys.slice(0, 4).map((key) => (
              <Chip
                key={key}
                label={mappingChipLabel(key, evalItem.mapping[key])}
                size="small"
                sx={{
                  bgcolor: "background.neutral",
                  color: "text.secondary",
                  fontFamily: "monospace",
                  "& .MuiChip-label": { px: 0.5 },
                }}
              />
            ))}
            {mappedKeys.length > 4 && (
              <Chip
                label={`+${mappedKeys.length - 4}`}
                size="small"
                sx={{
                  "& .MuiChip-label": { px: 0.5 },
                }}
              />
            )}
          </Box>
        )}
      </Box>
      <Box sx={{ display: "flex", alignItems: "center", gap: 0.25 }}>
        {onEdit && (
          <Tooltip title="Edit evaluation">
            <IconButton
              size="small"
              onClick={onEdit}
              sx={{ p: 0.25, color: "text.secondary" }}
            >
              <Iconify icon="solar:pen-2-linear" width={14} />
            </IconButton>
          </Tooltip>
        )}
        {onRemove && (
          <Tooltip title="Remove evaluation">
            <IconButton
              size="small"
              onClick={onRemove}
              sx={{ p: 0.25, color: "text.secondary" }}
            >
              <Iconify icon="solar:close-linear" width={14} />
            </IconButton>
          </Tooltip>
        )}
      </Box>
    </Box>
  );
};

ConfiguredEvalCard.propTypes = {
  evalItem: PropTypes.object.isRequired,
  onEdit: PropTypes.func,
  onRemove: PropTypes.func,
};

// ── Main Panel ──
const TaskConfigPanel = ({
  mode,
  control,
  setValue,
  getValues,
  projectLocked = false,
  initialProjectName = null,
  // Room under the last control: the footer's height plus 16 px, measured by
  // the page that owns the footer.
  bottomInset = 80,
  addEvaluationButtonRef,
  // Show the saved task without edit controls (dataset-source tasks: the
  // trace edit/save path cannot change them).
  readOnly = false,
}) => {
  const [evalPickerOpen, setEvalPickerOpen] = useState(false);
  // The form can open scrolled mid-page (restored scroll, focus); start at top.
  const {
    ref: scrollRef,
    moreBelow,
    measure: measureMoreBelow,
  } = useMoreBelow();
  useLayoutEffect(() => {
    if (scrollRef.current) scrollRef.current.scrollTop = 0;
    measureMoreBelow();
  }, [scrollRef, measureMoreBelow]);
  // The eval currently being edited, null means "add mode". Not its index: the
  // list may change on the server while the drawer is open.
  const [editing, setEditing] = useState(null);
  const { errors } = useFormState({ control });

  const project = useWatch({ control, name: "project" });
  const sourceType = useWatch({ control, name: "sourceType" }) || "trace";
  const datasetId = useWatch({ control, name: "datasetId" }) || "";
  const datasetName = useWatch({ control, name: "datasetName" }) || "";
  const datasetVersionId =
    useWatch({ control, name: "datasetVersionId" }) || "";
  const rowIds = useWatch({ control, name: "rowIds" }) || null;
  const columnMapping = useWatch({ control, name: "columnMapping" }) || {};
  const isDatasetSource = sourceType === "dataset";
  const rowType = useWatch({ control, name: "rowType" }) || "spans";
  // One word for what the task runs on, the same in every section.
  const rowNoun = isDatasetSource
    ? "dataset rows"
    : rowType === "sessions"
      ? "sessions"
      : rowType === "traces"
        ? "traces"
        : rowType === "voiceCalls"
          ? "voice calls"
          : "spans";
  const taskFilters = useWatch({ control, name: "filters" });
  const startDate = useWatch({ control, name: "startDate" });
  const endDate = useWatch({ control, name: "endDate" });
  const isProjectSelected = !!project;
  const isSourceReady = isDatasetSource ? !!datasetId : isProjectSelected;
  // row_type is immutable after task creation — the dispatcher, the
  // target_type on every EvalLogger row, and the dedup index are all
  // wired off it. The BE rejects row_type on PATCH; the FE matches by
  // locking the picker in edit mode so the user can't try.
  const rowTypeLocked = mode === "edit";

  // Fetch project details to detect voice projects (simulator source)
  const { data: projectDetails, isSuccess: projectDetailsResolved } =
    useGetProjectDetails(project, isProjectSelected);
  const isVoiceProject = projectDetails?.source === PROJECT_SOURCE.SIMULATOR;

  // Auto-set rowType to voiceCalls when voice project is detected,
  // default to "spans" otherwise.
  useEffect(() => {
    // A pending project-detail query is not evidence that the project is
    // non-voice. Treating undefined as non-voice caused voice -> spans ->
    // voice transitions, aborting two list reads before Live Preview could
    // issue the one correct request. Existing tasks also have an immutable
    // row type and must never be rewritten by this project-kind helper.
    const nextRowType = nextTaskRowTypeForProject({
      isProjectSelected,
      projectDetailsResolved,
      projectSource: projectDetails?.source,
      rowType,
      rowTypeLocked,
    });
    if (nextRowType) setValue("rowType", nextRowType);
  }, [
    isProjectSelected,
    projectDetails?.source,
    projectDetailsResolved,
    rowType,
    rowTypeLocked,
    setValue,
  ]);

  const {
    fields: configuredEvals,
    append: addEval,
    remove: removeEval,
    replace: replaceEvals,
    update: updateEval,
  } = useFieldArray({
    name: "evalsDetails",
    control,
    // Use a non-conflicting keyName so react-hook-form does not overwrite
    // the `id` field (which holds the real CustomEvalConfig UUID from the API).
    keyName: "_fieldId",
  });

  const [pendingProject, setPendingProject] = useState(null);

  // A run condition reads a task of the old project, and the webhook's rule one
  // of the evaluations removed with it.
  const clearProjectSettings = useCallback(() => {
    ["task_id", "eval_config_id", "operator", "value"].forEach((key) =>
      setValue(`run_condition.${key}`, ""),
    );
    setValue("webhook_condition.eval_config_id", "");
  }, [setValue]);

  const hasTaskFilters = (taskFilters?.length ?? 0) > 0;

  const handleProjectFieldChange = useCallback(
    (newVal) => {
      if (!newVal || newVal === project) return;
      if (configuredEvals.length === 0 && !hasTaskFilters) {
        clearProjectSettings();
        return;
      }
      setPendingProject(project);
    },
    [project, configuredEvals.length, hasTaskFilters, clearProjectSettings],
  );

  const handleConfirmProjectChange = useCallback(() => {
    replaceEvals([]);
    setValue("filters", [], { shouldDirty: true });
    clearProjectSettings();
    setPendingProject(null);
  }, [replaceEvals, setValue, clearProjectSettings]);

  const handleCancelProjectChange = useCallback(() => {
    setValue("project", pendingProject, {
      shouldDirty: false,
      shouldValidate: false,
    });
    setPendingProject(null);
  }, [pendingProject, setValue]);

  const evalsDetailsErrorMessage = _.get(errors, "evalsDetails")?.message || "";

  // Projects list — only fetch in create mode (not locked)
  const { projectsList, noObserveProjects } = useObserveProjects({
    enabled: !projectLocked,
  });

  const handleEvalAdded = useCallback(
    async (evalConfig) => {
      const tplId = evalConfig.templateId || evalConfig.template_id;

      // When editing, editing.id is always the CustomEvalConfig id
      // (set from POST response on first add, or from the API on task load)
      const customEvalConfigId = editing?.id;

      const serialized = serializeEvalConfig(evalConfig);

      const corePayload = {
        eval_template: tplId,
        name: evalConfig.name,
        model: evalConfig.model || null,
        mapping: serialized.mapping,
        config: {
          ...settingsWithoutVersionPick(serialized.config),
          mapping: serialized.mapping,
        },
        error_localizer: !!evalConfig.errorLocalizerEnabled,
        // Null runs the evaluator's default version.
        pinned_version: evalConfig.pinned_version_id ?? null,
      };
      // What the card and the next edit read, as the task detail returns it.
      const savedVersion = {
        pinned_version: corePayload.pinned_version,
        pinned_version_number: corePayload.pinned_version
          ? evalConfig.versionPin?.replace(/^v/, "") || null
          : null,
      };

      let finalEval = { ...evalConfig, template_id: tplId };
      try {
        if (customEvalConfigId && mode === "edit") {
          finalEval = {
            ...evalConfig,
            id: customEvalConfigId,
            template_id: tplId,
            templateId: tplId,
            config: {
              ...(evalConfig.config || {}),
              ...corePayload.config,
            },
            mapping: serialized.mapping,
            ...savedVersion,
            pendingUpdate: corePayload,
          };
        } else if (customEvalConfigId) {
          const { data: resp } = await axios.patch(
            endpoints.project.updateEvalTaskConfig(customEvalConfigId),
            corePayload,
          );
          finalEval = {
            ...evalConfig,
            id: resp?.result?.id ?? customEvalConfigId,
            template_id: tplId,
            templateId: tplId,
            config: {
              ...(evalConfig.config || {}),
              ...corePayload.config,
            },
            mapping: serialized.mapping,
            ...savedVersion,
          };
        } else {
          const { data: resp } = await axios.post(
            endpoints.project.createEvalTaskConfig(),
            {
              ...(isDatasetSource ? { source_type: "dataset" } : { project }),
              ...corePayload,
            },
          );
          finalEval = {
            ...evalConfig,
            id: resp?.result?.id,
            name: resp?.result?.name ?? evalConfig.name,
            template_id: tplId,
            templateId: tplId,
            config: {
              ...(evalConfig.config || {}),
              ...corePayload.config,
            },
            mapping: serialized.mapping,
            ...savedVersion,
          };
        }
      } catch (error) {
        enqueueSnackbar(
          withoutFieldName(
            getSafeActionErrorMessage(
              error,
              "Evaluation could not be saved. Please retry.",
            ),
          ),
          { variant: "error" },
        );
        throw error;
      }

      const index = configuredEvals.findIndex(({ id, _fieldId }) =>
        editing?.id ? id === editing.id : _fieldId === editing?._fieldId,
      );
      if (index >= 0) {
        updateEval(index, finalEval);
      } else {
        addEval(finalEval);
      }
      setEditing(null);
    },
    [
      mode,
      project,
      isDatasetSource,
      addEval,
      updateEval,
      editing,
      configuredEvals,
    ],
  );

  const handleEditEval = useCallback((evalItem) => {
    setEditing(evalItem);
    setEvalPickerOpen(true);
  }, []);

  const handleClosePicker = useCallback(() => {
    setEvalPickerOpen(false);
    setEditing(null);
  }, []);

  const handleAddEval = useCallback(() => {
    setEditing(null);
    setEvalPickerOpen(true);
  }, []);

  // The eval currently being edited (passed to picker as initialEval so
  // it jumps directly to the config step).
  //
  // IMPORTANT: EvalPickerConfigFull reads `evalData?.id` as the eval
  // *template* id (it passes it into useEvalDetail). When the eval was
  // originally added, we overwrote `.id` with the custom_eval_config id
  // returned by POST /custom-eval-config/. We need to alias
  // `.templateId` back into `.id` here so the picker loads the correct
  // template. We keep the custom_eval_config id on a separate field in
  // case we need to reference it later.
  const editingEval = useMemo(() => {
    if (!editing) return null;
    const stored = editing;
    // API response uses `eval_template` for the template FK;
    // locally-added evals use `templateId` / `template_id`.
    const tplId =
      stored.templateId || stored.template_id || stored.eval_template;

    const savedErrorLocalizer =
      stored.error_localizer_enabled ?? stored.error_localizer;
    const existingRunConfig = withoutVersionPick(
      stored.run_config || stored.config?.run_config,
    );
    return {
      ...withoutVersionPick(stored),
      ...(stored.config && {
        config: settingsWithoutVersionPick(stored.config),
      }),
      // Always handed over: null is the choice "default version".
      pinned_version_id: stored.pinned_version ?? null,
      id: tplId,
      template_id: tplId,
      templateId: tplId,
      // `stored.id` is always the CustomEvalConfig id (from POST response or API load)
      customEvalConfigId: stored.customEvalConfigId || stored.id,
      run_config: {
        ...existingRunConfig,
        ...(stored.model && { model: stored.model }),
        ...(savedErrorLocalizer !== undefined && {
          error_localizer_enabled: savedErrorLocalizer,
        }),
      },
    };
  }, [editing]);
  const resolvedProjectName =
    initialProjectName ||
    projectsList?.find((p) => p.id === project)?.name ||
    project;

  return (
    <>
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          height: "100%",
          minHeight: 0,
        }}
      >
        <Box
          ref={scrollRef}
          onScroll={measureMoreBelow}
          data-testid="task-settings-scroll"
          sx={{
            flex: 1,
            minHeight: 0,
            minWidth: 0,
            overflow: "auto",
            scrollPaddingBottom: "48px",
            // Room under the last control so the footer never cuts it.
            pb: `${bottomInset}px`,
            boxSizing: "border-box",
          }}
        >
          <Box
            sx={{
              display: "flex",
              flexDirection: "column",
              gap: 2.5,
              pt: 2.5,
              px: 2.5,
              minWidth: 0,
            }}
          >
            {/* ── Basic Info ── */}
            <Box>
              <SectionHeader
                title="Basic info"
                subtitle="Name and target project for this task"
              />
              <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
                <FormTextFieldV2
                  control={control}
                  fieldName="name"
                  size="small"
                  label="Task name"
                  variant="outlined"
                  fullWidth
                  placeholder="Enter task name"
                  required
                  disabled={mode === "edit"}
                />

                {(mode === "create" || isDatasetSource) && (
                  <TaskSourceSelector
                    sourceType={sourceType}
                    onSourceTypeChange={(next) => {
                      setValue("sourceType", next, { shouldDirty: true });
                      if (next === "dataset") {
                        setValue("project", "", { shouldDirty: true });
                      }
                    }}
                    datasetId={datasetId}
                    datasetName={datasetName}
                    datasetVersionId={datasetVersionId}
                    rowIds={rowIds}
                    columnMapping={columnMapping}
                    onDatasetChange={(ds) => {
                      setValue("datasetId", ds?.id || "", {
                        shouldDirty: true,
                      });
                      setValue("datasetName", ds?.name || "", {
                        shouldDirty: true,
                      });
                    }}
                    onDatasetVersionChange={(ver) =>
                      setValue("datasetVersionId", ver, { shouldDirty: true })
                    }
                    onClearRowIds={() =>
                      setValue("rowIds", null, { shouldDirty: true })
                    }
                    onColumnMappingChange={(mapping) =>
                      setValue("columnMapping", mapping, { shouldDirty: true })
                    }
                    locked={mode === "edit"}
                  />
                )}

                {!isDatasetSource &&
                  (projectLocked ? (
                    <TextField
                      size="small"
                      label="Project"
                      variant="outlined"
                      fullWidth
                      value={resolvedProjectName || ""}
                      disabled
                      InputLabelProps={{ shrink: true }}
                      helperText="Project cannot be changed after creation"
                    />
                  ) : (
                    <>
                      <TaskProjectField
                        control={control}
                        options={
                          projectsList?.map((p) => ({
                            label: p.name,
                            value: p.id,
                          })) || []
                        }
                        onChange={handleProjectFieldChange}
                        disabled={noObserveProjects}
                        disabledReason="No projects yet"
                        noOptionsText={
                          noObserveProjects
                            ? NO_OBSERVE_PROJECTS_MESSAGE
                            : "No projects available"
                        }
                      />
                      {/* The dropdown's empty item is disabled and cannot hold a
                      link, so the way forward sits under the field. */}
                      {noObserveProjects && (
                        <Typography variant="body2" color="text.secondary">
                          {NO_OBSERVE_PROJECTS_SENTENCE}{" "}
                          <Link
                            component={RouterLink}
                            href={paths.dashboard.observe}
                            underline="hover"
                            sx={{ fontSize: "inherit" }}
                          >
                            Set up Observe
                          </Link>
                        </Typography>
                      )}
                    </>
                  ))}

                {/* Target type tabs — hidden for voice projects and dataset source */}
                {!isDatasetSource && isProjectSelected && !isVoiceProject && (
                  <Box>
                    <Typography
                      variant="caption"
                      color="text.secondary"
                      sx={{ fontSize: "11px", display: "block", mb: 0.75 }}
                    >
                      Run evaluations on
                    </Typography>
                    <SegmentedTabs
                      value={rowType}
                      onChange={(_, v) => {
                        if (rowTypeLocked) return;
                        setValue("rowType", v);
                      }}
                      sx={{ width: "fit-content" }}
                    >
                      {ROW_TYPE_OPTIONS.map((t) => (
                        <Tab
                          key={t.value}
                          value={t.value}
                          disabled={rowTypeLocked && rowType !== t.value}
                          label={
                            <Box
                              sx={{
                                display: "flex",
                                alignItems: "center",
                                gap: 0.5,
                              }}
                            >
                              <Iconify icon={t.icon} width={13} />
                              {t.label}
                            </Box>
                          }
                        />
                      ))}
                    </SegmentedTabs>
                  </Box>
                )}
              </Box>
            </Box>

            <Divider />

            {!isSourceReady && (isDatasetSource || !noObserveProjects) && (
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{ fontSize: "11px", display: "block", fontStyle: "italic" }}
              >
                {isDatasetSource
                  ? "Select a dataset to configure evaluations."
                  : "Select a project to configure filters, scheduling, and evaluations."}
              </Typography>
            )}

            {/* Controls are disabled until a source is selected; keep the instruction readable. */}
            <Box
              component="fieldset"
              disabled={!isSourceReady}
              sx={{
                m: 0,
                p: 0,
                border: 0,
                minWidth: 0,
                display: "flex",
                flexDirection: "column",
                gap: 2.5,
                // Keep instructions and validation readable even before selection.
                pointerEvents: isSourceReady ? "auto" : "none",
              }}
            >
              {/* ── Evaluations ── */}
              <Box>
                <SectionHeader
                  title="Evaluations"
                  subtitle={
                    isSourceReady
                      ? `Configure which evals run against matching ${rowNoun}`
                      : isDatasetSource
                        ? "Select a dataset to add evaluations"
                        : noObserveProjects
                          ? "Evaluations need an Observe project"
                          : "Select a project to add evaluations"
                  }
                  action={
                    readOnly ? null : (
                      <Button
                        variant="outlined"
                        size="small"
                        disabled={!isSourceReady}
                        ref={addEvaluationButtonRef}
                        onClick={handleAddEval}
                        startIcon={
                          <Iconify icon="solar:add-linear" width={13} />
                        }
                      >
                        Add evaluation
                      </Button>
                    )
                  }
                />

                {configuredEvals.length > 0 ? (
                  <Box
                    sx={{ display: "flex", flexDirection: "column", gap: 1 }}
                  >
                    {configuredEvals.map((evalItem, index) => (
                      <ConfiguredEvalCard
                        key={evalItem.id || index}
                        evalItem={evalItem}
                        onEdit={
                          readOnly ? undefined : () => handleEditEval(evalItem)
                        }
                        onRemove={
                          readOnly ? undefined : () => removeEval(index)
                        }
                      />
                    ))}
                  </Box>
                ) : (
                  <Box
                    sx={{
                      p: 3,
                      textAlign: "center",
                      borderRadius: 1,
                      border: "1px dashed",
                      borderColor: "divider",
                    }}
                  >
                    <Typography
                      variant="body2"
                      color="text.disabled"
                      sx={{ fontSize: "11px" }}
                    >
                      No evaluations added yet
                    </Typography>
                  </Box>
                )}

                {evalsDetailsErrorMessage && (
                  <FormHelperText error sx={{ pl: 1, mt: 0.5 }}>
                    {evalsDetailsErrorMessage}
                  </FormHelperText>
                )}
              </Box>

              {!isDatasetSource && (
                <>
                  <Divider />

                  {/* ── Filters ── */}
                  <Box>
                    <SectionHeader
                      title="Filters"
                      subtitle={`Narrow down which ${rowNoun} this task runs on`}
                    />
                    <FilterErrorBoundary>
                      <TaskFilterBar
                        control={control}
                        setValue={setValue}
                        projectId={project}
                        isSimulator={isVoiceProject}
                        rowType={rowType}
                      />
                    </FilterErrorBoundary>
                  </Box>

                  <Divider />

                  {/* ── Scheduling ── */}
                  <Box>
                    <SectionHeader
                      title="When to run"
                      subtitle="Execution timing is separate from data selection"
                    />
                    <TaskSchedulingSection
                      control={control}
                      isEdit={mode === "edit"}
                    />
                  </Box>
                  <Divider />
                  <Box>
                    <SectionHeader title="Data to evaluate" />
                    <TaskSamplingSection
                      control={control}
                      getValues={getValues}
                    />
                  </Box>
                  <Divider />
                  <TaskExecutionFields control={control} />
                  <TaskWebhookFields control={control} />
                </>
              )}
            </Box>
          </Box>
        </Box>
        {moreBelow && (
          <Typography
            aria-hidden="true"
            data-testid="task-settings-scroll-cue"
            variant="caption"
            color="text.secondary"
            sx={scrollCueSx}
          >
            More settings below
          </Typography>
        )}
      </Box>

      <EvalPickerDrawer
        open={evalPickerOpen}
        onClose={handleClosePicker}
        source="task"
        sourceId={project}
        sourceRowType={rowType}
        onEvalAdded={handleEvalAdded}
        existingEvals={configuredEvals}
        initialEval={editingEval}
        sourceFilters={taskFilters}
        onFiltersChange={(f) =>
          setValue("filters", f || [], { shouldDirty: true })
        }
        sourceTimeWindow={{ startDate, endDate }}
        hasEarlierResults={mode === "edit"}
      />

      <ModalWrapper
        open={!!pendingProject}
        onClose={handleCancelProjectChange}
        onCancelBtn={handleCancelProjectChange}
        onSubmit={handleConfirmProjectChange}
        title="Switch project?"
        subTitle="Switching the project will remove the evaluations and filters you've added to this task."
        actionBtnTitle="Confirm"
        cancelBtnTitle="Cancel"
        isValid
      />
    </>
  );
};

TaskConfigPanel.propTypes = {
  mode: PropTypes.oneOf(["create", "edit"]).isRequired,
  control: PropTypes.object.isRequired,
  setValue: PropTypes.func.isRequired,
  getValues: PropTypes.func.isRequired,
  projectLocked: PropTypes.bool,
  initialProjectName: PropTypes.string,
  bottomInset: PropTypes.number,
  addEvaluationButtonRef: PropTypes.object,
  readOnly: PropTypes.bool,
};

export default TaskConfigPanel;
