import {
  Box,
  Typography,
  Button,
  IconButton,
  useTheme,
  Collapse,
} from "@mui/material";
import SideDrawer from "src/components/side-drawer";
import { Icon } from "@iconify/react";
import PropTypes from "prop-types";
import React, {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import SvgColor from "../../../components/svg-color";
import { LoadingButton } from "@mui/lab";
import EvaluationsSelectionGrid from "./EvaluationsSelectionGrid";
import { useEvalsList, getUserEvalListKey } from "./getEvalsList";
import SavedEvalsList from "./SavedEvalsList";
import ApplyEvalGroupButton from "src/sections/common/EvalHandoffs/ApplyEvalGroupDialog";
import usePendingEvalSelections from "./usePendingEvalSelections";
import SavedEvalsSkeleton from "./SavedEvalsSkeleton";
import EmptyState from "src/sections/common/ux/EmptyState";
import DeleteEval from "./DeleteEval";
import RunEvals from "./RunEvals";
import CustomEvalsForm from "./CustomEvalsForm";
import { ConfirmDialog } from "../../../components/custom-dialog";
import EvaluationMappingForm from "./EvaluationMappingForm";
import EvaluationProvider from "./context/EvaluationProvider";
import { postEditShowingAnswer } from "./editAnswer";
import {
  EvaluationContext,
  useEvaluationContext,
} from "./context/EvaluationContext";
import axios, { endpoints } from "src/utils/axios";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import { enqueueSnackbar } from "notistack";
import {
  inDrawer,
  notifyApplyError,
  notifyRefused,
} from "src/sections/common/EvalHandoffs/applyGroupModel";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useParams } from "react-router";
import CreateEvaluationGroupDrawer from "./CreateEvaluationGroupDrawer";
import { useSearchParams } from "react-router-dom";
import { resetEvalStore } from "src/sections/evals/store/useEvalStore";
import juryBindingPayload from "src/sections/evals/jury/juryBindingPayload";
import { EvalPickerDrawer } from "src/sections/common/EvalPicker";
import { buildBindingSavePayload } from "src/sections/common/EvalPicker/bindingSavePayload";
import { getDecisionRunConfigOverrides } from "src/sections/common/EvalPicker/serializeEvalConfig";
import { readInstanceDescription } from "src/sections/develop-detail/Common/EvaluationConfigure/instanceDescription";
import { useRunEvaluationStore } from "src/sections/develop-detail/states";
import { useRescore } from "src/sections/common/Runs/useRescore";
import { joinAnd } from "src/sections/common/Runs/rescoreWords";
import { useWorkbenchEvaluationContext } from "src/sections/workbench/createPrompt/Evaluation/context/WorkbenchEvaluationContext";
import { rightDrawerLayer } from "src/utils/drawerLayer";

const EvaluationDrawerChild = ({
  onClose,
  experimentList,
  listStatus,
  listTitleId,
  listStatusId,
  listCloseRef,
  openDrawer,
  allColumns,
  refreshGrid,
  listComponent,
  setFormIsDirty,
  existingEvals = [],
  requiredColumnIds = "",
  onColumnSearchChange,
  columnInventoryControls,
  allowRescore = true,
  editDatasetId,
}) => {
  const theme = useTheme();
  const { experimentId } = useParams();
  const queryClient = useQueryClient();
  // Safe outside WorkbenchEvaluationProvider — context default returns { versions: [] }
  const { versions: workbenchVersions } = useWorkbenchEvaluationContext();

  const {
    module,
    visibleSection,
    setVisibleSection,
    isDirty,
    setIsDirty,
    actionButtonConfig,
    setCurrentTab,
    setSelectedGroup,
    registerOpenEditForSavedEval,
  } = useEvaluationContext();
  const { id } = actionButtonConfig;
  const [openDeleteEval, setOpenDeleteEval] = useState(null);
  const [selectedEvals] = useState([]);
  const [confirmRunEvaluationsOpen, setConfirmRunEvaluationsOpen] =
    useState(false);
  const [evalPickerOpen, setEvalPickerOpen] = useState(false);
  const { autoSelectRequests, requestAutoSelect, acknowledgeAutoSelect } =
    usePendingEvalSelections();
  // When editing an existing eval, pre-select it so the picker opens at config step
  const [editingEval, setEditingEval] = useState(null);

  // Route a saved-eval row into the EvalPicker in edit mode. Shared between
  // the saved-eval list "Edit" button and the column-menu "Edit Eval" entry.
  //
  // `name` is deliberately the saved user-eval *instance* name (not the
  // template name) so the edit form pre-fills the instance's current name —
  // users can then rename the binding. EvalPickerConfigFull's isEditMode
  // branch reads this via evalData.name.
  const openEditForSavedEval = useCallback(
    (evalItem) => {
      const tplId = evalItem.templateId || evalItem.template_id;
      if (!tplId) {
        enqueueSnackbar("Cannot edit: template ID not found. Try refreshing.", {
          variant: "warning",
        });
        return;
      }
      setEditingEval({
        ...evalItem,
        // id is what EvalPickerConfigFull passes to useEvalDetail(templateId)
        id: tplId,
        name: evalItem.name,
        evalType: evalItem.eval_type,
        // Pre-populate the config screen so it renders before the detail
        // API responds. Read run_config from the stored config blob (where
        // the backend persists it) and fall back to a top-level run_config
        // field for callers that pre-shape evalItem differently.
        config: {
          required_keys: evalItem.eval_required_keys || [],
          ...(evalItem.config?.run_config || evalItem.run_config || {}),
          // Multi-turn LLM evals persist the full message chain on the
          // template config, not under run_config — forward it so the
          // picker pre-populates with every turn (not just System) before
          // the detail API response merges the canonical value in.
          ...(evalItem.config?.messages
            ? { messages: evalItem.config.messages }
            : {}),
          // Map the UserEvalMetric.error_localizer BooleanField to the key
          // EvalPickerConfigFull expects so the toggle shows the saved state.
          ...(evalItem.error_localizer !== undefined
            ? { error_localizer_enabled: evalItem.error_localizer }
            : {}),
        },
        // Keep the persisted JSON separate from the display-only config and
        // run_config views so an untouched control cannot erase an override.
        storedBinding: {
          template_id: tplId,
          name: evalItem.name,
          model: evalItem.model,
          pinned_version_id:
            evalItem.pinned_version_id ?? evalItem.pinnedVersionId ?? null,
          error_localizer: evalItem.error_localizer ?? false,
          config: {
            ...(evalItem.config || {}),
            mapping: evalItem.mapping ?? evalItem.config?.mapping ?? {},
          },
          ...(evalItem.composite_weight_overrides !== undefined
            ? {
                composite_weight_overrides: evalItem.composite_weight_overrides,
              }
            : {}),
        },
        run_config: evalItem.config?.run_config ?? evalItem.run_config ?? {},
        bindingConfig: evalItem.config?.config || {},
        params: evalItem.config?.params ?? evalItem.params,
        mapping: evalItem.mapping ?? evalItem.config?.mapping ?? {},
        outputType: evalItem.output_type,
        // Existing UserEvalMetric id — handleAdd routes via editEval
        // endpoint instead of addEval to avoid duplicate bindings.
        // The column-menu path matches via user_eval_id/userEvalId, so
        // evalItem.id may not be the user-eval id — normalize here.
        userEvalId: evalItem.user_eval_id ?? evalItem.userEvalId ?? evalItem.id,
        instance_description: readInstanceDescription(evalItem),
        pinned_version_id:
          evalItem.pinned_version_id ?? evalItem.pinnedVersionId ?? null,
      });
      setEvalPickerOpen(true);
    },
    [enqueueSnackbar],
  );

  // Share the edit handler with nested list components (e.g. Optimization's
  // AddedEvaluations uses its own SavedEvalsList render path and needs the
  // same edit entry point.)
  useEffect(() => {
    registerOpenEditForSavedEval?.(openEditForSavedEval);
    return () => registerOpenEditForSavedEval?.(null);
  }, [openEditForSavedEval, registerOpenEditForSavedEval]);

  // Intercept: when visibleSection becomes "config", open the new EvalPickerDrawer instead
  useEffect(() => {
    if (visibleSection === "config") {
      setEditingEval(null); // Clear any stale edit state — this opens at the list step
      setEvalPickerOpen(true);
      setVisibleSection("list");
    }
  }, [visibleSection, setVisibleSection]);

  const { data, isLoading, isError, refetch } = useEvalsList(
    id,
    {
      eval_type: "user",
    },
    module,
    experimentId,
  );

  useEffect(() => {
    setFormIsDirty(isDirty);
  }, [isDirty]);
  useEffect(() => {
    if (experimentList && !openDrawer) setIsDirty(false);
  }, [experimentList, openDrawer, setIsDirty]);

  const SavedEvals = data?.evals;

  // When "Edit Eval" is invoked from the data-grid column menu, the column's
  // sourceId is dropped into pendingEditEvalId. Once the saved-evals list
  // loads, locate the matching user eval and route it through the same
  // edit flow as the saved-evals list row action.
  const pendingEditEvalId = useRunEvaluationStore((s) => s.pendingEditEvalId);
  const clearPendingEditEval = useRunEvaluationStore(
    (s) => s.clearPendingEditEval,
  );
  useEffect(() => {
    if (!pendingEditEvalId || !SavedEvals?.length) return;
    // The column-menu "Edit Eval" signal is global (Zustand). Multiple
    // EvaluationDrawer instances (dataset, run-optimization, experiment,
    // etc.) can be mounted simultaneously under the same page and would
    // otherwise race to handle it. The column menu lives on the dataset
    // grid, so the signal is always meant for the dataset drawer.
    // Treat an empty/unset module as "dataset".
    const effectiveModule = module || "dataset";
    if (effectiveModule !== "dataset") return;
    const match = SavedEvals.find(
      (e) =>
        e.id === pendingEditEvalId ||
        e.user_eval_id === pendingEditEvalId ||
        e.userEvalId === pendingEditEvalId,
    );
    if (match) {
      openEditForSavedEval(match);
      clearPendingEditEval();
    }
  }, [
    module,
    pendingEditEvalId,
    SavedEvals,
    openEditForSavedEval,
    clearPendingEditEval,
  ]);

  const _id = useMemo(() => {
    switch (module) {
      case "experiment":
        return experimentId;
      default:
        return id;
    }
  }, [module, id, experimentId]);

  useEffect(() => {
    return () => {
      resetEvalStore();
      setCurrentTab("evals");
      setSelectedGroup(null);
      setVisibleSection("list");
    };
  }, [setCurrentTab, setSelectedGroup, setVisibleSection]);

  // After any eval action (add/run/stop/edit/delete) we need to re-fetch the
  // queries that render eval state. Mirrors ManageExperimentEvalsDrawer's
  // invalidateEvalCaches so the shared drawer and the experiment-specific
  // drawer stay in sync.
  const invalidateEvalCaches = useCallback(() => {
    queryClient.invalidateQueries({
      queryKey: getUserEvalListKey(module, id),
    });
    if (module === "experiment" && experimentId) {
      queryClient.invalidateQueries({
        queryKey: ["experiment", experimentId],
      });
      queryClient.invalidateQueries({ queryKey: ["experiment-list"] });
      queryClient.invalidateQueries({
        queryKey: ["experiment", "user-eval-list"],
      });
      queryClient.invalidateQueries({
        queryKey: ["develop", "user-eval-list"],
      });
      queryClient.invalidateQueries({
        queryKey: ["develop", "previously_configured-eval-list"],
      });
      queryClient.invalidateQueries({
        queryKey: ["optimize-develop-column-info"],
      });
    }
  }, [queryClient, module, id, experimentId]);

  // W1-2: on an experiment, Run, Run all and Update score the stored
  // outputs again as new runs: the one re-score door (a confirm with the
  // judge's cost, one request carrying every eval, a toast that opens the
  // new run and the rows that changed).
  const isExperiment = module === "experiment" && Boolean(experimentId);
  // The classic host restores the old run/group actions, not W1-2.
  const rescoreShown = isExperiment && allowRescore;
  const rescore = useRescore({
    datasetId: id,
    onDone: () => {
      invalidateEvalCaches();
      refreshGrid?.(null, true);
    },
  });
  const rescoreEvals = (list) =>
    rescore.request({
      posts: [
        {
          url: endpoints.develop.eval.runEvals(id),
          body: {
            user_eval_ids: list.map((e) => e.id),
            experiment_id: experimentId,
          },
        },
      ],
      evalNames: list.map((e) => e.name),
      experimentId,
      // Nothing is sent before Confirm. For an experiment,
      // start_evals_process hands the evals to rerun-cells without dry_run,
      // so a "count" would start a real rerun and never answer a plan.
      // Update and Add & Run below do the same (edit_and_run_user_eval
      // ignores dry_run; add-eval refuses it).
      estimate: false,
    });

  // Run, and on an experiment Run all or Run selected where the re-score door
  // is not shown: one request carrying every evaluation in the list. On an
  // experiment the first request starts a rerun and marks the experiment
  // running, and the server refuses any request that comes while it runs, so a
  // request per evaluation would have every one after the first refused. Other
  // hosts still run each evaluation of Run all on its own.
  const runEvaluations = async (list) => {
    try {
      const runEndpoint =
        module === "workbench"
          ? endpoints.develop.runPrompt.runEvalsOnMultipleVersions(id)
          : endpoints.develop.eval.runEvals(id);
      const runPayload =
        module === "workbench"
          ? {
              prompt_eval_config_ids: list.map((e) => e.id),
              version_to_run: workbenchVersions || [],
            }
          : {
              user_eval_ids: list.map((e) => e.id),
              ...(module === "experiment" && experimentId
                ? { experiment_id: experimentId }
                : {}),
            };
      const res = await axios.post(runEndpoint, runPayload);
      if (res?.data?.status === false) {
        enqueueSnackbar(res.data.result || "Failed to run", {
          variant: "error",
        });
        return;
      }
      // An unchanged evaluation keeps its stored results; the server says so.
      const said = res?.data?.result;
      enqueueSnackbar(
        typeof said === "string" && said.startsWith("Nothing changed")
          ? said
          : `${joinAnd(list.map((e) => e.name))} started`,
        { variant: "success" },
      );
      // Immediately refetch so status shows as Running
      invalidateEvalCaches();
      refreshGrid?.(null, true);
    } catch (err) {
      // The request rejects with the server's body at its top level; its
      // refusal sentence is what to show.
      enqueueSnackbar(
        getSafeActionErrorMessage(err, "Failed to run evaluation"),
        { variant: "error" },
      );
    }
  };

  const fittedList = experimentList && visibleSection === "list";
  const phone = theme.breakpoints.down("sm");
  const listBodySx = fittedList
    ? {
        flex: 1,
        minWidth: 0,
        minHeight: 0,
        [phone]: { "& .MuiButtonBase-root": { minHeight: 44, minWidth: 44 } },
      }
    : {};

  return (
    <>
      {rescoreShown ? rescore.dialog : null}
      <Box
        display="flex"
        flexDirection="row"
        height="100%"
        sx={{
          p: theme.spacing(2),
          backgroundColor: theme.palette.background.paper,
          display: "flex",
          flex: 1,
          ...(fittedList && {
            boxSizing: "border-box",
            minHeight: 0,
            minWidth: 0,
          }),
        }}
      >
        <Collapse
          in={visibleSection === "list"}
          orientation="horizontal"
          // unmountOnExit
          sx={{
            display: "flex",
            flexDirection: "column",
            flexGrow: 1,
            gap: theme.spacing(2),
            ...(fittedList && { minWidth: 0, minHeight: 0 }),
            "& .MuiCollapse-wrapper, & .MuiCollapse-wrapperInner": {
              width: "100%",
              display: "flex",
              flexDirection: "column",
              ...(fittedList && { flex: 1, minWidth: 0, minHeight: 0 }),
            },
          }}
        >
          {listComponent ? (
            listComponent
          ) : (
            <>
              <Box
                display="flex"
                justifyContent="space-between"
                alignItems="center"
                mb={theme.spacing(1)}
                data-experiment-evaluations-header={
                  experimentList ? "" : undefined
                }
                sx={
                  experimentList
                    ? { flexShrink: 0, minWidth: 0, gap: 1 }
                    : undefined
                }
              >
                {experimentList ? (
                  <Typography
                    component="h2"
                    fontSize={16}
                    fontWeight={600}
                    id={listTitleId}
                    sx={{ minWidth: 0, m: 0, overflowWrap: "anywhere" }}
                  >
                    All evaluations
                  </Typography>
                ) : (
                  <Typography fontSize={16} fontWeight={600}>
                    All evaluations
                  </Typography>
                )}
                <IconButton
                  ref={experimentList ? listCloseRef : undefined}
                  aria-label="Close evaluations"
                  onClick={onClose}
                  sx={{
                    p: 0,
                    color: "text.primary",
                    ...(experimentList && {
                      minWidth: 44,
                      minHeight: 44,
                      flexShrink: 0,
                      "&.Mui-focusVisible": {
                        outline: "2px solid",
                        outlineColor: "primary.main",
                        outlineOffset: 2,
                      },
                    }),
                  }}
                >
                  <Icon icon="solar:close-linear" />
                </IconButton>
              </Box>
              {experimentList && (
                <Typography
                  component="p"
                  variant="s1"
                  color="text.secondary"
                  id={listStatusId}
                  role="status"
                  aria-atomic="true"
                  sx={{
                    minWidth: 0,
                    whiteSpace: "normal",
                    overflowWrap: "anywhere",
                    flexShrink: 0,
                    m: 0,
                    mb: listStatus ? 1 : 0,
                  }}
                >
                  {listStatus}
                </Typography>
              )}
              {isError ? (
                <Box
                  role="alert"
                  sx={
                    fittedList
                      ? { ...listBodySx, overflowY: "auto" }
                      : undefined
                  }
                >
                  <EmptyState
                    title={
                      data
                        ? "Could not refresh evaluations"
                        : "Could not load evaluations"
                    }
                    body="The evaluation list is unavailable. Retry to load the current saved evaluations."
                    actions={[{ label: "Retry", onClick: () => refetch() }]}
                  />
                </Box>
              ) : isLoading ? (
                <Box
                  border="1px solid"
                  borderColor={theme.palette.divider}
                  borderRadius="4px"
                  p={theme.spacing(1.5)}
                  flexGrow={1}
                  display="flex"
                  flexDirection="column"
                  justifyContent="center"
                  alignItems="center"
                  sx={
                    fittedList
                      ? { ...listBodySx, overflowY: "auto" }
                      : { height: "calc(100% - 90px)" }
                  }
                >
                  <SavedEvalsSkeleton />
                </Box>
              ) : !SavedEvals || SavedEvals.length === 0 ? (
                <Box
                  flexGrow={1}
                  alignSelf="stretch"
                  display="flex"
                  flexDirection="column"
                  justifyContent="center"
                  alignItems="center"
                  sx={
                    fittedList
                      ? { ...listBodySx, overflowY: "auto", width: "100%" }
                      : { width: "100%", height: "calc(100% - 50px)" }
                  }
                >
                  <Typography fontSize={16} fontWeight="600">
                    No evaluations added
                  </Typography>
                  <Typography
                    fontSize={12}
                    color={theme.palette.text.disabled}
                    mb={theme.spacing(2)}
                  >
                    Select and configure the evals to run in your dataset
                  </Typography>
                  <Button
                    variant="contained"
                    color="primary"
                    size="small"
                    onClick={() => setVisibleSection("config")}
                    startIcon={
                      <SvgColor
                        width={16}
                        src="/assets/icons/action_buttons/ic_add.svg"
                        sx={{
                          color: "inherit",
                        }}
                      />
                    }
                  >
                    Add Evaluations
                  </Button>
                </Box>
              ) : (
                <Box
                  flexGrow={1}
                  display="flex"
                  flexDirection="column"
                  sx={fittedList ? listBodySx : { height: "calc(100% - 50px)" }}
                >
                  <SavedEvalsList
                    evals={SavedEvals}
                    allColumns={allColumns}
                    onClose={onClose}
                    headerExtra={
                      // HO D9: apply an eval group to this dataset / experiment.
                      module === "dataset" || isExperiment ? (
                        <ApplyEvalGroupButton
                          page={isExperiment ? "experiment" : "dataset"}
                          datasetId={id}
                          experimentId={experimentId}
                          savedEvals={SavedEvals ?? []}
                          onApplied={() => {
                            invalidateEvalCaches();
                            refreshGrid?.(null, true);
                          }}
                        />
                      ) : null
                    }
                    autoSelectRequests={autoSelectRequests}
                    onAutoSelectApplied={acknowledgeAutoSelect}
                    disableDelete={
                      module === "experiment" &&
                      Array.isArray(SavedEvals) &&
                      SavedEvals.length <= 1
                    }
                    disableDeleteReason="An experiment must have at least one evaluation"
                    onDeleteEvalClick={async (evalItem) => {
                      try {
                        if (module === "workbench") {
                          await axios.delete(
                            endpoints.develop.runPrompt.deleteEvalConfig(
                              id,
                              evalItem.id,
                            ),
                          );
                        } else {
                          await axios.delete(
                            endpoints.develop.eval.deleteEval(id, evalItem.id),
                            {
                              data: {
                                delete_column: true,
                                ...(module === "experiment" && experimentId
                                  ? { experiment_id: experimentId }
                                  : {}),
                              },
                            },
                          );
                        }
                        enqueueSnackbar(`${evalItem.name} deleted`, {
                          variant: "success",
                        });
                        invalidateEvalCaches();
                        refreshGrid?.(null, true);
                      } catch (err) {
                        enqueueSnackbar(
                          err?.response?.data?.result || "Failed to delete",
                          { variant: "error" },
                        );
                      }
                    }}
                    onBulkDeleteEvalClick={async (evalItems) => {
                      const evalIds = evalItems
                        .map((item) => item?.id)
                        .filter(Boolean);
                      if (evalIds.length === 0) {
                        return { deletedIds: [], failed: [] };
                      }
                      const nameById = new Map(
                        evalItems.map((item) => [item.id, item.name || item.id]),
                      );
                      try {
                        const response =
                          module === "workbench"
                            ? await axios.post(
                                endpoints.develop.runPrompt.bulkDeleteEvalConfigs(
                                  id,
                                ),
                                { eval_ids: evalIds },
                              )
                            : await axios.post(
                                endpoints.develop.eval.bulkDeleteEvals(id),
                                {
                                  eval_ids: evalIds,
                                  delete_column: true,
                                  ...(module === "experiment" && experimentId
                                    ? { experiment_id: experimentId }
                                    : {}),
                                },
                              );
                        const result = response?.data?.result || {};
                        const deletedIds = Array.isArray(result.deleted_ids)
                          ? result.deleted_ids
                          : evalIds;
                        const failed = Array.isArray(result.failed)
                          ? result.failed
                          : [];

                        if (deletedIds.length > 0) {
                          invalidateEvalCaches();
                          refreshGrid?.(null, true);
                        }

                        if (failed.length === 0) {
                          enqueueSnackbar(
                            `${deletedIds.length} evaluation${
                              deletedIds.length === 1 ? "" : "s"
                            } deleted`,
                            { variant: "success" },
                          );
                        } else {
                          const failedLabels = failed.map(
                            (f) => nameById.get(f?.id) || f?.id || "unknown",
                          );
                          if (deletedIds.length > 0) {
                            enqueueSnackbar(
                              `Deleted ${deletedIds.length} evaluation${
                                deletedIds.length === 1 ? "" : "s"
                              }; failed to delete: ${failedLabels.join(", ")}`,
                              { variant: "warning" },
                            );
                          } else {
                            enqueueSnackbar(
                              `Failed to delete: ${failedLabels.join(", ")}`,
                              { variant: "error" },
                            );
                          }
                        }

                        return { deletedIds, failed };
                      } catch (err) {
                        const msg =
                          err?.response?.data?.result ||
                          "Failed to delete evaluations";
                        enqueueSnackbar(msg, { variant: "error" });
                        return {
                          deletedIds: [],
                          failed: evalIds.map((eid) => ({
                            id: eid,
                            error: msg,
                          })),
                        };
                      }
                    }}
                    onRunEvalsClick={rescoreShown ? rescoreEvals : undefined}
                    onRunEvalClick={(evalItem) => runEvaluations([evalItem])}
                    onBulkRunClick={
                      isExperiment && !rescoreShown ? runEvaluations : undefined
                    }
                    onStopEvalClick={async (evalItem) => {
                      try {
                        const stopped = await axios.post(
                          endpoints.develop.eval.stopEval(id, evalItem.id),
                          module === "experiment" && experimentId
                            ? { experiment_id: experimentId }
                            : {},
                        );
                        // The server says what it stopped (an experiment's
                        // re-score finishes when asked: nothing to stop).
                        const said = stopped?.data?.result;
                        enqueueSnackbar(
                          typeof said === "string"
                            ? said
                            : said?.message ?? "User evaluation stopped",
                          { variant: "info" },
                        );
                        invalidateEvalCaches();
                        refreshGrid?.(null, true);
                      } catch {
                        enqueueSnackbar("Failed to stop evaluation", {
                          variant: "error",
                        });
                      }
                    }}
                    onEditEvalClick={openEditForSavedEval}
                  />
                </Box>
              )}
              {/* Run All / Cancel buttons removed — actions are now inline
                  in the redesigned SavedEvalsList (per-row Run, bulk Run
                  Selected, and Run All in the sticky bottom bar). */}
            </>
          )}
        </Collapse>
        <Collapse
          in={visibleSection === "config" && module !== "workbench"}
          orientation="horizontal"
          sx={{ height: "100%" }}
          unmountOnExit
        >
          <EvaluationsSelectionGrid
            onClose={() => {
              onClose();
              if (!experimentList) setVisibleSection("list");
            }}
            theme={theme}
            datasetId={id}
            isEvalsView={false}
          />
        </Collapse>
        <Collapse
          in={visibleSection === "custom"}
          orientation="horizontal"
          unmountOnExit
          timeout={"auto"}
        >
          <CustomEvalsForm onClose={onClose} />
        </Collapse>
        <Collapse
          in={visibleSection === "mapping"}
          orientation="horizontal"
          unmountOnExit
        >
          <EvaluationMappingForm
            onClose={onClose}
            id={id}
            allColumns={allColumns}
            refreshGrid={refreshGrid}
            onBack={() => {
              setVisibleSection("config");
              setIsDirty(false);
            }}
            fullWidth={module === "task"}
            existingEvalsProp={existingEvals}
            requiredColumnIds={requiredColumnIds}
            onColumnSearchChange={onColumnSearchChange}
            columnInventoryControls={columnInventoryControls}
          />
        </Collapse>
        <Collapse
          in={visibleSection === "create-group"}
          orientation="horizontal"
        >
          <CreateEvaluationGroupDrawer
            open={visibleSection === "create-group"}
            handleClose={() => {
              setVisibleSection("config");
            }}
            onBack={() => {
              resetEvalStore();
              setCurrentTab("evals");
              setVisibleSection("config");
            }}
            isEvalsView={false}
          />
        </Collapse>
      </Box>
      <DeleteEval
        open={Boolean(openDeleteEval)}
        setOpen={() => {
          setOpenDeleteEval(null);
        }}
        id={id}
        refreshGrid={refreshGrid}
        userEval={openDeleteEval}
      />
      <RunEvals
        open={confirmRunEvaluationsOpen}
        onClose={() => {
          setConfirmRunEvaluationsOpen(false);
          onClose();
        }}
        userEvals={selectedEvals}
        id={_id}
        refreshGrid={refreshGrid}
      />
      <EvalPickerDrawer
        open={evalPickerOpen}
        onClose={() => {
          setEvalPickerOpen(false);
          setEditingEval(null);
        }}
        // Dataset adds take several evals in one pass: tick them in the
        // list, then each gets its own config screen in turn.
        multiSelect={(module || "dataset") === "dataset"}
        initialEval={editingEval}
        source={module || "dataset"}
        sourceId={id || ""}
        sourceColumns={allColumns || []}
        onSourceColumnSearchChange={onColumnSearchChange}
        sourceColumnInventoryControls={columnInventoryControls}
        // Experiment evals reference two values that don't exist as real
        // dataset cells — the prompt/agent output and the full prompt chain.
        // Surface them as virtual columns in the variable-mapping dropdown
        // so users can map eval inputs to them (mirrors the legacy
        // ManageExperimentEvalsDrawer.experimentVirtualColumns).
        extraColumns={
          module === "experiment"
            ? [
                { field: "output", headerName: "Output", dataType: "text" },
                {
                  field: "prompt_chain",
                  headerName: "Prompt Chain",
                  dataType: "text",
                },
              ]
            : []
        }
        existingEvals={existingEvals}
        requiredColumnId={requiredColumnIds || ""}
        onEvalAdded={async (evalConfig) => {
          const { handleRun } = actionButtonConfig;
          if (!handleRun) return;

          // Backend `UserEvalSerializer` (model_hub/serializers/eval_runner.py)
          // expects `template_id` (snake_case), not `eval_template`. It also
          // stores runtime overrides under config.run_config — everything the
          // EvalPicker lets the user customize (model / mode / summary / etc.)
          // should be forwarded so eval_runner can apply it at run time.
          const isComposite = evalConfig.templateType === "composite";

          const runConfig = isComposite
            ? {}
            : getDecisionRunConfigOverrides(evalConfig);
          if (!isComposite) {
            // Single-eval runtime overrides. Composite children each
            // carry their own model/mode/tools — none of this applies
            // at the composite binding level.
            if (evalConfig.model) runConfig.model = evalConfig.model;
            if (evalConfig.agent_mode)
              runConfig.agent_mode = evalConfig.agent_mode;
            if (evalConfig.check_internet !== undefined)
              runConfig.check_internet = !!evalConfig.check_internet;
            if (evalConfig.summary) runConfig.summary = evalConfig.summary;
            if (evalConfig.knowledge_base_id)
              runConfig.knowledge_base_id = evalConfig.knowledge_base_id;
            if (evalConfig.knowledge_bases)
              runConfig.knowledge_bases = evalConfig.knowledge_bases;
            if (evalConfig.tools) runConfig.tools = evalConfig.tools;
            if (evalConfig.pass_threshold !== undefined)
              runConfig.pass_threshold = evalConfig.pass_threshold;
            if (
              evalConfig.choice_scores &&
              Object.keys(evalConfig.choice_scores).length
            )
              runConfig.choice_scores = evalConfig.choice_scores;
            if (evalConfig.multi_choice !== undefined)
              runConfig.multi_choice = !!evalConfig.multi_choice;
          }
          // Data injection applies to both single and composite — the
          // backend resolves it at row-evaluation time.
          if (evalConfig.data_injection)
            runConfig.data_injection = evalConfig.data_injection;
          // Error localizer toggle was previously dropped between
          // EvalPickerConfigFull and the backend. It now flows through
          // for both single and composite bindings.
          if (evalConfig.error_localizer_enabled !== undefined)
            runConfig.error_localizer_enabled =
              !!evalConfig.error_localizer_enabled;

          // Code-eval static params (function_params_schema values).
          // `EvalPickerConfigFull.handleSave` hands them back on
          // evalConfig.params; forward to `config.params` so the backend
          // persists them on UserEvalMetric.config.params and each row's
          // evaluate() call receives them via **kwargs at run time.
          const evalParams =
            evalConfig.params && typeof evalConfig.params === "object"
              ? evalConfig.params
              : {};

          // Build the payload — workbench endpoint expects a different
          // shape than the dataset/task/experiment endpoints.
          let payload;
          if ((module || "dataset") === "workbench") {
            // Version creation — same as experiment wizard.
            // The picker resolves "latest" to a concrete version id in
            // pinned_version_id; never send the alias itself as a pin.
            let resolvedVersionId =
              evalConfig.pinned_version_id ||
              (evalConfig.versionId && evalConfig.versionId !== "latest"
                ? evalConfig.versionId
                : null);
            // A selected version's edits are already saved (or left out) by
            // the picker's pinned-edit prompt; only unpinned edits create a
            // version here.
            if (
              evalConfig.isDirty &&
              evalConfig.templateId &&
              !evalConfig.pinned_version_id
            ) {
              try {
                if (isComposite) {
                  const patchPayload = {};
                  if (evalConfig.composite_weight_overrides) {
                    const weights = {};
                    for (const [childId, w] of Object.entries(
                      evalConfig.composite_weight_overrides,
                    )) {
                      if (w != null) weights[childId] = w;
                    }
                    if (Object.keys(weights).length)
                      patchPayload.child_weights = weights;
                  }
                  await axios.patch(
                    endpoints.develop.eval.getCompositeDetail(
                      evalConfig.templateId,
                    ),
                    patchPayload,
                  );
                  const { data: versionsData } = await axios.get(
                    endpoints.develop.eval.getEvalVersions(
                      evalConfig.templateId,
                    ),
                  );
                  const latest = versionsData?.result?.versions?.[0];
                  if (latest?.id) resolvedVersionId = latest.id;
                } else {
                  const isCodeEval = evalConfig.evalType === "code";
                  const updatePayload = Object.fromEntries(
                    Object.entries({
                      instructions: isCodeEval
                        ? undefined
                        : evalConfig.instructions,
                      code: isCodeEval ? evalConfig.instructions : undefined,
                      code_language: isCodeEval
                        ? evalConfig.codeLanguage || "python"
                        : undefined,
                      model: evalConfig.model,
                      pass_threshold: evalConfig.pass_threshold,
                      choice_scores: evalConfig.choice_scores,
                      multi_choice: evalConfig.multi_choice,
                      messages: evalConfig.messages,
                      mode: evalConfig.agent_mode,
                      check_internet: evalConfig.check_internet,
                      summary: evalConfig.summary,
                      tools: evalConfig.tools,
                      knowledge_bases: evalConfig.knowledge_bases,
                      data_injection: evalConfig.data_injection,
                      error_localizer_enabled:
                        evalConfig.error_localizer_enabled,
                    }).filter(([, v]) => v !== undefined),
                  );
                  await axios.put(
                    endpoints.develop.eval.updateEvalTemplate(
                      evalConfig.templateId,
                    ),
                    updatePayload,
                  );
                  const { data: versionData } = await axios.post(
                    endpoints.develop.eval.createEvalVersion(
                      evalConfig.templateId,
                    ),
                    {},
                  );
                  if (versionData?.result?.id)
                    resolvedVersionId = versionData.result.id;
                }
                queryClient.invalidateQueries({
                  queryKey: ["evals", "versions", evalConfig.templateId],
                });
                queryClient.invalidateQueries({
                  queryKey: ["evals", "composite", evalConfig.templateId],
                });
              } catch (versionError) {
                // Don't silently pin the previously selected version: the
                // user's edits would be dropped without notice. Surface the
                // failure and abort so the picker stays open.
                enqueueSnackbar(
                  getSafeActionErrorMessage(
                    versionError,
                    "Failed to save a new eval version",
                  ),
                  { variant: "error" },
                );
                throw versionError;
              }
            }
            payload = {
              id: evalConfig.templateId,
              name: evalConfig.name,
              mapping: evalConfig.mapping || {},
              model: isComposite ? undefined : evalConfig.model,
              config: {
                params: evalParams,
                ...(Object.keys(runConfig).length
                  ? { run_config: runConfig }
                  : {}),
              },
              error_localizer: runConfig.error_localizer_enabled || false,
              is_run: true,
              version_to_run: workbenchVersions || [],
              ...(resolvedVersionId
                ? { pinned_version_id: resolvedVersionId }
                : {}),
            };
          } else {
            payload = {
              // This is the same complete persisted payload the picker
              // compares with the stored binding before enabling Update.
              ...buildBindingSavePayload(evalConfig),
              run: module !== "run-optimization" && module !== "dataset",
            };
          }
          // Edit branch: POST directly to /edit_and_run_user_eval/{id} so the
          // existing UserEvalMetric is updated in place rather than duplicated
          // by /add_user_eval (dataset) or /experiments/<id>/add-eval/
          // (experiment). For experiment scope, the backend keys by
          // source_id=experiment_id, so we attach experiment_id to the body
          // — same pattern as the rest of the per-eval endpoints.
          // Workbench + task modules keep their own create-or-update routes.
          const effectiveModule = module || "dataset";
          // hook(F68): retain the selected jury version in the binding contract.
          if (effectiveModule === "workbench")
            juryBindingPayload(payload, evalConfig);
          // An experiment's add-eval takes no version pin and refuses unknown
          // fields: a new experiment binding runs its template's current
          // version, as the classic picker already sends it
          // (src/launch/experimentExecutionPin.js). Edits keep their pin.
          if (effectiveModule === "experiment" && !evalConfig?.userEvalId)
            delete payload.pinned_version_id;
          if (
            evalConfig?.userEvalId &&
            (effectiveModule === "dataset" ||
              effectiveModule === "run-optimization" ||
              effectiveModule === "experiment")
          ) {
            try {
              // Listing authorizes the parent experiment through its source
              // dataset; editing validates the metric against its own snapshot.
              const editUrl = endpoints.develop.eval.editEval(
                editDatasetId ?? id,
                evalConfig.userEvalId,
              );
              if (rescoreShown && payload.run !== false) {
                // W1-2: Update saves the definition and scores the stored
                // outputs again as new runs: the re-score confirm (the
                // edit's dry run prices it) first; Cancel keeps the editor
                // open with nothing saved.
                const out = await rescore.request({
                  posts: [
                    {
                      url: editUrl,
                      body: { ...payload, experiment_id: experimentId },
                    },
                  ],
                  evalNames: [evalConfig.name],
                  experimentId,
                  // The edit ignores dry_run and saves: nothing before Confirm.
                  estimate: false,
                  // Nothing to score: Update only saves.
                  title: (runs, { nothing } = {}) =>
                    nothing
                      ? `Update ${evalConfig.name}?`
                      : `Update ${evalConfig.name} and re-score${
                          runs.length
                            ? ` ${runs.length > 2 ? `${runs.length} runs` : runs.map((r) => r.label).join(" and ")}`
                            : ""
                        }?`,
                  confirmLabel: ({ nothing } = {}) =>
                    nothing ? "Update" : "Update and re-score",
                });
                if (out?.cancelled) throw new Error("Update cancelled");
              } else {
                // Keep the experiment discriminator as well as the effective
                // dataset URL; neither tenant nor metric scope is widened.
                const body = {
                  ...payload,
                  ...(effectiveModule === "experiment" && experimentId
                    ? { experiment_id: experimentId }
                    : {}),
                };
                if (effectiveModule === "experiment") {
                  // The classic experiment page: the server's answer says
                  // whether the change was scored, saved only, or refused.
                  await postEditShowingAnswer(
                    (url, data) => axios.post(url, data),
                    editUrl,
                    body,
                    enqueueSnackbar,
                  );
                } else {
                  await axios.post(editUrl, body);
                }
              }
              queryClient.invalidateQueries({
                queryKey: getUserEvalListKey(module, id),
              });
              // Invalidate version cache so reopening shows the new version
              if (evalConfig.templateId) {
                queryClient.invalidateQueries({
                  queryKey: ["evals", "versions", evalConfig.templateId],
                });
              }
              if (effectiveModule === "run-optimization") {
                queryClient.invalidateQueries({
                  queryKey: ["optimize-develop-column-info"],
                });
              } else if (effectiveModule === "experiment" && experimentId) {
                queryClient.invalidateQueries({
                  queryKey: ["experiment", experimentId],
                });
                queryClient.invalidateQueries({
                  queryKey: ["experiment-list"],
                });
              }
              refreshGrid?.(null, true);
              requestAutoSelect(evalConfig.name);
              setEvalPickerOpen(false);
              setVisibleSection("list");
            } catch (err) {
              // Let EvalPickerDrawer's handleSaveEval catch keep the
              // drawer open on failure.
              throw err;
            }
            return;
          }
          // Non-dataset edit: forward user_eval_id in the payload so the
          // module-specific endpoint can route to its own update path if
          // it supports one.
          if (evalConfig?.userEvalId) {
            payload.user_eval_id = evalConfig.userEvalId;
          }
          // W1-2: Add & Run on an experiment scores the stored outputs in
          // new runs: the one re-score door (the add's dry run prices the
          // judge calls; the toast names the new runs). Cancel keeps the
          // picker open with nothing added.
          if (rescoreShown && !payload.user_eval_id && payload.run) {
            const out = await rescore.request({
              posts: [
                {
                  url: endpoints.develop.experiment.addEval(experimentId),
                  body: payload,
                },
              ],
              evalNames: [evalConfig.name],
              experimentId,
              adding: true,
              // add-eval refuses dry_run: nothing before Confirm.
              estimate: false,
              title: (runs) =>
                `Add ${evalConfig.name} and score ${
                  runs.length > 2
                    ? `${runs.length} runs`
                    : runs.map((r) => r.label).join(" and ") || "the runs"
                }?`,
              confirmLabel: "Add and score",
            });
            if (out?.cancelled) throw new Error("Add cancelled");
            setEvalPickerOpen(false);
            setVisibleSection("list");
            return;
          }
          // await so errors propagate to EvalPickerDrawer's handleSaveEval
          // catch block — keeps the drawer open on failure. The picker
          // closes itself after a save (after the last eval of a
          // multi-select pass), so it isn't closed here.
          const addedName = payload.name;
          await handleRun(payload, () => {
            requestAutoSelect(addedName);
            if (evalConfig.templateId) {
              queryClient.invalidateQueries({
                queryKey: ["evals", "versions", evalConfig.templateId],
              });
            }
            setVisibleSection("list");
          });
        }}
      />
    </>
  );
};

EvaluationDrawerChild.propTypes = {
  onClose: PropTypes.func,
  experimentList: PropTypes.bool,
  listStatus: PropTypes.string,
  listTitleId: PropTypes.string,
  listStatusId: PropTypes.string,
  listCloseRef: PropTypes.object,
  hideSaveAndRun: PropTypes.bool,
  handleLabelsAdd: PropTypes.func,
  allColumns: PropTypes.array,
  refreshGrid: PropTypes.func,
  listComponent: PropTypes.node,
  experimentEval: PropTypes.object,
  setEvalsConfigs: PropTypes.func,
  evalsConfigs: PropTypes.array,
  setFormIsDirty: PropTypes.func,
  setConfirmationModalOpen: PropTypes.func,
  isConfirmationModalOpen: PropTypes.bool,
  openDrawer: PropTypes.bool,
  existingEvals: PropTypes.array,
  requiredColumnIds: PropTypes.string,
  onColumnSearchChange: PropTypes.func,
  columnInventoryControls: PropTypes.node,
  allowRescore: PropTypes.bool,
  editDatasetId: PropTypes.string,
};

const ContextConsumer = ({
  context,
  setVisibleSectionRef,
  id,
  showTest,
  showAdd,
  testLabel,
  runLabel,
  handleTest,
  module,
  handleRun,
}) => {
  useEffect(() => {
    if (context) {
      const { setModule, setActionButtonConfig, setVisibleSection } = context;
      if (setVisibleSection) {
        setVisibleSectionRef.current = setVisibleSection;
        setModule(module);
      }
      setActionButtonConfig({
        id,
        showTest,
        showAdd,
        testLabel,
        runLabel,
        handleTest,
        handleRun,
      });
    }
  }, [module, id]);
  return null;
};

ContextConsumer.propTypes = {
  id: PropTypes.string,
  showTest: PropTypes.bool,
  showAdd: PropTypes.bool,
  testLabel: PropTypes.string,
  runLabel: PropTypes.string,
  handleTest: PropTypes.func,
  handleRun: PropTypes.func,
  context: PropTypes.object,
  module: PropTypes.string,
  setVisibleSectionRef: PropTypes.any,
};

const EvaluationDrawer = ({
  open,
  onClose,
  type = "persistent",
  allColumns,
  refreshGrid,
  id,
  experimentEval,
  evalsConfigs,
  setEvalsConfigs,
  hideSaveAndRun,
  module,
  listComponent,
  showTest = true,
  showAdd = true,
  testLabel = "Test",
  runLabel = "Add & Run",
  defaultVisibleSection = "list",
  experimentList = false,
  listStatus,
  handleSaveAndRun,
  onSuccess = (_data, _variables) => {},
  handleTest = (_data) => {},
  existingEvals = [],
  requiredColumnIds = "",
  onColumnSearchChange,
  columnInventoryControls,
  allowRescore = true,
  editDatasetId,
}) => {
  const { experimentId } = useParams();
  const setVisibleSectionRef = useRef(null);
  const scopedList = experimentList && !listComponent && type === "persistent";
  const titleId = useId();
  const statusId = useId();
  const listCloseRef = useRef(null);
  const dismissing = useRef(false);
  const [describeOnOpen, setDescribeOnOpen] = useState(false);
  const wasOpen = useRef(false);
  useLayoutEffect(() => {
    if (open !== wasOpen.current) {
      setDescribeOnOpen(Boolean(open && listStatus));
      dismissing.current = false;
    }
    wasOpen.current = open;
  }, [open, listStatus]);
  const [formIsDirty, setFormIsDirty] = useState(false);
  const [openConfirmDialog, setOpenConfirmDialog] = useState(false);
  const queryClient = useQueryClient();
  const [_, setSearchParam] = useSearchParams();
  const endpoint = useMemo(() => {
    switch (module) {
      case "task":
        return endpoints.project.createEvalTaskConfig();
      case "workbench":
        return endpoints.develop.runPrompt.createOrUpdateEvalConfig(id);
      case "experiment":
        return endpoints.develop.experiment.addEval(experimentId);
      default:
        return endpoints.develop.eval.addEval(id);
    }
  }, [module, id, experimentId]);

  const { mutateAsync } = useMutation({
    mutationFn: (data) => axios.post(endpoint, data),
  });

  // Edit branch: when the picker is opened in edit mode it forwards
  // `user_eval_id` in the payload. We strip it off here and POST to
  // /edit_and_run_user_eval/{id} so the existing UserEvalMetric is
  // updated in place rather than duplicated by /add_user_eval.
  // Other modules (task, workbench, experiment) don't use this flow,
  // so the edit endpoint is dataset-scoped only.
  const { mutateAsync: mutateEditAsync } = useMutation({
    mutationFn: ({ userEvalId, ...data }) =>
      axios.post(endpoints.develop.eval.editEval(id, userEvalId), data),
  });

  const { mutate: handleApplyGroup } = useMutation({
    mutationFn: async (payload) => {
      return axios.post(endpoints.develop.eval.applyEvalGroup, payload);
    },
    onSuccess: (data, variables) => {
      onSuccess(variables, data?.data?.result);
      refreshEvalsList?.();
      resetEvalStore();
      // The members the apply left out, each with why.
      notifyRefused(data, enqueueSnackbar);
    },
    // Each apply call shows the refusal in full (below, with the drawer's
    // action while the member's chip shows its remove); the app's error
    // handler adds none.
    meta: { errorHandled: true },
  });

  const onSuccessFn = (data, variables, handleSuccess) => {
    handleSuccess?.(data);
    onSuccess?.(data, variables);
    refreshEvalsList?.();
    // When an eval is added in the optimization drawer, refresh the list of
    // evals shown for the selected column. We invalidate by prefix so the
    // dynamic column-id doesn't require a closure update.
    if (module === "run-optimization") {
      queryClient.invalidateQueries({
        queryKey: ["optimize-develop-column-info"],
      });
    }
    if (variables?.run) {
      refreshGrid?.(null, true);
    }
  };

  const handleRun = async (
    data,
    handleSuccess,
    { isGrouped = false, memberRemovable = false } = {},
  ) => {
    if (isGrouped) {
      if (
        module === "dataset" ||
        module === "run-experiment" ||
        module === "run-optimization"
      ) {
        data["filters"]["dataset_id"] = id;
      } else if (module === "experiment") {
        data["filters"]["experiment_id"] = experimentId;
      }
      handleApplyGroup(data, {
        onSuccess: () => {
          handleSuccess();
        },
        onError: (e) =>
          notifyApplyError(e, enqueueSnackbar, inDrawer(memberRemovable)),
      });
      return;
    }
    // Edit-existing branch: route to /edit_and_run_user_eval/{id}.
    // Only dataset module currently surfaces edit-from-saved-list +
    // edit-from-column-menu, so we restrict the edit call to that
    // module to avoid hitting the wrong endpoint elsewhere.
    if (data?.user_eval_id && (!module || module === "dataset")) {
      // Strip user_eval_id from the body — mutateEditAsync destructures
      // it into the URL segment and would otherwise send it twice.
      const { user_eval_id: userEvalId, ...body } = data;
      const resp = await mutateEditAsync({ userEvalId, ...body });
      onSuccessFn(resp, data, handleSuccess);
      return;
    }
    const result = await mutateAsync(data);
    onSuccessFn(result, data, handleSuccess);
  };

  const refreshEvalsList = () => {
    queryClient.invalidateQueries({
      queryKey: getUserEvalListKey(module, id),
    });
  };

  const clearDrawerSelection = () => {
    setSearchParam((prevSearchParams) => {
      prevSearchParams.delete("groupId");
      return prevSearchParams;
    });
    useRunEvaluationStore.getState().clearPendingEditEval();
    resetEvalStore();
  };
  const finishExperimentClose = () => {
    if (dismissing.current) return;
    dismissing.current = true;
    setVisibleSectionRef.current(defaultVisibleSection);
    setFormIsDirty(false);
    clearDrawerSelection();
    onClose();
  };
  const handleClose = () => {
    if (formIsDirty) {
      setOpenConfirmDialog(true);
      if (scopedList) return; // Keep editing must not reset the draft.
    } else if (scopedList) {
      finishExperimentClose();
      return;
    } else {
      setVisibleSectionRef.current(defaultVisibleSection);
      onClose();
    }
    clearDrawerSelection();
  };

  useEffect(() => {
    return () => {
      resetEvalStore();
    };
  }, []);

  return (
    <EvaluationProvider>
      <EvaluationContext.Consumer>
        {(context) => (
          <ContextConsumer
            context={context}
            setVisibleSectionRef={setVisibleSectionRef}
            id={id}
            showTest={showTest}
            module={module}
            showAdd={showAdd}
            runLabel={runLabel}
            testLabel={testLabel}
            handleTest={handleTest}
            handleRun={handleSaveAndRun ? handleSaveAndRun : handleRun}
          />
        )}
      </EvaluationContext.Consumer>
      <SideDrawer
        size="md"
        open={open}
        variant={
          module === "dataset" || module === "run-optimization"
            ? "temporary"
            : type
        }
        onClose={handleClose}
        SlideProps={
          scopedList
            ? {
                onEntered: () => {
                  const close = listCloseRef.current;
                  const paper = close?.closest(".MuiDrawer-paper");
                  if (paper && !paper.contains(document.activeElement)) {
                    close.focus({ preventScroll: true });
                  }
                },
              }
            : undefined
        }
        PaperProps={{
          role: "dialog",
          ...(scopedList && {
            "aria-labelledby": titleId,
            "aria-describedby":
              describeOnOpen && listStatus ? statusId : undefined,
            onKeyDown: (event) => {
              // MUI portals still bubble through React. Let menus/pickers
              // and the dirty confirmation own Escape before the paper.
              if (
                !open ||
                window.getComputedStyle(event.currentTarget).visibility ===
                  "hidden" ||
                openConfirmDialog ||
                event.defaultPrevented ||
                event.key !== "Escape" ||
                !event.currentTarget.contains(event.target) ||
                event.target.closest('[role="dialog"]') !==
                  event.currentTarget ||
                event.target.closest(
                  '[role="menu"], [role="listbox"], [aria-expanded="true"][aria-haspopup]',
                )
              )
                return;
              event.preventDefault();
              event.stopPropagation();
              handleClose();
            },
          }),
          "aria-modal":
            module === "dataset" ||
            module === "run-optimization" ||
            type === "temporary",
          "aria-label": scopedList
            ? undefined
            : module === "run-optimization"
              ? "Optimize dataset"
              : "Evaluations",
          sx: (theme) => ({
            height: "100vh",
            ...(scopedList && { overflowX: "hidden" }),
            position: "fixed",
            // Below md above the app's top bar, so the title and Close show
            // when it opens docked (experiments, tasks).
            zIndex: rightDrawerLayer(theme, 10),
            boxShadow: theme.customShadows.drawer,
            borderRadius: "0px !important",
          }),
        }}
        ModalProps={{
          BackdropProps: {
            style: {
              backgroundColor: "transparent",
              borderRadius: "0px !important",
            },
          },
        }}
      >
        <EvaluationDrawerChild
          onClose={scopedList ? handleClose : onClose}
          experimentList={scopedList}
          listStatus={listStatus}
          listTitleId={titleId}
          listStatusId={statusId}
          listCloseRef={listCloseRef}
          allColumns={allColumns}
          refreshGrid={refreshGrid}
          experimentEval={experimentEval}
          evalsConfigs={evalsConfigs}
          setEvalsConfigs={setEvalsConfigs}
          hideSaveAndRun={hideSaveAndRun}
          setFormIsDirty={setFormIsDirty}
          setConfirmationModalOpen={setOpenConfirmDialog}
          isConfirmationModalOpen={openConfirmDialog}
          openDrawer={open}
          listComponent={listComponent}
          existingEvals={existingEvals}
          requiredColumnIds={requiredColumnIds}
          onColumnSearchChange={onColumnSearchChange}
          columnInventoryControls={columnInventoryControls}
          allowRescore={allowRescore}
          editDatasetId={editDatasetId}
        />
        <ConfirmDialog
          open={openConfirmDialog}
          onClose={() => setOpenConfirmDialog(false)}
          title="Confirm Action"
          content="Any progress will be lost. Are you sure you want to leave?"
          action={
            <LoadingButton
              variant="contained"
              size="small"
              color="error"
              onClick={() => {
                setOpenConfirmDialog(false);
                if (scopedList) finishExperimentClose();
                else {
                  onClose();
                  setVisibleSectionRef.current("list");
                }
              }}
            >
              Close
            </LoadingButton>
          }
        />
      </SideDrawer>
    </EvaluationProvider>
  );
};

EvaluationDrawer.propTypes = {
  open: PropTypes.bool,
  experimentList: PropTypes.bool,
  listStatus: PropTypes.string,
  type: PropTypes.string,
  onClose: PropTypes.func,
  hideSaveAndRun: PropTypes.bool,
  onSuccess: PropTypes.func,
  module: PropTypes.string,
  allColumns: PropTypes.array,
  refreshGrid: PropTypes.func,
  id: PropTypes.string,
  showTest: PropTypes.bool,
  showAdd: PropTypes.bool,
  testLabel: PropTypes.string,
  runLabel: PropTypes.string,
  handleTest: PropTypes.func,
  defaultVisibleSection: PropTypes.string,
  listComponent: PropTypes.node,
  experimentEval: PropTypes.object,
  setEvalsConfigs: PropTypes.func,
  evalsConfigs: PropTypes.array,
  handleSaveAndRun: PropTypes.func,
  existingEvals: PropTypes.array,
  requiredColumnIds: PropTypes.string,
  onColumnSearchChange: PropTypes.func,
  columnInventoryControls: PropTypes.node,
  allowRescore: PropTypes.bool,
  editDatasetId: PropTypes.string,
};

export default EvaluationDrawer;
