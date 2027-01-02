import { classicExperimentEvalSelection } from "src/launch/experimentExecutionPin";
import {
  Box,
  Button,
  Checkbox,
  Chip,
  CircularProgress,
  Divider,
  FormControlLabel,
  IconButton,
  MenuItem,
  Select,
  Slider,
  TextField,
  Typography,
} from "@mui/material";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import { ConfirmDialog } from "src/components/custom-dialog";
import { LoadingButton } from "@mui/lab";
import { enqueueSnackbar } from "notistack";
import { useFeatureLocked, CAPABILITY } from "src/hooks/useCapabilities";
import { useErrorLocalizationAvailable } from "src/hooks/useErrorLocalization";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import { FAGI_MODEL_VALUES } from "src/sections/evals/components/ModelSelector";
import { DecisionJudgesContext } from "src/sections/common/DecisionJudges/DecisionJudgesContext";
import PropTypes from "prop-types";
import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useWatch } from "react-hook-form";
import Iconify from "src/components/iconify";
import { ShowComponent } from "src/components/show/ShowComponent";
import ResizablePanels from "src/components/resizablePanels/ResizablePanels";
import { activeTaskCompositeMapping } from "src/sections/tasks/taskEvalMapping";
import TaskFilterBar from "src/sections/tasks/components/TaskFilterBar";
import { buildApiFilterArray } from "src/sections/tasks/components/TaskLivePreview";
import { ROW_TYPE_LABELS } from "src/utils/constants";
import {
  useEvalDetail,
  useUpdateEval,
} from "src/sections/evals/hooks/useEvalDetail";
import {
  useEvalVersions,
  useCreateEvalVersion,
} from "src/sections/evals/hooks/useEvalVersions";
import InstructionEditor from "src/sections/evals/components/InstructionEditor";
import LLMPromptEditor from "src/sections/evals/components/LLMPromptEditor";
import {
  judgeModelSupportsParams,
  pickJudgeModelParams,
} from "src/sections/evals/utils/judgeModelParams";
import CodeEvalEditor from "src/sections/evals/components/CodeEvalEditor";
import OutputTypeConfig from "src/sections/evals/components/OutputTypeConfig";
import FewShotExamples from "src/sections/evals/components/FewShotExamples";
import JevOutputConfig from "src/sections/evals/components/JevOutputConfig";
import {
  hasExtraJevMessages,
  orderChoiceScores,
} from "src/sections/evals/utils/jevMapping";
import useDecisionBinding, {
  normalizeDecisionOutput,
} from "./useDecisionBinding";
import {
  decisionQuestionType,
  isNativeJevModel,
} from "src/sections/evals/utils/decisionModels";
import { withoutInstructions } from "src/sections/common/DecisionJudges/decisionModels";
import { useCompositeDetail } from "src/sections/evals/hooks/useCompositeEval";
import { useCompositeChildrenInputs } from "src/sections/evals/hooks/useCompositeChildrenKeys";
import { usesWeights } from "src/sections/common/EvalTypes/compositeModel";
import DatasetTestMode from "src/sections/evals/components/DatasetTestMode";
import TracingTestMode from "src/sections/evals/components/TracingTestMode";
import SimulationTestMode from "src/sections/evals/components/SimulationTestMode";
import CreateSimulationPreviewMode from "src/sections/evals/components/CreateSimulationPreviewMode";
import TestPlayground from "src/sections/evals/components/TestPlayground";
import VersionBadge from "src/sections/evals/components/VersionBadge";
import { RECORDED_VERSION_TOOLTIP } from "src/sections/evals/Helpers/evalVersionCopy";
import EvalTypeBadge from "src/sections/evals/components/EvalTypeBadge";
import {
  isTypedEvalType,
  typedOwnJudgeOf,
} from "src/sections/common/EvalTypes/typedEvalTypes";
import TypedEvalBindingConfig from "src/sections/common/EvalTypes/TypedEvalBindingConfig";
import { useEvalPickerContext } from "./context/EvalPickerContext";
import CompositeChildParams from "./CompositeChildParams";
import CodeParamList from "./CodeParamList";
import useMappedCodeParams from "./hooks/useMappedCodeParams";
import { isEvalTemplateReadOnly } from "./evalReadOnly";
import {
  applyCompositeWeightChange,
  commitCompositeWeightBlur,
  displayCompositeWeightValue,
} from "./compositeWeightInput";
import {
  getEvalCode,
  getEvalCodeLanguage,
  getEvalConfigParamsDesc,
  getEvalFunctionParamsSchema,
  getEvalRequiredKeys,
  normalizeEvalPickerEval,
} from "./evalPickerValue";
import { getEvalBaseName } from "src/sections/common/EvaluationDrawer/common";
import { readInstanceDescription } from "src/sections/develop-detail/Common/EvaluationConfigure/instanceDescription";
import {
  canonicalEntries,
  extractVariablesFromMessages,
} from "src/utils/utils";
import { format } from "date-fns";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import {
  buildEvalTemplateConfig,
  buildCompositeSourceModeProps,
  buildDataInjection,
  contextOptionsForRowType,
  defaultExperimentEvalName,
  mergeCodeFunctionParamsSchema,
  splitCodeEvaluateParams,
  getSourceModeVariables,
  hasNonEmptyPromptMessage,
  hostContextDefaults,
  sendableContextOptions,
  templatePassThreshold,
} from "./evalPickerConfigUtils";
import RequiredMark from "src/components/RequiredMark";
import AllowNaSwitch from "./AllowNaSwitch";
import {
  DEFAULT_VERSION_RUNS_LINE,
  versionChoiceFor,
} from "./versionPickHosts";
import {
  bindingContextOptions,
  bindingErrorLocalizerOf,
  bindingRunConfigOf,
  buildBindingSavePayload,
  buildBindingVersionConfig,
  reconcileBindingSave,
  savedCompositeWeightsOf,
  storedBindingPayload,
} from "./bindingSavePayload";
import useJuryDatasetInputs, {
  withJuryInputs,
} from "src/sections/evals/jury/useJuryDatasetInputs";
import {
  allowNaApplies,
  stripLaunchAllowNa,
  versionPinOf,
} from "./allowNaModel";
import ContentSkeleton from "src/components/content-skeleton";

const ERROR_LOCALIZER_LOCKED_TOOLTIP =
  "Error Localization isn't enabled for this workspace.";

const build_tools_payload = (selected_tools) =>
  (selected_tools || []).reduce((acc, tool_name) => {
    if (tool_name) acc[tool_name] = true;
    return acc;
  }, {});

// ── Main Component ──

const SOURCE_LABELS = {
  dataset: "Dataset",
  experiment: "Dataset",
  tracing: "Tracing",
  simulation: "Simulation",
  task: "Task",
  custom: "Custom",
  composite: "Composite",
};

// Hosts whose edit of a saved eval goes through edit_and_run_user_eval.
const RENAMEABLE_EDIT_SOURCES = new Set(["dataset"]);

const SOURCE_NAME_SLUGS = {
  dataset: "dataset",
  experiment: "experiment",
  "run-experiment": "experiment",
  optimization: "optimization",
  "run-optimization": "optimization",
  workbench: "workbench",
  simulation: "simulation",
  "create-simulate": "simulation",
  task: "task",
  composite: "composite",
};

// Hosts whose drawer saves an edited binding through edit_and_run_user_eval
// (EvaluationDrawer's edit branch). There a present pinned_version_id is a
// pure version selection, so an edited user-eval definition must leave
// versionId unset to keep the create-version update.
const CREATE_VERSION_EDIT_HOSTS = new Set([
  "dataset",
  "run-optimization",
  "experiment",
]);

const getEvalPromptText = (evalData, config = {}) =>
  evalData?.instructions || config?.rule_prompt || "";

// A saved version's prompt as the editor shows it once the version loads:
// its rule prompt, its messages (the rule prompt as the System message when
// it saved none) and its few-shot examples.
const savedPromptOf = (config = {}, criteria = "") => {
  const ruleText = config?.rule_prompt || criteria || "";
  return {
    instructions: ruleText,
    messages:
      config?.messages?.length > 0
        ? config.messages
        : [{ role: "system", content: ruleText }],
    fewShotExamples: Array.isArray(config?.few_shot_examples)
      ? config.few_shot_examples
      : [],
  };
};

const promptTurnsKey = (turns) =>
  JSON.stringify((turns || []).map((m) => [m?.role || "", m?.content || ""]));

const fewShotKey = (examples) =>
  JSON.stringify((examples || []).map((e) => e?.id ?? e));

// The model's name as the model selector shows it.
const TURING_MODEL_NAMES = {
  turing_large: "Turing Large",
  turing_small: "Turing Small",
  turing_flash: "Turing Flash",
};
const modelDisplayNameOf = (model) =>
  TURING_MODEL_NAMES[model] ||
  Object.entries(TURING_MODEL_NAMES).find(([value]) =>
    value.endsWith(`_${model}`),
  )?.[1] ||
  model;

// The dialog Add (or Update) opens when the loaded version's prompt or
// model was changed here. `version` is the header's label ("V4"); `action`
// is "add", or "update" when editing a saved evaluation.
const PINNED_EDIT_COPY = {
  title: {
    prompt: (version) => `Your prompt edits aren't in ${version}`,
    model: (version) => `Your model change isn't in ${version}`,
    both: (version) => `Your prompt and model changes aren't in ${version}`,
  },
  body: (version) => `${version} runs the prompt and model it was saved with.`,
  save: {
    add: "Save as new version and add",
    update: "Save as new version and update",
  },
  saveLine: {
    add: "Saves your changes as a new version and adds the evaluation with that version.",
    update:
      "Saves your changes as a new version and updates the evaluation to that version.",
  },
  asSaved: {
    add: (version) => `Add ${version} as saved`,
    update: (version) => `Update with ${version} as saved`,
  },
  asSavedLine: (version, model) =>
    `Uses ${version}'s own prompt and its model, ${model}. Your changes are discarded.`,
  systemNote: "System evaluations cannot be saved as a new version.",
  // Where the host chooses no version: a version saved here does not become
  // the default, but the save also writes the evaluation's current settings,
  // which every host that chooses no version runs.
  defaultBody: (version) => `${version} keeps the prompt it was saved with.`,
  defaultSaveLine: () =>
    "Saves your changes as a new version. The evaluation then runs with these settings wherever no version is chosen and no prompt of its own was saved.",
  cancel: "Cancel",
};

// The judge model a reopened binding shows (edit mode). The model saved in
// the binding's own run config comes first. A binding's run config also
// carries the template's config, model included, so a run config model that
// is only the template's own does not replace the model the binding names
// on the eval list. That list model is shown in its full form: a bare Turing
// suffix ("small") the list sometimes returns maps back to the full model it
// stands for (a Turing model, or one the run config or the detail names), so
// the chip and the save keep the same model.
const savedBindingModelOf = (
  evalData,
  { runConfigModel, templateModel, known = [] } = {},
) => {
  if (runConfigModel && runConfigModel !== templateModel) return runConfigModel;
  const m = evalData?.model ?? evalData?.selectedModel ?? null;
  if (!m || typeof m !== "string") return null;
  const full = [...FAGI_MODEL_VALUES, ...known].find(
    (v) => typeof v === "string" && (v === m || v.endsWith(`_${m}`)),
  );
  return full ?? m;
};

// A decision judge saved with the earlier question editor kept its question
// as config.decision and named a Jev model "typesafe/<model>". It reopens
// with that question, as the same Jev model.
const savedDecisionMappingOf = (config) =>
  config?.jev_mapping || withoutInstructions(config?.decision) || {};
const reopenedModelOf = (model) => {
  const bare =
    typeof model === "string"
      ? model.match(/^typesafe\/(jev-[^/]+)$/)?.[1]
      : null;
  return bare && isNativeJevModel(bare) ? bare : model;
};

// The pass bar a saved binding carries in its run config. A run applies it
// before the bar of the version it runs (resolve_pass_threshold).
const savedBindingBarOf = (evalData) => {
  const runConfig =
    evalData?.run_config ||
    evalData?.runConfig ||
    evalData?.config?.run_config ||
    {};
  const bar = Number(runConfig.pass_threshold ?? runConfig.passThreshold);
  return runConfig.pass_threshold == null && runConfig.passThreshold == null
    ? null
    : Number.isFinite(bar)
      ? bar
      : null;
};

// The question a decision model is asked, in the words the person reads; the
// evaluation's output type sets it.
const DECISION_QUESTION_TYPES = {
  noul: "Yes / no · the probability of yes (noul)",
  choice: "One label from a list",
  score: "A score on ordered rubric levels",
};

const EvalPickerConfigFull = ({
  evalData,
  onBack,
  onSave: onSaveSelection,
  isSaving,
  progress = null,
  primaryLabel = null,
  showClose = false,
}) => {
  // Fail closed while capabilities load (both flags true) so gated controls
  // never flash as available before the fetch resolves.
  const { locked: fagiLocked, isLoading: capsLoading } = useFeatureLocked(
    CAPABILITY.TURING_MODELS,
  );
  const { locked: agentEvalLocked, isLoading: agentCapsLoading } =
    useFeatureLocked(CAPABILITY.AGENTIC_EVAL);
  const { isLoading: deploymentLoading } = useDeploymentMode();
  const errorLocalizerAvailable = useErrorLocalizationAvailable();
  // Confirmed denial (loaded AND not allowed) — seed the model default raw and
  // only strip it here, never off `locked` (true while loading), so entitled
  // users keep "turing_large" through the fetch.
  const fagiModelsDenied = fagiLocked && !capsLoading;
  const {
    source,
    sourceId,
    sourceColumns,
    excludeModels,
    extraColumns,
    sourceRowType,
    sourcePreviewData,
    isEditMode,
    requiredColumnId,
    onFiltersChange,
    sourceTimeWindow,
    filterForm: localFilterForm,
    onClose,
    requireInputs,
    defaultContextOptions,
    hasEarlierResults,
    existingEvals,
    takenEvalNames,
  } = useEvalPickerContext();
  const bindingEdit = isEditMode && CREATE_VERSION_EDIT_HOSTS.has(source);
  const normalizedEvalData = useMemo(
    () => normalizeEvalPickerEval(evalData),
    [evalData],
  );
  const onSave = (payload) =>
    onSaveSelection(classicExperimentEvalSelection(payload, source));
  const templateId =
    evalData?.templateId || evalData?.template_id || evalData?.id;
  // ── Data (same hooks as EvalDetailPage) ──
  const {
    data: fullEval,
    isLoading,
    isError,
    refetch: refetchTemplate,
  } = useEvalDetail(templateId);
  const normalizedFullEval = useMemo(
    () => normalizeEvalPickerEval(fullEval),
    [fullEval],
  );
  const isComposite =
    (normalizedFullEval?.templateType || normalizedEvalData?.templateType) ===
    "composite";
  // "pick", "default only" or none (versionPickHosts.js).
  const versionChoice = versionChoiceFor(source, {
    editingBinding: bindingEdit,
    isComposite,
  });
  const {
    data: versionsData,
    isLoading: versionsLoading,
    isError: versionsError,
    refetch: refetchVersions,
  } = useEvalVersions(templateId);
  const versions = useMemo(() => versionsData?.versions || [], [versionsData]);
  const updateEval = useUpdateEval(templateId, { isDraft: true });
  const createVersion = useCreateEvalVersion(templateId);

  // ── Editable state (mirrors EvalDetailPage) ──
  const [selectedVersionId, setSelectedVersionId] = useState(
    evalData?.pinned_version_id ?? evalData?.pinnedVersionId ?? null,
  );
  const [instructions, setInstructions] = useState("");
  const [code, setCode] = useState("");
  const [codeLanguage, setCodeLanguage] = useState("python");
  const [model, setModel] = useState("turing_large");
  // Drop the seeded Turing default only once denial is confirmed, so entitled
  // users keep it through the capabilities fetch (and any config load).
  useEffect(() => {
    if (fagiModelsDenied && FAGI_MODEL_VALUES.has(model)) setModel("");
  }, [fagiModelsDenied, model]);
  const [openModelMenuSignal, setOpenModelMenuSignal] = useState(0);
  const [outputType, setOutputType] = useState("pass_fail");
  const [passThreshold, setPassThreshold] = useState(0.5);
  // W1-4: the judge may answer N/A on this eval (config.allow_na), seeded
  // from the card's saved config (a reopened card hands it over as
  // run_config), else the binding's, else the template's; the populate
  // effects below re-seed it once the template's detail arrives.
  const [allowNa, setAllowNa] = useState(
    Boolean(
      evalData?.run_config?.allow_na ??
        evalData?.bindingConfig?.allow_na ??
        evalData?.config?.allow_na ??
        fullEval?.config?.allow_na,
    ),
  );
  const [choiceScores, setChoiceScores] = useState({});
  // Why the choices on screen cannot be saved (OutputTypeConfig).
  const [choiceError, setChoiceError] = useState("");
  const [decisionMapping, setDecisionMapping] = useState({});
  const [multiChoice, setMultiChoice] = useState(false);
  const [messages, setMessages] = useState([{ role: "system", content: "" }]);
  const [fewShotExamples, setFewShotExamples] = useState([]);
  const [templateFormat, setTemplateFormat] = useState("mustache");
  // Runtime-override state surfaced via ModelSelector's + button. These
  // flow through to the `run_config` block of the save payload and become
  // per-dataset-attachment overrides on the UserEvalMetric.
  const [agentMode, setAgentMode] = useState("agent");
  const [useInternet, setUseInternet] = useState(false);
  const [summaryType, setSummaryType] = useState("concise");
  const [connectorIds, setConnectorIds] = useState([]);
  const [knowledgeBaseIds, setKnowledgeBaseIds] = useState([]);
  const [contextOptions, setContextOptions] = useState(["variables_only"]);
  const [errorLocalizerEnabled, setErrorLocalizerEnabled] = useState(false);
  // Judge model generation parameters (temperature, max_tokens) in backend
  // snake_case, or null when the user has set none. Null must never reach
  // the save payload — partial/undefined values would land in run_config
  // and override the judge's defaults.
  const [modelParams, setModelParams] = useState(null);
  const errorLocalizerActive =
    errorLocalizerEnabled && !agentEvalLocked && errorLocalizerAvailable;
  // Name for the UserEvalMetric — defaults to template name, user can customise
  const [enteredName, setEvalName] = useState("");
  // The name is part of what makes two runs' scores comparable, so an eval
  // added to an experiment starts with the name the experiment wizard gives
  // it, until the user types another.
  const namedLikeWizard = source === "experiment" && !isEditMode;
  const [nameEdited, setNameEdited] = useState(false);
  const evalName =
    namedLikeWizard && !nameEdited && fullEval
      ? defaultExperimentEvalName(
          fullEval.name ||
            normalizedEvalData?.name ||
            getEvalBaseName(fullEval),
          [...takenEvalNames, ...existingEvals.map((e) => e?.name)],
        )
      : enteredName;
  // Instance note on UserEvalMetric.config.description. Only dataset bindings
  // have this field; other hosts keep their config free of a blank key.
  const showInstanceDescription = source === "dataset";
  const [evalDescription, setEvalDescription] = useState("");
  // A saved eval can be renamed only where its edit saves through
  // edit_and_run_user_eval, which validates the name and renames the eval's
  // columns with it. Other hosts drop the name on edit or rename the eval
  // without its columns, so the name stays locked there.
  const nameLocked = isEditMode && !RENAMEABLE_EDIT_SOURCES.has(source);
  const [dataReady, setDataReady] = useState(false);
  const [hydratedVersionId, setHydratedVersionId] = useState(undefined);
  const [isDirty, setIsDirty] = useState(false);
  // Add with an edited prompt on a selected version asks first; the add
  // that follows the choice waits for that version to be selected.
  const [pinnedEditPromptOpen, setPinnedEditPromptOpen] = useState(false);
  const [addWhenVersionSelected, setAddWhenVersionSelected] = useState(null);
  const [promptResetCount, setPromptResetCount] = useState(0);
  // W1-3: a reopened card keeps its version pin ("latest" or "v3", saved
  // as config.version_pin or config.run_config.version_pin), selected once
  // the template's versions load.
  const simulationRunConfig =
    source === "simulation" ? bindingRunConfigOf(evalData) : null;
  const savedPin =
    evalData?.run_config?.version_pin ??
    evalData?.config?.run_config?.version_pin ??
    evalData?.config?.version_pin ??
    simulationRunConfig?.version_pin ??
    null;
  const savedRunConfigPinId =
    evalData?.run_config?.pinned_version_id ??
    evalData?.config?.run_config?.pinned_version_id ??
    simulationRunConfig?.pinned_version_id ??
    null;
  const [versionSelectionChanged, setVersionSelectionChanged] = useState(false);
  useEffect(() => {
    const byPin =
      savedPin === "latest"
        ? "latest"
        : savedPin
          ? versions.find((v) => `v${v.version_number}` === savedPin)?.id ??
            null
          : savedRunConfigPinId;
    const offered =
      source !== "simulation" ||
      (byPin === "latest"
        ? versions.length > 0
        : versions.some((v) => v.id === byPin));
    const pinned = Object.prototype.hasOwnProperty.call(
      evalData || {},
      "pinned_version_id",
    )
      ? evalData.pinned_version_id
      : Object.prototype.hasOwnProperty.call(evalData || {}, "pinnedVersionId")
        ? evalData.pinnedVersionId
        : offered
          ? byPin
          : null;
    if (pinned && !selectedVersionId && !isDirty && !versionSelectionChanged) {
      setSelectedVersionId(pinned);
    }
  }, [
    evalData?.pinned_version_id,
    evalData?.pinnedVersionId,
    savedPin,
    savedRunConfigPinId,
    source,
    versions,
    selectedVersionId,
    isDirty,
    versionSelectionChanged,
  ]);
  const [isTesting, setIsTesting] = useState(false);
  const [testPassed, setTestPassed] = useState(false);
  const [testError, setTestError] = useState(null);
  const [sourceReady, setSourceReady] = useState(false);
  const [sourceBlocker, setSourceBlocker] = useState("");
  const handleReadinessChange = useCallback(
    ({ message }) => setSourceBlocker(message),
    [],
  );
  const [promptMessageError, setPromptMessageError] = useState("");
  const [sourceMapping, setSourceMapping] = useState(
    () => evalData?.mapping || {},
  );
  // Readiness reports describe the currently visible schema, not user edits.
  // In particular, a warm partial schema must not replace a saved binding.
  const [taskPathEdits, setTaskPathEdits] = useState({});
  const rememberTaskPath = useCallback((key, path) => {
    setTaskPathEdits((prev) => ({ ...prev, [key]: path }));
  }, []);
  const sourceRef = useRef(null);
  const locallySavedVersion = useRef(null);
  const [initialBindingDraft, setInitialBindingDraft] = useState(null);
  const [storedVersionConfig, setStoredVersionConfig] = useState(null);
  const [savedBindingPayload, setSavedBindingPayload] = useState(null);
  const [savedVersionBaseline, setSavedVersionBaseline] = useState(null);
  const [baselineCandidate, setBaselineCandidate] = useState(null);
  const [hydrationInputs, setHydrationInputs] = useState(null);
  const hydrationReady =
    Boolean(fullEval) &&
    !isLoading &&
    !capsLoading &&
    !agentCapsLoading &&
    !deploymentLoading;
  const hydrationAccess = `${fagiLocked}:${agentEvalLocked}:${errorLocalizerAvailable}`;
  const defaultVersion = versions.find((v) => v.is_default) ?? null;
  const storedPinReference = Object.hasOwn(evalData || {}, "pinned_version_id")
    ? evalData.pinned_version_id
    : Object.hasOwn(evalData || {}, "pinnedVersionId")
      ? evalData.pinnedVersionId
      : savedPin;
  const selectedVersion =
    selectedVersionId === locallySavedVersion.current?.id
      ? locallySavedVersion.current
      : selectedVersionId === "latest"
        ? versions[0]
        : versions.find((v) => v.id === selectedVersionId);
  const versionReady =
    Boolean(versionsData) &&
    !versionsLoading &&
    (!storedPinReference || Boolean(selectedVersionId && selectedVersion));
  // Where the host runs its template's default version whatever is picked
  // (and the template has one), the run uses that version's prompt and the
  // binding's own model. A binding's stored pin stays selected, so the save
  // keeps it, but the editor loads the default version. A version saved here
  // takes over, so its save goes on as on every host.
  const runsDefaultVersion =
    versionChoice === "default only" && Boolean(defaultVersion);
  const loadedVersion =
    runsDefaultVersion && selectedVersion && !versionSelectionChanged
      ? defaultVersion
      : selectedVersion;
  const selectedBaseConfig = useMemo(
    () =>
      loadedVersion
        ? loadedVersion.config_snapshot || loadedVersion.configSnapshot || {}
        : fullEval?.config || evalData?.config || {},
    [loadedVersion, fullEval, evalData],
  );

  const localFormFilters = useWatch({
    control: localFilterForm.control,
    name: "filters",
  });
  const localApiFilters = useMemo(
    () =>
      buildApiFilterArray(
        localFormFilters,
        sourceTimeWindow?.startDate,
        sourceTimeWindow?.endDate,
      ),
    [localFormFilters, sourceTimeWindow?.startDate, sourceTimeWindow?.endDate],
  );

  const handleSourceReadyChange = useCallback((ready, mapping) => {
    setSourceReady(ready);
    if (mapping) setSourceMapping(mapping);
  }, []);

  // Dataset columns for autocomplete in editors
  const [datasetColumns, setDatasetColumns] = useState([]);
  const [datasetJsonSchemas, setDatasetJsonSchemas] = useState({});
  const [codeParams, setCodeParams] = useState({});
  const handleColumnsLoaded = useCallback((cols, jsonSchemas) => {
    setDatasetColumns(cols || []);
    setDatasetJsonSchemas(jsonSchemas || {});
  }, []);
  // The mapped columns' data types. A decision model reads text and JSON, so
  // its validator checks these beside the template's input types.
  const mappedColumnTypes = useMemo(() => {
    const out = {};
    Object.entries(sourceMapping || {}).forEach(([variable, ref]) => {
      if (!ref) return;
      const id = String(ref).split(/[.[]/)[0];
      const col = (datasetColumns || []).find(
        (c) => c?.id === id || c?.name === id,
      );
      if (col?.data_type) out[variable] = col.data_type;
    });
    return out;
  }, [sourceMapping, datasetColumns]);

  const storedFunctionParamsSchema =
    getEvalFunctionParamsSchema(normalizedFullEval);
  const configParamsDesc = getEvalConfigParamsDesc(normalizedFullEval);

  const handleCodeParamChange = useCallback((key, value) => {
    setCodeParams((prev) => ({ ...prev, [key]: value }));
  }, []);

  // Derived
  const evalType =
    normalizedFullEval?.evalType || normalizedEvalData?.evalType || "llm";
  // The evaluator the template runs. Empty when unknown.
  const evalTypeId = normalizedFullEval?.config?.evalTypeId || "";
  const isSystemEval = normalizedFullEval?.owner === "system";
  // User code evals: static params come from the live signature (what the
  // backend stores on save), so a renamed or removed param updates at once.
  const ownCode = evalType === "code" && !isSystemEval ? code : "";
  const ownCodeSplit = useMemo(
    () => splitCodeEvaluateParams(ownCode, codeLanguage),
    [ownCode, codeLanguage],
  );
  const functionParamsSchema = useMemo(
    () =>
      ownCodeSplit.parsed
        ? mergeCodeFunctionParamsSchema(
            ownCodeSplit,
            storedFunctionParamsSchema,
          )
        : storedFunctionParamsSchema,
    [ownCodeSplit, storedFunctionParamsSchema],
  );
  const { mappedParams, setParamMapped, sentMapping } = useMappedCodeParams({
    configParams: ownCodeSplit.configParams,
    savedMapping: evalData?.mapping,
    mapping: sourceMapping,
  });
  // Registered functions run in the backend, not in the custom-code sandbox.
  // Their schema parameters are editable, but they have no user-authored code.
  const functionTypeId = fullEval?.config?.eval_type_id;
  const isRegisteredFunction =
    isSystemEval &&
    evalType === "code" &&
    !!functionTypeId &&
    functionTypeId !== "CustomCodeEval";
  // What gets saved: a host default never reaches an eval that cannot read it.
  const sentContextOptions = useMemo(
    () =>
      sendableContextOptions(
        contextOptions,
        defaultContextOptions,
        evalType,
        model,
      ),
    [contextOptions, defaultContextOptions, evalType, model],
  );
  const decision = useDecisionBinding({
    model,
    evalType,
    outputType,
    choiceScores,
    mapping: decisionMapping,
    multiChoice,
    messages: evalType === "llm" ? messages : [],
    isComposite,
    instructions,
    inputDataTypes: [fullEval?.input_data_types, mappedColumnTypes],
    config: {
      ...(fullEval?.config || {}),
      agent_mode: evalType === "agent" ? agentMode : undefined,
      check_internet: useInternet,
      few_shot_examples: fewShotExamples,
      ...(evalType === "agent"
        ? {
            tools: build_tools_payload(connectorIds),
            knowledge_bases: knowledgeBaseIds,
            data_injection: buildDataInjection(sentContextOptions),
          }
        : {}),
    },
  });
  const decisionRunConfig = useMemo(
    () =>
      decision.active
        ? {
            ...decision.payload,
            model,
            output_type: {
              pass_fail: "Pass/Fail",
              percentage: "score",
              deterministic: "choices",
            }[normalizeDecisionOutput(outputType)],
            choice_scores: choiceScores,
            choices: Object.keys(choiceScores || {}),
            pass_threshold: passThreshold,
            multi_choice: multiChoice,
            agent_mode: evalType === "agent" ? agentMode : "quick",
            check_internet: useInternet,
            few_shot_examples: fewShotExamples,
            messages: evalType === "llm" ? messages : [],
            ...(evalType === "agent"
              ? {
                  tools: build_tools_payload(connectorIds),
                  knowledge_bases: knowledgeBaseIds,
                  data_injection: buildDataInjection(sentContextOptions),
                }
              : {}),
          }
        : undefined,
    [
      decision.active,
      decision.payload,
      model,
      outputType,
      choiceScores,
      passThreshold,
      multiChoice,
      evalType,
      agentMode,
      useInternet,
      fewShotExamples,
      messages,
      connectorIds,
      knowledgeBaseIds,
      sentContextOptions,
    ],
  );
  const decisionQuestionLabel =
    DECISION_QUESTION_TYPES[
      decisionQuestionType(normalizeDecisionOutput(outputType))
    ];
  // Composite metadata + per-binding weight overrides. Loaded lazily via
  // `useCompositeDetail` only when the selected template is composite so
  // single-eval picks don't pay the round-trip cost. `compositeChildWeights`
  // is the state that flows into `composite_weight_overrides` on save.
  const compositeQuery = useCompositeDetail(templateId, isComposite);
  const compositeDetail = compositeQuery.data;
  const compositeError = compositeQuery.isError;
  const refetchComposite = compositeQuery.refetch;
  const taskComposite = source === "task" && isComposite;
  const childInputs = useCompositeChildrenInputs(compositeDetail?.children, {
    taskComposite,
  });
  // Until every child is read, "all variables mapped" covers only some of them.
  const childInputsPending =
    isComposite && !taskComposite && Boolean(childInputs.isLoading);
  const childInputsFailed =
    taskComposite && (compositeQuery.isError || childInputs.isError);
  const refreshingInputs =
    taskComposite &&
    (compositeQuery.isPending ||
      compositeQuery.isFetching ||
      compositeQuery.isPaused ||
      childInputs.isLoading);
  const schemaBlocker = childInputsFailed
    ? "Failed to load child evaluation inputs."
    : refreshingInputs
      ? "Loading child evaluation inputs."
      : taskComposite && childInputs.unknown
        ? "Cannot determine child inputs. Check the child entry point or declare its required keys."
        : "";
  // Keep the editor (and its typed paths) mounted with the last complete
  // schema during background refreshes. Never submit using that stale schema.
  const lastSchema = useRef(null);
  useEffect(() => {
    if (taskComposite && !schemaBlocker) lastSchema.current = childInputs;
  }, [taskComposite, schemaBlocker, childInputs]);
  const hasUsableSchema =
    lastSchema.current ||
    (Array.isArray(compositeDetail?.children) && childInputs.hasData);
  const visibleSchema = (schemaBlocker && lastSchema.current) || childInputs;
  const compositeUnionKeys = visibleSchema.keys;
  const retrySchema = () => {
    if (compositeQuery.isError) compositeQuery.refetch();
    childInputs.retry?.();
  };
  const [compositeChildWeights, setCompositeChildWeights] = useState({});
  const [compositeWeightDrafts, setCompositeWeightDrafts] = useState({});
  const [compositeReady, setCompositeReady] = useState(false);
  const hydrateCompositeWeights = useCallback((children) => {
    if (!Array.isArray(children)) return;
    const weights = {};
    children.forEach((c) => {
      if (c?.child_id != null) weights[c.child_id] = c.weight ?? 1;
    });
    setCompositeChildWeights(weights);
    setCompositeWeightDrafts({});
  }, []);
  const compositePopulatedRef = useRef(false);
  useEffect(() => {
    if (!isComposite) return;
    if (!compositeDetail) return;
    // In edit mode, wait for evalData so saved overrides aren't missed
    if (isEditMode && !evalData) return;
    if (compositePopulatedRef.current) return;
    // Start from template child weights, then overlay saved per-binding overrides
    const initial = {};
    (compositeDetail.children || []).forEach((c) => {
      if (c?.child_id != null) {
        initial[c.child_id] = c.weight != null ? c.weight : 1.0;
      }
    });
    const saved = savedCompositeWeightsOf(evalData) || {};
    Object.entries(saved).forEach(([childId, w]) => {
      if (w != null) initial[childId] = w;
    });
    setCompositeChildWeights(initial);
    setCompositeReady(true);
    compositePopulatedRef.current = true;
  }, [isComposite, compositeDetail, evalData]);
  // Configuring a per-dataset attachment (UserEvalMetric) — NOT editing the
  // underlying template itself. Lock-down policy:
  //   - System evals: instructions + output_type category are READ-ONLY.
  //                   Model / + menu / scoring settings (within the type) are editable
  //                   and saved as runtime overrides in config.run_config.
  //   - User evals:   full editing, BUT the output_type category is also locked
  //                   (you can't switch pass_fail → scoring after template creation
  //                   — that's a versioning concern). Scoring settings still editable.
  const isTemplateReadOnly = isEvalTemplateReadOnly(
    normalizedFullEval,
    normalizedEvalData,
    fullEval,
    evalData,
  );
  const isInstructionsReadOnly = isTemplateReadOnly;
  const isOutputTypeCategoryLocked = true; // locked for both system and user
  const currentVersion =
    normalizedFullEval?.currentVersion ||
    normalizedEvalData?.currentVersion ||
    "V1";
  const loadedVersionNumber =
    loadedVersion?.version_number ?? loadedVersion?.versionNumber ?? null;
  // The version being configured: the loaded one, else the current one.
  const configuredVersion = loadedVersionNumber
    ? `V${loadedVersionNumber}`
    : currentVersion;
  // The header names the version that runs. Where the host runs its default
  // version whatever is picked, that is the default version; a stored pin
  // stays in the data and is not named there.
  const shownVersion =
    versionChoice === "default only"
      ? defaultVersion
        ? `V${defaultVersion.version_number}`
        : currentVersion
      : configuredVersion;
  // The confirm names the version that runs: the header's version where the
  // default version runs, else the version being configured.
  const confirmVersion = runsDefaultVersion ? shownVersion : configuredVersion;
  // A selected version runs the prompt it was saved with, so an edit to that
  // prompt here would not run. Latest is saved as the newest version (its
  // prompt is versions[0]'s); only no selection runs the live evaluation.
  const pinsSpecificVersion = Boolean(
    versionPinOf(selectedVersionId, versions).versionPin,
  );
  const savedPrompt = useMemo(
    () => savedPromptOf(selectedBaseConfig, loadedVersion?.criteria),
    [selectedBaseConfig, loadedVersion],
  );
  // Where the default version runs, a reopened binding loads that version's
  // settings with the binding's own settings laid over them, as the version
  // load does. A decision model's binding keeps its prompt turns there, and
  // they are what the editor shows. Unchanged from what loaded is no edit.
  const loadedPrompt = useMemo(
    () =>
      runsDefaultVersion && isEditMode && !versionSelectionChanged
        ? savedPromptOf(
            {
              ...selectedBaseConfig,
              ...(evalData?.bindingConfig || evalData?.binding_config || {}),
              ...bindingRunConfigOf(evalData),
            },
            loadedVersion?.criteria,
          )
        : null,
    [
      runsDefaultVersion,
      isEditMode,
      versionSelectionChanged,
      selectedBaseConfig,
      evalData,
      loadedVersion,
    ],
  );
  // The version's own model runs for a pinned run (when it names one).
  const versionModel = loadedVersion?.model || selectedBaseConfig?.model || "";
  const checksPinnedEdits =
    pinsSpecificVersion &&
    !isComposite &&
    (evalType === "llm" || evalType === "agent");
  const promptDiffersFrom = (prompt) =>
    instructions !== prompt.instructions ||
    (evalType === "llm" &&
      (promptTurnsKey(messages) !== promptTurnsKey(prompt.messages) ||
        fewShotKey(fewShotExamples) !== fewShotKey(prompt.fewShotExamples)));
  // A system evaluation's prompt is read-only; its model can still change.
  // Where the default version runs, an LLM judge with a decision model saves
  // its prompt turns in the binding's own run settings, and they run, so an
  // edit to them asks nothing.
  const pinnedPromptEdited =
    checksPinnedEdits &&
    !isSystemEval &&
    !(runsDefaultVersion && decision.active && evalType === "llm") &&
    promptDiffersFrom(savedPrompt) &&
    (!loadedPrompt || promptDiffersFrom(loadedPrompt));
  // Where the default version runs, the model that runs is the binding's
  // own, so a model change runs as saved and asks nothing.
  const pinnedModelChanged =
    checksPinnedEdits &&
    !runsDefaultVersion &&
    Boolean(versionModel) &&
    model !== versionModel;
  const pinnedEditKind =
    pinnedPromptEdited && pinnedModelChanged
      ? "both"
      : pinnedPromptEdited
        ? "prompt"
        : pinnedModelChanged
          ? "model"
          : null;
  const pinnedEditAction = isEditMode ? "update" : "add";

  // Extract variables for the mapping panel. Priority:
  //   1. Composite: union of each child's required_keys (backend populates
  //      these on `CompositeDetailResponse.children[].required_keys`).
  //   2. required_keys on the template (authoritative for system evals)
  //   3. `{{var}}` patterns in the user-edited instructions
  const variables = useMemo(() => {
    if (isComposite) {
      const union = new Set();
      (compositeDetail?.children || []).forEach((child) => {
        (child?.required_keys || []).forEach((k) => union.add(k));
      });
      // A task maps its children through its own schema (visibleSchema).
      if (!taskComposite) {
        childInputs.keys.forEach((k) => union.add(k));
        // The panel drops a saved key its variables leave out, so keep them
        // all until every child's definition is read.
        if (childInputs.isLoading) {
          Object.keys(normalizedEvalData?.mapping || {}).forEach((k) =>
            union.add(k),
          );
        }
      }
      return [...union];
    }
    const requiredKeys =
      getEvalRequiredKeys(normalizedFullEval) ||
      getEvalRequiredKeys(normalizedEvalData) ||
      [];

    if (evalType === "code") {
      const savedMapping = normalizedEvalData?.mapping || {};

      // System code evals always have the canonical
      // `evaluate(input, output, expected, context, **kwargs)` signature —
      // the real keys live in required_keys, so trust them directly and
      // never live-parse (would surface input/output/expected/context).
      if (isSystemEval) {
        if (requiredKeys.length > 0) return [...new Set(requiredKeys)];
        return ["input", "output", "expected"].filter((v) => v in savedMapping);
      }

      // User-authored code: live-parse the `def evaluate(...)` signature
      // so adding / renaming a param immediately surfaces a mapping row.
      // Fall back to saved mapping + template required_keys when the code
      // can't be parsed (non-python language, no `def evaluate`) or has not
      // loaded yet: every saved key stays, because the panel drops the rest.
      // Static params (a literal default such as `max_words=100`) are set in
      // Parameters unless they are mapped; every other named param is a
      // mapping row.
      const { mappingVars, configParams } = ownCodeSplit;
      if (mappingVars.length > 0 || configParams.length > 0) {
        const rowKeys = requiredKeys.filter((k) => !configParams.includes(k));
        return [...new Set([...mappingVars, ...mappedParams, ...rowKeys])];
      }
      return [...new Set([...Object.keys(savedMapping), ...requiredKeys])];
    }

    // System evals + Jinja mode: use static required_keys.
    // Jinja's extractJinjaVariables() only returns root names (e.g. "file")
    // not full paths (e.g. "file.code"), so requiredKeys is authoritative.
    if (
      (isSystemEval || templateFormat === "jinja") &&
      requiredKeys.length > 0
    ) {
      return [...new Set(requiredKeys)];
    }

    // User evals (mustache): prefer live extraction so mapping updates as user
    // types. For LLM evals, scan every turn (System / User / Assistant), not
    // just the System-derived instructions field.
    const templateVars =
      evalType === "llm"
        ? extractVariablesFromMessages(instructions, messages, "mustache")
        : ((instructions || "").match(/\{\{\s*([^{}]+?)\s*\}\}/g) || []).map(
            (m) => m.replace(/\{\{|\}\}/g, "").trim(),
          );
    if (templateVars.length > 0) return [...new Set(templateVars)];
    // Fallback: stored required_keys (before instructions hydrate)
    if (requiredKeys.length > 0) return [...new Set(requiredKeys)];
    return [];
  }, [
    instructions,
    messages,
    normalizedFullEval,
    normalizedEvalData,
    evalType,
    isComposite,
    isSystemEval,
    compositeDetail,
    taskComposite,
    childInputs.keys,
    childInputs.isLoading,
    templateFormat,
    ownCodeSplit,
    mappedParams,
  ]);

  const hasDataInjection = useMemo(
    () =>
      // A composite containing an agent is classified as "agent", but its
      // other children still need their explicit task inputs.
      (!taskComposite || compositeUnionKeys.length === 0) &&
      evalType === "agent" &&
      (source === "task" || source === "tracing") &&
      Array.isArray(contextOptions) &&
      contextOptions.some((o) => o && o !== "variables_only"),
    [
      evalType,
      source,
      contextOptions,
      taskComposite,
      compositeUnionKeys.length,
    ],
  );

  const savedTaskEvalUsesContext =
    isEditMode &&
    source === "task" &&
    !isComposite &&
    bindingContextOptions(bindingRunConfigOf(evalData).data_injection).some(
      (option) => option !== "variables_only",
    );

  const visibleCodeParamEntries = useMemo(() => {
    if (!functionParamsSchema) return [];
    const variableSet = new Set(Array.isArray(variables) ? variables : []);
    return canonicalEntries(functionParamsSchema).filter(
      ([key]) => !variableSet.has(key) || mappedParams.includes(key),
    );
  }, [functionParamsSchema, variables, mappedParams]);

  // Send only params the schema still declares: a value left from a renamed
  // or removed param would fail the backend's unknown-params check. A mapped
  // param has its value in the mapping.
  const sendableCodeParams = useMemo(() => {
    const declared = Object.keys(functionParamsSchema || {});
    if (declared.length === 0) return codeParams;
    const values = { ...codeParams };
    // The server fills in a default only from the evaluator's stored schema.
    // An evaluator last saved before schemas were stored has none, and its
    // code would get None instead of the default shown here.
    if (Object.keys(storedFunctionParamsSchema || {}).length === 0) {
      for (const key of ownCodeSplit.configParams) {
        if ((values[key] ?? "") === "")
          values[key] = functionParamsSchema[key].default;
      }
    }
    return Object.fromEntries(
      Object.entries(values).filter(
        ([k]) => declared.includes(k) && !mappedParams.includes(k),
      ),
    );
  }, [
    codeParams,
    functionParamsSchema,
    storedFunctionParamsSchema,
    ownCodeSplit,
    mappedParams,
  ]);

  const compositeSourceModeProps = useMemo(
    () =>
      buildCompositeSourceModeProps({
        isComposite,
        fullEval,
        compositeDetail,
        compositeChildWeights,
      }),
    [isComposite, fullEval, compositeDetail, compositeChildWeights],
  );

  // shared-edit(F68): add the saved jury's structured dataset inputs.
  const baseSourceModeVariables = useMemo(
    () =>
      getSourceModeVariables({
        isComposite: taskComposite,
        variables,
        compositeUnionKeys,
      }),
    [taskComposite, variables, compositeUnionKeys],
  );
  // hook(F68): map steps/checks through the ordinary dataset column picker.
  const juryInputs = useJuryDatasetInputs(
    templateId,
    isComposite,
    selectedVersionId,
    [],
    evalData?.bindingConfig,
    setSelectedVersionId,
    evalData?.mapping,
  );
  const sourceModeVariables = withJuryInputs(
    baseSourceModeVariables,
    juryInputs,
  );
  // shared-edit(F68): `variables` keeps a composite's saved keys while a child
  // definition is still loading, so none is pruned; the jury's inputs are
  // added only when it shows.
  const datasetModeVariables = withJuryInputs(variables, juryInputs);
  // The jury's steps and checks inputs belong to the task binding's schema
  // as well, so their paths are validated and saved with the child inputs.
  const juryInputsKey = juryInputs.join("\n");
  const taskJuryInputs = useMemo(
    () => (juryInputsKey ? juryInputsKey.split("\n") : []),
    [juryInputsKey],
  );
  const taskMapping = useMemo(() => {
    if (!taskComposite) return sourceMapping;
    return activeTaskCompositeMapping(
      withJuryInputs(childInputs.keys, taskJuryInputs),
      {
        ...evalData?.mapping,
        ...sourceMapping,
        ...taskPathEdits,
      },
    );
  }, [
    taskComposite,
    childInputs.keys,
    taskJuryInputs,
    evalData?.mapping,
    sourceMapping,
    taskPathEdits,
  ]);
  const taskMappingBlocked =
    taskComposite &&
    (Boolean(schemaBlocker) ||
      !withJuryInputs(childInputs.required, taskJuryInputs).every((key) =>
        Object.hasOwn(taskMapping, key),
      ));
  const taskRequiredVariables = useMemo(
    () =>
      taskComposite
        ? withJuryInputs(visibleSchema.required, taskJuryInputs)
        : undefined,
    [taskComposite, visibleSchema.required, taskJuryInputs],
  );

  const hasValidPromptMessages = useMemo(
    () => evalType !== "llm" || hasNonEmptyPromptMessage(messages),
    [evalType, messages],
  );
  useEffect(() => {
    if (
      !selectedVersionId ||
      !versions.length ||
      isDirty ||
      (bindingEdit && (!hydrationReady || initialBindingDraft)) ||
      locallySavedVersion.current?.id === selectedVersionId
    )
      return;
    // W1-3: Latest loads the newest version (the list is newest first).
    // Where the default version runs, the editor loads that version.
    const loadId =
      loadedVersion === defaultVersion && runsDefaultVersion
        ? defaultVersion.id
        : selectedVersionId === "latest"
          ? versions[0]?.id
          : selectedVersionId;
    const version = versions.find((v) => v.id === loadId);
    if (!version) return;

    const keepsSavedBinding = isEditMode && !versionSelectionChanged;
    const config = {
      ...(version.config_snapshot || version.configSnapshot || {}),
      ...(keepsSavedBinding
        ? evalData?.bindingConfig || evalData?.binding_config || {}
        : {}),
      ...(keepsSavedBinding ? bindingRunConfigOf(evalData) : {}),
    };
    const promptText = config.rule_prompt || version.criteria || "";
    const _type =
      normalizedFullEval?.evalType || normalizedEvalData?.evalType || "llm";

    if (_type === "code") {
      setInstructions("");
      setCode(config.code || "");
    } else {
      setInstructions(promptText);
      setCode("");
    }
    if (config.messages?.length > 0) {
      setMessages(config.messages);
    } else if (_type === "llm" && promptText) {
      setMessages([{ role: "system", content: promptText }]);
    }

    setModel(
      reopenedModelOf(
        // A version the person picked shows its own model; the saved
        // binding's model rule applies only while no version was picked.
        (keepsSavedBinding
          ? savedBindingModelOf(evalData, {
              runConfigModel: bindingRunConfigOf(evalData).model,
              templateModel: (
                version.config_snapshot ||
                version.configSnapshot ||
                {}
              ).model,
              known: [config.model, fullEval?.model],
            })
          : null) ||
          config.model ||
          version.model ||
          fullEval?.model ||
          "turing_large",
      ),
    );
    setCodeLanguage(config.language || "python");
    setCodeParams(
      evalData?.params ||
        evalData?.storedBinding?.config?.params ||
        config.params ||
        {},
    );
    if (config.output_type || config.output)
      setOutputType(
        normalizeDecisionOutput(config.output_type ?? config.output),
      );
    setDecisionMapping(savedDecisionMappingOf(config));
    // A reopened binding shows its own saved bar, the one its runs apply.
    const bar =
      (isEditMode ? savedBindingBarOf(evalData) : null) ??
      config.pass_threshold;
    if (bar != null) setPassThreshold(bar);
    if (config.choice_scores)
      setChoiceScores(
        orderChoiceScores(
          config.choice_scores,
          savedDecisionMappingOf(config).choice?.labels,
        ),
      );
    if (config.multi_choice != null) setMultiChoice(!!config.multi_choice);
    if (config.template_format) setTemplateFormat(config.template_format);
    if (Array.isArray(config.few_shot_examples))
      setFewShotExamples(config.few_shot_examples);

    if (config.agent_mode) setAgentMode(config.agent_mode);
    if (config.check_internet != null) setUseInternet(!!config.check_internet);
    const summaryVal =
      typeof config.summary === "object"
        ? config.summary?.type
        : config.summary;
    if (summaryVal) setSummaryType(summaryVal);
    setConnectorIds(
      Array.isArray(config.tools)
        ? config.tools
        : Object.keys(config.tools || {}).filter((key) => config.tools[key]),
    );
    setKnowledgeBaseIds(config.knowledge_bases || []);
    // A version saved without a context choice reads the task's own row, as the
    // evaluator does on a task before a version is chosen.
    const taskContext =
      source === "task" && config.data_injection == null
        ? contextOptionsForRowType(sourceRowType)
        : null;
    setContextOptions(
      taskContext || bindingContextOptions(config.data_injection),
    );
    setErrorLocalizerEnabled(
      isEditMode
        ? bindingErrorLocalizerOf(evalData, config.error_localizer_enabled)
        : Boolean(config.error_localizer_enabled),
    );
    // W1-4: the card's own N/A switch, else the version's.
    setAllowNa(
      Boolean(
        evalData?.run_config?.allow_na ??
          evalData?.bindingConfig?.allow_na ??
          config.allow_na ??
          fullEval?.config?.allow_na,
      ),
    );

    if (versionSelectionChanged) hydrateCompositeWeights(config.children);

    if (isEditMode) setEvalName(evalData?.name || fullEval?.name || "");
    setEvalDescription(
      isEditMode && showInstanceDescription
        ? readInstanceDescription(evalData) ||
            readInstanceDescription(normalizedEvalData)
        : "",
    );
    setIsDirty(false);
    setDataReady(true);
    setHydratedVersionId(selectedVersionId);
    setHydrationInputs({ detail: fullEval, access: hydrationAccess });
    initialLoadDone.current = true;
  }, [
    bindingEdit,
    hydrationReady,
    hydrationAccess,
    initialBindingDraft,
    selectedVersionId,
    versions,
    isDirty,
    fullEval,
    normalizedFullEval,
    normalizedEvalData,
    isEditMode,
    showInstanceDescription,
    evalData,
    versionSelectionChanged,
    loadedVersion,
    defaultVersion,
    runsDefaultVersion,
    hydrateCompositeWeights,
    source,
    sourceRowType,
  ]);

  // ── Populate from eval detail (same logic as EvalDetailPage) ──
  const initialLoadDone = useRef(false);
  useEffect(() => {
    // React Query can return cached detail first and fresh network detail next.
    // Re-hydrate while the form is still clean so fresh fields (e.g.
    // instructions/error_localizer_enabled) are not dropped.
    if (
      fullEval &&
      (!bindingEdit || (hydrationReady && !initialBindingDraft)) &&
      (!initialLoadDone.current || !isDirty) &&
      !selectedVersionId
    ) {
      // Merge template config with any saved runtime overrides from the
      // user eval (run_config). Edit mode: evalData.run_config holds the
      // previously saved model, agentMode, passThreshold, etc.
      const rawRunConfig = bindingRunConfigOf(evalData);
      const bindingConfig =
        evalData?.bindingConfig || evalData?.binding_config || {};

      const normalizedRunConfig = {
        ...rawRunConfig,
        agent_mode:
          rawRunConfig.agent_mode ??
          rawRunConfig.agentMode ??
          evalData?.agent_mode ??
          evalData?.agentMode,
        check_internet:
          rawRunConfig.check_internet ??
          rawRunConfig.checkInternet ??
          evalData?.check_internet ??
          evalData?.checkInternet,
        knowledge_bases:
          rawRunConfig.knowledge_bases ??
          rawRunConfig.knowledgeBases ??
          evalData?.knowledge_bases ??
          evalData?.knowledgeBases,
        data_injection:
          rawRunConfig.data_injection ??
          rawRunConfig.dataInjection ??
          evalData?.data_injection ??
          evalData?.dataInjection,
        template_format:
          rawRunConfig.template_format ?? rawRunConfig.templateFormat,
        few_shot_examples:
          rawRunConfig.few_shot_examples ?? rawRunConfig.fewShotExamples,
        summary: rawRunConfig.summary ?? evalData?.summary,
        tools: rawRunConfig.tools ?? evalData?.tools,
        pass_threshold:
          rawRunConfig.pass_threshold ??
          rawRunConfig.passThreshold ??
          evalData?.pass_threshold ??
          evalData?.passThreshold,
        choice_scores:
          rawRunConfig.choice_scores ??
          rawRunConfig.choiceScores ??
          evalData?.choice_scores ??
          evalData?.choiceScores,
        multi_choice:
          rawRunConfig.multi_choice ??
          rawRunConfig.multiChoice ??
          evalData?.multi_choice ??
          evalData?.multiChoice,
        params: rawRunConfig.params ?? evalData?.params,
        // rawRunConfig can be the backend's filtered run_config view
        // (build_run_config_view), which strips keys it doesn't know —
        // model_params included. The drawer's edit flow spreads the RAW
        // config.run_config blob flat into evalData.config, so fall through
        // to it the same way `messages` does below.
        model_params:
          rawRunConfig.model_params ??
          rawRunConfig.modelParams ??
          evalData?.config?.model_params ??
          evalData?.config?.modelParams ??
          evalData?.model_params ??
          evalData?.modelParams,
        jev_mapping:
          rawRunConfig.jev_mapping ??
          rawRunConfig.jevMapping ??
          evalData?.jev_mapping ??
          evalData?.jevMapping,
        // Multi-turn LLM evals store the full message chain on the template
        // config (fullEval.config.messages). Fall through every source so a
        // dataset / simulate / task / experiment scoped copy of a template
        // doesn't collapse into just the System turn on hydration.
        messages:
          rawRunConfig.messages ??
          evalData?.messages ??
          evalData?.config?.messages ??
          fullEval?.config?.messages,
      };
      Object.keys(normalizedRunConfig).forEach((key) => {
        if (normalizedRunConfig[key] === undefined)
          delete normalizedRunConfig[key];
      });
      // Match Save version's base when detail has no config, so hydration
      // does not overwrite the card's saved settings with editor defaults.
      const config = {
        ...(fullEval.config || evalData?.config || {}),
        ...(versionSelectionChanged
          ? {}
          : { ...bindingConfig, ...normalizedRunConfig }),
      };
      const promptText = getEvalPromptText(fullEval, config);
      // Set template format BEFORE instructions so the InstructionEditor
      // mounts with the correct key and doesn't lose content on remount.
      setTemplateFormat(
        fullEval.template_format || config.template_format || "mustache",
      );
      // Type-aware split. Backend returns `instructions = template.criteria`
      // for every eval type — for code evals that field is the
      // description/criteria text, not a Jinja prompt. Only populate the
      // state slot that matches the eval type so the variable extractor
      // and editors see clean data.
      const _type =
        normalizedFullEval?.evalType || normalizedEvalData?.evalType || "llm";
      // Edit mode: an LLM eval's prompt is its saved system message (the
      // editor keeps instructions = the system message as it is edited), so
      // a reopened binding keeps the prompt it was saved with instead of
      // the template's (a decision judge asks that prompt).
      const savedSystemPrompt =
        isEditMode && _type === "llm"
          ? (config.messages || []).find((m) => m?.role === "system")
              ?.content || ""
          : "";
      if (_type === "code") {
        setInstructions("");
        setCode(getEvalCode(normalizedFullEval));
      } else {
        setInstructions(savedSystemPrompt || promptText);
        setCode("");
      }
      setCodeLanguage(getEvalCodeLanguage(normalizedFullEval));
      // Priority: user's saved run-config override → canonical detail
      // (`fullEval.model`, full form e.g. "turing_small") → list-level
      // `evalData.model`. The list endpoint returns a stripped form
      // ("small") for built-in templates while detail returns the full
      // canonical value, so we intentionally prefer `fullEval.model`
      // over `evalData.model` to avoid the chip rendering "small".
      // Edit mode: the model saved in the binding's own run config comes
      // first. A binding's run config also carries the template's config
      // (and its config.model), so a run config model that is only the
      // template's does not swap a saved judge back to the template's model
      // on reopen: the model the binding names on the list comes next, in
      // its full form (savedBindingModelOf).
      // Do NOT map `model` into `normalizedRunConfig` to "restore" the
      // saved value: `config` is spread run-config-last, so an explicit
      // `evalData.model` there lands in `config.model` and wins over
      // `fullEval.model`, reintroducing the stripped-form bug. The saved
      // model already arrives via `...rawRunConfig` once the backend
      // stops filtering it out of `run_config` (see `build_run_config_view`).
      setModel(
        reopenedModelOf(
          (isEditMode
            ? savedBindingModelOf(evalData, {
                runConfigModel: versionSelectionChanged
                  ? undefined
                  : rawRunConfig.model,
                templateModel: (fullEval.config || evalData?.config || {})
                  .model,
                known: [config?.model, fullEval?.model],
              })
            : null) ||
            config?.model ||
            fullEval?.model ||
            evalData?.model ||
            "turing_large",
        ),
      );
      setOutputType(
        normalizeDecisionOutput(
          config.output_type ?? fullEval.output_type ?? config.output,
        ),
      );
      setDecisionMapping(savedDecisionMappingOf(config));
      // Prefer user's saved run_config overrides (edit flow) over template defaults
      setPassThreshold(
        config.pass_threshold ?? templatePassThreshold(fullEval),
      );
      // W1-4: the card's saved N/A switch (run_config), else the binding's,
      // else the template's (all merged into `config` above).
      setAllowNa(Boolean(config.allow_na));
      setChoiceScores(
        orderChoiceScores(
          config.choice_scores || fullEval.choice_scores || {},
          savedDecisionMappingOf(config).choice?.labels,
        ),
      );
      setMultiChoice(config.multi_choice ?? fullEval.multi_choice ?? false);
      // Messages: use config.messages if present, otherwise build from
      // instructions — but only for llm/agent evals, since code evals
      // don't have a prompt to seed into a system message.
      if (config.messages && config.messages.length > 0) {
        setMessages(config.messages);
      } else if (_type === "llm" && promptText) {
        setMessages([{ role: "system", content: promptText }]);
      }
      if (config.few_shot_examples) {
        setFewShotExamples(config.few_shot_examples || []);
      }

      // Code-eval static params (e.g. `min_words`, `max_words` for
      // word_count_in_range). Prefer the saved instance value in edit
      // mode, then fall back to the template's run_config defaults.
      // This is what makes the Parameters section show the previously-
      // entered values when the user reopens an eval for editing.
      const savedParams =
        (evalData && (evalData.params || evalData.config?.params)) ||
        config.params ||
        config.run_config?.params ||
        null;
      if (savedParams && typeof savedParams === "object") {
        setCodeParams(savedParams);
      }

      // Runtime-override defaults from the template. These are the seed
      // values users start with; any + button click mutates local state and
      // gets saved as run_config when they click "Add Evaluation".
      if (config.agent_mode) {
        setAgentMode(config.agent_mode);
      }
      if (config.check_internet !== undefined) {
        setUseInternet(!!config.check_internet);
      }
      const summaryVal = config.summary?.type || config.summary || "concise";
      if (summaryVal) setSummaryType(summaryVal);
      if (Array.isArray(config.tools)) {
        setConnectorIds(config.tools);
      } else if (config.tools && typeof config.tools === "object") {
        setConnectorIds(
          Object.entries(config.tools)
            .filter(([, enabled]) => !!enabled)
            .map(([name]) => name),
        );
      }
      if (Array.isArray(config.knowledge_bases)) {
        setKnowledgeBaseIds(config.knowledge_bases);
      }
      const loadedModel = reopenedModelOf(
        (isEditMode
          ? savedBindingModelOf(evalData, {
              runConfigModel: versionSelectionChanged
                ? undefined
                : rawRunConfig.model,
              templateModel: (fullEval.config || evalData?.config || {}).model,
              known: [config?.model, fullEval?.model],
            })
          : null) ||
          config?.model ||
          fullEval?.model ||
          evalData?.model ||
          "turing_large",
      );
      const di = config.data_injection || config.run_config?.data_injection;
      const hostDefaults = isEditMode
        ? []
        : hostContextDefaults(defaultContextOptions, _type, loadedModel);
      if (di && typeof di === "object") {
        const opts = [];
        if (di.full_row || di.fullRow) opts.push("dataset_row");
        if (di.span_context || di.spanContext) opts.push("span_context");
        if (di.trace_context || di.traceContext) opts.push("trace_context");
        if (di.session_context || di.sessionContext)
          opts.push("session_context");
        if (di.call_context || di.callContext) opts.push("call_context");
        for (const opt of hostDefaults) if (!opts.includes(opt)) opts.push(opt);
        if (opts.length > 0) {
          setContextOptions(opts);
        } else if (di.variables_only || di.variablesOnly) {
          setContextOptions(["variables_only"]);
        }
      } else if (hostDefaults.length > 0) {
        setContextOptions([...hostDefaults]);
      } else if (source === "task") {
        const seeded = contextOptionsForRowType(sourceRowType);
        if (seeded) setContextOptions(seeded);
      }
      const localizationDefault =
        config.error_localizer_enabled ??
        fullEval.error_localizer_enabled ??
        false;
      setErrorLocalizerEnabled(
        isEditMode
          ? bindingErrorLocalizerOf(evalData, localizationDefault)
          : localizationDefault,
      );
      // Saved judge model params (edit flow). Only honored numeric keys are
      // kept; legacy/corrupt values and `{}` hydrate as "no override".
      setModelParams(pickJudgeModelParams(config.model_params));

      // Edit mode: keep the saved name. Create mode: generate a unique name
      // from the template base name + source slug + date/time, e.g.
      // "is_good_summary_dataset_14_may_2026_15_42". The source slug ties
      // the name to where the eval was created (dataset / experiment /
      // workbench / …); the timestamp avoids collisions on the backend
      // uniqueness check for same-source same-day repeats, which can refuse a
      // name the picker cannot see (a dataset eval removed with its column
      // kept). An experiment add is named above instead.
      if (isEditMode || source === "composite") {
        setEvalName(evalData?.name || fullEval.name || "");
      } else if (!namedLikeWizard) {
        const baseName =
          fullEval.name ||
          normalizedEvalData?.name ||
          getEvalBaseName(fullEval);
        const sanitized = baseName
          .toLowerCase()
          .replace(/\s+/g, "_")
          .replace(/[^a-z0-9_-]/g, "");
        const sourceSlug = SOURCE_NAME_SLUGS[source] || "";
        const stamp = format(new Date(), "dd_MMM_yyyy_HH_mm").toLowerCase();
        const suffix = [sourceSlug, stamp].filter(Boolean).join("_");
        const maxBaseLen = Math.max(0, 50 - suffix.length - (suffix ? 1 : 0));
        const truncatedBase = sanitized.slice(0, maxBaseLen).replace(/_+$/, "");
        setEvalName(
          [truncatedBase, sourceSlug, stamp].filter(Boolean).join("_"),
        );
      }
      setEvalDescription(
        isEditMode && showInstanceDescription
          ? readInstanceDescription(evalData) ||
              readInstanceDescription(normalizedEvalData)
          : "",
      );

      initialLoadDone.current = true;
      setDataReady(true);
      setHydratedVersionId(null);
      setHydrationInputs({ detail: fullEval, access: hydrationAccess });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    bindingEdit,
    hydrationReady,
    hydrationAccess,
    initialBindingDraft,
    fullEval,
    normalizedFullEval,
    normalizedEvalData,
    isEditMode,
    selectedVersionId,
    versionSelectionChanged,
  ]);

  // L7c g7 (editor:pass-threshold, editor:allow-na, editor:prompt,
  // test:editor): every judge's Test sends the definition on screen
  // (the bar, the prompt as edited, the N/A switch), so Test scores
  // what Update / Add will run, before anything is saved. A decision
  // judge's typed settings go with it as runConfig.
  const naShown =
    !isComposite &&
    allowNaApplies({
      evalType,
      isSystemEval,
      decisionModel: decision.active,
      supportsNa: fullEval?.supports_na,
    });
  const decisionTest = useMemo(() => {
    const def = {
      ...(outputType !== "pass_fail" && passThreshold != null
        ? { threshold: passThreshold }
        : {}),
      ...(evalType !== "code" && !isSystemEval && instructions?.trim()
        ? { rule_prompt: instructions }
        : {}),
      ...(naShown ? { allow_na: Boolean(allowNa) } : {}),
    };
    return Object.keys(def).length ? def : null;
  }, [
    instructions,
    passThreshold,
    outputType,
    evalType,
    isSystemEval,
    naShown,
    allowNa,
  ]);

  const handleTestResult = useCallback((success, result) => {
    setTestPassed(true);
    setTestError(
      success
        ? null
        : typeof result === "string"
          ? result
          : JSON.stringify(result),
    );
    setIsTesting(false);
  }, []);

  const handleClearTestResult = useCallback(() => {
    setTestPassed(false);
    setTestError(null);
  }, []);

  const handleTestEvaluation = useCallback(() => {
    if (decision.blockedReason) {
      enqueueSnackbar(decision.blockedReason, { variant: "error" });
      return;
    }
    if (fagiLocked && evalType !== "code" && !model && !isComposite) {
      enqueueSnackbar("Please select a model.", { variant: "error" });
      setOpenModelMenuSignal((n) => n + 1);
      return;
    }
    setIsTesting(true);
    setTestError(null);
    setTestPassed(false);
    sourceRef.current?.runTest?.(templateId);
    // Safety timeout
    setTimeout(() => setIsTesting((v) => (v ? false : v)), 60000);
  }, [
    templateId,
    fagiLocked,
    evalType,
    model,
    isComposite,
    decision.blockedReason,
  ]);

  // Build the prospective save once, before both the button and its handler.
  const judgeParams = useMemo(
    () =>
      !isComposite && evalType === "llm" && judgeModelSupportsParams(model)
        ? pickJudgeModelParams(modelParams)
        : null,
    [isComposite, evalType, model, modelParams],
  );

  const draftSelection = useMemo(() => {
    const dataInjection = buildDataInjection(sentContextOptions);
    const tools = build_tools_payload(connectorIds);

    const templateType =
      fullEval?.template_type ||
      fullEval?.templateType ||
      evalData?.template_type;

    const resolvedConfig = buildEvalTemplateConfig({
      baseConfig: {
        ...selectedBaseConfig,
        ...(isEditMode ? evalData?.bindingConfig || {} : {}),
        ...(decision.active
          ? { ...decision.payload, model, run_config: decisionRunConfig }
          : {}),
      },
      evalType,
      instructions,
      code,
      codeLanguage,
      messages,
      fewShotExamples,
      outputType,
      passThreshold,
      choiceScores,
      multiChoice,
      templateFormat,
    });

    if (!selectedVersionId) delete resolvedConfig.version_pin;

    // When the picker was opened in edit mode (initialEval came from a
    // saved-evals row or the column-menu Edit Eval action), evalData
    // carries `userEvalId` — the existing UserEvalMetric id. The host
    // (EvaluationDrawer) reads this to route to /edit_and_run_user_eval
    // instead of /add_user_eval, preventing duplicate bindings.
    const userEvalId = evalData?.userEvalId;

    // In edit mode: the (possibly renamed) instance name wins for every
    // source, composite included; evalData.name is the saved instance name
    // fallback. Never fall back to fullEval.name (the template name) there.
    const resolvedName = isEditMode
      ? evalName || evalData?.name
      : source === "composite"
        ? fullEval?.name || evalData?.name || evalName
        : evalName || fullEval?.name || evalData?.name;

    if (templateType === "composite") {
      // Composite metrics don't carry prompt/model/output-type/choice-score
      // state — those live on each child template. Emit only the fields
      // the host needs to create a UserEvalMetric plus the per-binding
      // weight overrides.
      return {
        templateId,
        evalTemplateId: templateId,
        userEvalId,
        name: resolvedName,
        mapping: taskMapping,
        evalTemplate: fullEval || evalData,
        evalType,
        templateType,
        config: stripLaunchAllowNa(fullEval?.config || evalData?.config),
        // shared-edit(F68): pin the version shown by Latest, not a moving alias.
        versionId:
          selectedVersionId === "latest"
            ? versions[0]?.id ?? null
            : selectedVersionId,
        ...(selectedVersionId
          ? {
              pinned_version_id:
                selectedVersionId === "latest"
                  ? versions[0]?.id ?? null
                  : selectedVersionId,
            }
          : versionSelectionChanged
            ? { pinned_version_id: null }
            : {}),
        isDirty,
        data_injection: dataInjection,
        error_localizer_enabled: errorLocalizerActive,
        composite_weight_overrides: compositeChildWeights,
        ...(showInstanceDescription ? { description: evalDescription } : {}),
      };
    }

    return {
      templateId,
      evalTemplateId: templateId,
      userEvalId,
      name: resolvedName,
      // integration S10c: a typed eval names the judge its own questions ask
      // (none for a tree of checks), never the picker's default model.
      model: isTypedEvalType(evalType) ? typedOwnJudgeOf(fullEval) : model,
      mapping: sentMapping,
      evalTemplate: fullEval || evalData,
      evalType,
      templateType,
      outputType,
      ...versionPinOf(selectedVersionId, versions),
      config: {
        ...resolvedConfig,
        ...(versionPinOf(selectedVersionId, versions).versionPin
          ? {
              version_pin: versionPinOf(selectedVersionId, versions).versionPin,
            }
          : {}),
        ...(allowNaApplies({
          evalType,
          isSystemEval,
          decisionModel: decision.active,
          supportsNa: fullEval?.supports_na,
        })
          ? { allow_na: allowNa }
          : {}),
      },
      ...decision.payload,
      versionId: selectedVersionId,
      isDirty,
      ...(selectedVersionId
        ? {
            pinned_version_id:
              selectedVersionId === "latest"
                ? versions[0]?.id ?? null
                : selectedVersionId,
          }
        : versionSelectionChanged
          ? { pinned_version_id: null }
          : {}),
      instructions,
      messages,
      pass_threshold: passThreshold,
      choice_scores: choiceScores,
      multi_choice: multiChoice,
      // Code-eval static params (function_params_schema inputs, e.g.
      // min_words / max_words). Persisted so the backend writes them onto
      // UserEvalMetric.config.params and future runs can read them via
      // kwargs. Empty object is fine — backend treats it the same as
      // "no static params" (eval body then reads kwargs.get(...) → None).
      params: evalType === "code" ? sendableCodeParams : {},
      // Runtime overrides — these become config.run_config on the backend.
      agent_mode: agentMode,
      check_internet: useInternet,
      // Judge model generation params (LLM-as-a-judge on a provider model
      // only). Emitted only when values were applied, so an untouched picker
      // adds no key and a built-in/decision judge never carries one.
      ...(judgeParams ? { model_params: judgeParams } : {}),
      summary:
        summaryType === "custom"
          ? { type: "custom", custom: "" }
          : { type: summaryType },
      tools,
      knowledge_bases: knowledgeBaseIds,
      data_injection: dataInjection,
      error_localizer_enabled: errorLocalizerActive,
      ...(showInstanceDescription ? { description: evalDescription } : {}),
    };
  }, [
    judgeParams,
    templateId,
    fullEval,
    selectedBaseConfig,
    evalData,
    evalName,
    evalDescription,
    showInstanceDescription,
    isEditMode,
    model,
    sentMapping,
    taskMapping,
    evalType,
    outputType,
    selectedVersionId,
    versionSelectionChanged,
    instructions,
    code,
    codeLanguage,
    messages,
    fewShotExamples,
    passThreshold,
    choiceScores,
    multiChoice,
    allowNa,
    isSystemEval,
    versions,
    sendableCodeParams,
    agentMode,
    useInternet,
    summaryType,
    connectorIds,
    knowledgeBaseIds,
    sentContextOptions,
    isComposite,
    compositeChildWeights,
    errorLocalizerActive,
    templateFormat,
    source,
    decision.active,
    decision.payload,
    decisionRunConfig,
    isDirty,
  ]);

  const draftBinding = useMemo(
    () => buildBindingSavePayload(draftSelection),
    [draftSelection],
  );
  useEffect(() => {
    if (
      bindingEdit &&
      hydrationReady &&
      versionReady &&
      hydrationInputs?.detail === fullEval &&
      hydrationInputs?.access === hydrationAccess &&
      dataReady &&
      hydratedVersionId === selectedVersionId &&
      (!isComposite || compositeReady) &&
      !initialBindingDraft
    ) {
      // No editor or mapping panel is mounted until this baseline exists.
      // Capture only a hydration pass using the loaded detail and settled gates;
      // Save version must never reset the still-unsaved binding's baseline.
      // Let derived control effects (e.g. the decision question) settle too.
      if (baselineCandidate !== draftBinding)
        setBaselineCandidate(draftBinding);
      else {
        setInitialBindingDraft(draftBinding);
        setStoredVersionConfig(selectedBaseConfig);
      }
    }
  }, [
    bindingEdit,
    hydrationReady,
    versionReady,
    hydrationInputs,
    fullEval,
    hydrationAccess,
    dataReady,
    hydratedVersionId,
    selectedVersionId,
    isComposite,
    compositeReady,
    initialBindingDraft,
    baselineCandidate,
    draftBinding,
    selectedBaseConfig,
  ]);
  const storedBinding = useMemo(
    () =>
      savedBindingPayload ||
      (initialBindingDraft &&
        storedBindingPayload(evalData, initialBindingDraft)),
    [savedBindingPayload, initialBindingDraft, evalData],
  );
  const bindingUpdate = useMemo(() => {
    if (!bindingEdit || !initialBindingDraft)
      return { payload: draftBinding, changed: !bindingEdit };
    return reconcileBindingSave(
      storedBinding,
      initialBindingDraft,
      draftBinding,
      isSystemEval,
      selectedBaseConfig,
      savedVersionBaseline,
      storedVersionConfig,
    );
  }, [
    bindingEdit,
    initialBindingDraft,
    draftBinding,
    storedBinding,
    isSystemEval,
    selectedBaseConfig,
    savedVersionBaseline,
    storedVersionConfig,
  ]);
  const canUpdate = !bindingEdit || bindingUpdate.changed;
  const hasPendingChanges = bindingEdit ? bindingUpdate.changed : isDirty;
  const versionConfig = useMemo(
    () =>
      bindingEdit && initialBindingDraft
        ? stripLaunchAllowNa(
            buildBindingVersionConfig(
              savedVersionBaseline
                ? { config: { config: savedVersionBaseline.config } }
                : storedBinding,
              savedVersionBaseline?.draft ?? initialBindingDraft,
              draftBinding,
              savedVersionBaseline?.config ?? selectedBaseConfig,
            ),
          )
        : {
            ...stripLaunchAllowNa(selectedBaseConfig),
            ...draftBinding.config.config,
            ...draftBinding.config.run_config,
          },
    [
      bindingEdit,
      initialBindingDraft,
      storedBinding,
      savedVersionBaseline,
      draftBinding,
      selectedBaseConfig,
    ],
  );

  const handleAdd = useCallback(async () => {
    if (!canUpdate || taskMappingBlocked) return;
    if (decision.blockedReason) {
      enqueueSnackbar(decision.blockedReason, { variant: "error" });
      return;
    }
    if (fagiLocked && evalType !== "code" && !model && !isComposite) {
      enqueueSnackbar("Please select a model.", { variant: "error" });
      setOpenModelMenuSignal((n) => n + 1);
      return;
    }
    // When opened from an optimization context, enforce that the optimized
    // column is mapped to at least one eval input field. Without this the
    // backend's get_metrics_by_column filter would exclude the eval from the
    // optimization's eval list.
    if (requiredColumnId) {
      const mappingValues = Object.values(sentMapping || {});
      if (!mappingValues.includes(requiredColumnId)) {
        const requiredCol = sourceColumns?.find(
          (col) => (col?.field || col?.id || col?.col?.id) === requiredColumnId,
        );
        const colLabel =
          requiredCol?.headerName ||
          requiredCol?.col?.name ||
          requiredCol?.label ||
          "the optimization column";
        enqueueSnackbar(
          `At least one field must be mapped to "${colLabel}" to use this evaluation in the optimization`,
          { variant: "error" },
        );
        return;
      }
      if (evalType === "llm" && !hasValidPromptMessages) {
        const errorMessage = "Prompt message is required";
        setPromptMessageError(errorMessage);
        enqueueSnackbar(errorMessage, { variant: "error" });
        return;
      }
    }

    // The selected version runs its saved prompt and model: a change to
    // either is saved as a new version or left out, as the person chooses,
    // never silently.
    if (pinnedEditKind) {
      setPinnedEditPromptOpen(true);
      return;
    }

    if (source === "task" && onFiltersChange) {
      onFiltersChange(localFilterForm.getValues("filters") || []);
    }

    try {
      const saved = await onSave(
        bindingEdit
          ? {
              ...draftSelection,
              versionId: bindingUpdate.payload.pinned_version_id,
              bindingPayload: bindingUpdate.payload,
            }
          : draftSelection,
      );
      if (bindingEdit && saved !== false) {
        // A host may keep the drawer open. Rebase to what was submitted, not
        // any newer in-flight edits; rejected saves keep the previous baseline.
        setSavedBindingPayload(bindingUpdate.payload);
        setInitialBindingDraft(draftBinding);
        setStoredVersionConfig(
          bindingUpdate.payload.pinned_version_id ? selectedBaseConfig : null,
        );
        setSavedVersionBaseline({ draft: draftBinding, config: versionConfig });
      }
    } catch {
      // The host owns error reporting; leave edits available for retry.
    }
  }, [
    draftBinding,
    versionConfig,
    selectedBaseConfig,
    canUpdate,
    taskMappingBlocked,
    bindingEdit,
    bindingUpdate,
    draftSelection,
    onSave,
    decision.blockedReason,
    fagiLocked,
    evalType,
    model,
    isComposite,
    requiredColumnId,
    sentMapping,
    sourceColumns,
    hasValidPromptMessages,
    pinnedEditKind,
    source,
    onFiltersChange,
    localFilterForm,
  ]);

  // ── Version selection ──
  const handleVersionChange = useCallback(
    (e) => {
      const vId = e.target.value;
      setVersionSelectionChanged(true);
      setSelectedVersionId(vId || null);
      if (!vId && fullEval) {
        // Type-aware split — see initial-load effect above.
        const _type =
          normalizedFullEval?.evalType || normalizedEvalData?.evalType || "llm";
        const promptText = getEvalPromptText(fullEval, fullEval.config || {});
        if (_type === "code") {
          setInstructions("");
          setCode(getEvalCode(normalizedFullEval));
        } else {
          setInstructions(promptText);
          setCode("");
        }
        setModel(fullEval.config?.model || fullEval.model || "turing_large");
        setDecisionMapping(fullEval.config?.jev_mapping || {});
        setOutputType(
          normalizeDecisionOutput(
            fullEval.output_type || fullEval.config?.output,
          ),
        );
        setChoiceScores(
          orderChoiceScores(
            fullEval.choice_scores || fullEval.config?.choice_scores || {},
            fullEval.config?.jev_mapping?.choice?.labels,
          ),
        );
        if (fullEval.config?.messages?.length > 0) {
          setMessages(fullEval.config.messages);
        } else if (_type === "llm" && promptText) {
          setMessages([{ role: "system", content: promptText }]);
        }
        // The evaluation's own few-shot examples come with its prompt.
        setFewShotExamples(
          Array.isArray(fullEval.config?.few_shot_examples)
            ? fullEval.config.few_shot_examples
            : [],
        );
        setAgentMode(fullEval.config?.agent_mode || "agent");
        setSummaryType(fullEval.config?.summary?.type || "concise");
        if (Array.isArray(fullEval.config?.tools)) {
          setConnectorIds(fullEval.config.tools);
        } else if (
          fullEval.config?.tools &&
          typeof fullEval.config.tools === "object"
        ) {
          setConnectorIds(
            Object.entries(fullEval.config.tools)
              .filter(([, enabled]) => !!enabled)
              .map(([name]) => name),
          );
        } else {
          setConnectorIds([]);
        }
        setKnowledgeBaseIds(
          Array.isArray(fullEval.config?.knowledge_bases)
            ? fullEval.config.knowledge_bases
            : [],
        );
        setContextOptions(
          fullEval.config?.data_injection?.full_row ||
            fullEval.config?.data_injection?.fullRow
            ? ["full_row"]
            : ["variables_only"],
        );
        setUseInternet(fullEval.config?.check_internet ?? false);
        setErrorLocalizerEnabled(
          fullEval.error_localizer_enabled ??
            fullEval.config?.error_localizer_enabled ??
            false,
        );
        setIsDirty(false);
        return;
      }
      const version = versions.find((v) => v.id === vId);
      if (version) {
        const config = version.config_snapshot || version.configSnapshot || {};
        const promptText = config.rule_prompt || version.criteria || "";
        // Type-aware split — version snapshot's `criteria` is the code
        // text for code evals, the prompt for agent/llm.
        const _type =
          normalizedFullEval?.evalType || normalizedEvalData?.evalType || "llm";
        if (_type === "code") {
          setInstructions("");
          setCode(config.code || "");
        } else {
          setInstructions(promptText);
          setCode("");
        }
        // A version's saved settings may leave out its model (the create
        // page keeps it on the version), so the version's own model comes
        // next, then the evaluation's.
        setModel(
          config.model || version.model || fullEval?.model || "turing_large",
        );
        setDecisionMapping(config.jev_mapping || {});
        setOutputType(normalizeDecisionOutput(config.output));
        setChoiceScores(
          orderChoiceScores(
            config.choice_scores || {},
            config.jev_mapping?.choice?.labels,
          ),
        );
        if (config.messages?.length > 0) {
          setMessages(config.messages);
        } else if (_type === "llm" && promptText) {
          setMessages([{ role: "system", content: promptText }]);
        }
        // The picked version's own few-shot examples come with its prompt.
        setFewShotExamples(
          Array.isArray(config.few_shot_examples)
            ? config.few_shot_examples
            : [],
        );
        setAgentMode(config.agent_mode || "agent");
        setSummaryType(config.summary?.type || config.summary || "concise");
        if (Array.isArray(config.tools)) {
          setConnectorIds(config.tools);
        } else if (config.tools && typeof config.tools === "object") {
          setConnectorIds(
            Object.entries(config.tools)
              .filter(([, enabled]) => !!enabled)
              .map(([name]) => name),
          );
        } else {
          setConnectorIds([]);
        }
        setKnowledgeBaseIds(
          Array.isArray(config.knowledge_bases) ? config.knowledge_bases : [],
        );
        setContextOptions(
          config.data_injection?.full_row || config.data_injection?.fullRow
            ? ["full_row"]
            : ["variables_only"],
        );
        setUseInternet(config.check_internet ?? false);
        hydrateCompositeWeights(config.children);
        setIsDirty(false);
      }
    },
    [
      versions,
      fullEval,
      normalizedFullEval,
      normalizedEvalData,
      hydrateCompositeWeights,
    ],
  );

  // ── Save as new version (user evals only) ──
  // Mirrors EvalDetailPage.handleSaveVersion: updates the template fields,
  // then creates a new EvalTemplateVersion with a config snapshot. After
  // save, the new version becomes the selected version in the tabs so
  // the user can Apply it to the dataset with the existing
  // "Add Evaluation" button.
  const handleSaveVersion = useCallback(async () => {
    if (decision.blockedReason) {
      enqueueSnackbar(decision.blockedReason, { variant: "error" });
      return;
    }
    if (isSystemEval || (bindingEdit && !initialBindingDraft)) return;
    if (agentEvalLocked && evalType === "agent") {
      enqueueSnackbar(
        "Agent evaluations aren't enabled for this workspace. Use LLM-as-a-Judge or Code evaluations instead.",
        { variant: "error" },
      );
      return;
    }
    if (fagiLocked && FAGI_MODEL_VALUES.has(model)) {
      enqueueSnackbar(
        "Turing models aren't enabled for this workspace. Please select your own model.",
        { variant: "error" },
      );
      setOpenModelMenuSignal((n) => n + 1);
      return;
    }
    if (fagiLocked && evalType !== "code" && !model) {
      enqueueSnackbar("Please select a model.", { variant: "error" });
      setOpenModelMenuSignal((n) => n + 1);
      return;
    }
    try {
      const payload = {
        ...decision.payload,
        ...(decision.active && evalType === "agent"
          ? {
              mode: agentMode,
              tools: build_tools_payload(connectorIds),
              knowledge_bases: knowledgeBaseIds,
              data_injection: buildDataInjection(sentContextOptions),
            }
          : {}),
        instructions:
          evalType === "code" ? undefined : instructions || undefined,
        code: evalType === "code" ? code : undefined,
        code_language: evalType === "code" ? codeLanguage : undefined,
        model,
        output_type: outputType,
        pass_threshold: passThreshold,
        choice_scores:
          Object.keys(choiceScores || {}).length > 0 ? choiceScores : null,
        multi_choice: multiChoice,
        messages: evalType === "llm" ? messages : undefined,
        few_shot_examples: evalType === "llm" ? fewShotExamples : undefined,
      };
      await updateEval.mutateAsync(payload);

      const configSnapshot = {
        ...versionConfig,
        ...(decisionRunConfig || {}),
        ...decision.payload,
        rule_prompt: evalType === "code" ? "" : instructions,
        code: evalType === "code" ? code : undefined,
        language: evalType === "code" ? codeLanguage : undefined,
        model,
        output:
          {
            pass_fail: "Pass/Fail",
            percentage: "score",
            deterministic: "choices",
          }[outputType] || "Pass/Fail",
        pass_threshold: passThreshold,
        choice_scores:
          Object.keys(choiceScores || {}).length > 0 ? choiceScores : undefined,
        multi_choice: multiChoice,
        messages: evalType === "llm" ? messages : undefined,
        few_shot_examples: evalType === "llm" ? fewShotExamples : undefined,
      };
      // A version saved for any other model carries no decision mapping.
      if (!decision.payload.jev_mapping) delete configSnapshot.jev_mapping;
      const newVersion = await createVersion.mutateAsync({
        config_snapshot: configSnapshot,
        criteria: evalType === "code" ? code : instructions,
        model,
      });
      enqueueSnackbar(
        `Version V${newVersion?.version_number || newVersion?.versionNumber || ""} saved`,
        { variant: "success" },
      );
      setIsDirty(false);
      // Jump to the new version so the Apply button picks it up
      if (newVersion?.id) {
        // The async versions refresh must not hydrate old binding overrides
        // over the settings just saved in this version.
        locallySavedVersion.current = {
          ...newVersion,
          config_snapshot: configSnapshot,
        };
        setSavedVersionBaseline({
          draft: { ...draftBinding, pinned_version_id: newVersion.id },
          config: configSnapshot,
        });
        setVersionSelectionChanged(true);
        setSelectedVersionId(newVersion.id);
      }
      return newVersion;
    } catch (err) {
      enqueueSnackbar(
        getSafeActionErrorMessage(err, "Failed to save version"),
        { variant: "error" },
      );
    }
    return null;
  }, [
    bindingEdit,
    initialBindingDraft,
    draftBinding,
    versionConfig,
    isSystemEval,
    agentEvalLocked,
    fagiLocked,
    evalType,
    instructions,
    code,
    codeLanguage,
    model,
    outputType,
    passThreshold,
    choiceScores,
    multiChoice,
    messages,
    fewShotExamples,
    updateEval,
    createVersion,
    decision.payload,
    decision.blockedReason,
    decision.active,
    decisionRunConfig,
    agentMode,
    connectorIds,
    knowledgeBaseIds,
    sentContextOptions,
  ]);

  // Save the edit as a new version (the Save version path), then add with
  // that version selected.
  const handleSaveEditsAndAdd = useCallback(async () => {
    setPinnedEditPromptOpen(false);
    const newVersion = await handleSaveVersion();
    if (newVersion?.id) setAddWhenVersionSelected(newVersion.id);
  }, [handleSaveVersion]);

  // Leave the changes out: the prompt fields and the model show the loaded
  // version's saved prompt and model again, and the add sends the selected
  // version.
  const handleAddAsSaved = useCallback(() => {
    setPinnedEditPromptOpen(false);
    setInstructions(savedPrompt.instructions);
    if (evalType === "llm") {
      setMessages(savedPrompt.messages);
      setFewShotExamples(savedPrompt.fewShotExamples);
    }
    if (versionModel) setModel(versionModel);
    setPromptResetCount((n) => n + 1);
    setAddWhenVersionSelected(selectedVersionId);
  }, [savedPrompt, evalType, versionModel, selectedVersionId]);

  useEffect(() => {
    if (
      !addWhenVersionSelected ||
      selectedVersionId !== addWhenVersionSelected ||
      !versionPinOf(selectedVersionId, versions).versionPin ||
      pinnedEditKind
    )
      return;
    setAddWhenVersionSelected(null);
    handleAdd();
  }, [
    addWhenVersionSelected,
    selectedVersionId,
    versions,
    pinnedEditKind,
    handleAdd,
  ]);

  if (
    isLoading ||
    (refreshingInputs && !hasUsableSchema && !childInputsFailed)
  ) {
    return (
      <Box
        sx={{
          display: "flex",
          justifyContent: "center",
          alignItems: "center",
          height: "100%",
          py: 8,
        }}
      >
        <ContentSkeleton variant="panel" />
      </Box>
    );
  }

  if (
    !templateId ||
    (isError && !fullEval) ||
    (childInputsFailed && !hasUsableSchema)
  ) {
    return (
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          alignItems: "center",
          justifyContent: "center",
          height: "100%",
          gap: 2,
          py: 8,
        }}
      >
        <Iconify
          icon="solar:danger-circle-linear"
          width={36}
          sx={{ color: "text.disabled" }}
        />
        <Typography role="alert" variant="body2" color="text.secondary">
          {!templateId
            ? "No template ID found for this evaluation."
            : childInputsFailed
              ? "Failed to load child evaluation inputs."
              : "Failed to load evaluation details."}
        </Typography>
        {templateId && isError && !fullEval && (
          <Button
            size="small"
            variant="outlined"
            onClick={() => refetchTemplate()}
          >
            Retry
          </Button>
        )}
        {childInputsFailed && (
          <Button size="small" variant="outlined" onClick={retrySchema}>
            Retry loading inputs
          </Button>
        )}
        <Button
          size="small"
          variant="outlined"
          onClick={onBack}
          startIcon={<Iconify icon="solar:arrow-left-linear" width={14} />}
        >
          Back to list
        </Button>
      </Box>
    );
  }

  // Keep all mutable controls unmounted until their comparison baseline is
  // established. A delayed version response must never absorb a user's edit.
  if (bindingEdit && !initialBindingDraft) {
    const versionFailed = Boolean(versionsError && !versionReady);
    const versionUnavailable = Boolean(
      storedPinReference && !versionsLoading && versionsData && !versionReady,
    );
    const compositeFailed = isComposite && compositeError && !compositeDetail;
    const recoveryMessage = compositeFailed
      ? "Failed to load evaluation details."
      : versionFailed
        ? "Failed to load evaluation versions."
        : versionUnavailable
          ? "Saved evaluation version is unavailable."
          : null;
    return (
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          alignItems: "center",
          justifyContent: "center",
          height: "100%",
          gap: 2,
          py: 8,
        }}
      >
        {recoveryMessage ? (
          <>
            <Typography role="alert" variant="body2" color="text.secondary">
              {recoveryMessage}
            </Typography>
            <Button
              size="small"
              variant="outlined"
              onClick={() =>
                compositeFailed ? refetchComposite() : refetchVersions()
              }
            >
              Retry
            </Button>
          </>
        ) : (
          <CircularProgress size={32} aria-label="Loading" />
        )}
        <Button size="small" variant="outlined" onClick={onBack}>
          Back to list
        </Button>
      </Box>
    );
  }

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        overflow: "hidden",
      }}
    >
      {/* ── Header ── */}
      {/* On a phone the name and badges take their own row and the version
          controls wrap below it, so neither is drawn over the other. */}
      <Box
        sx={(theme) => ({
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          pb: 1.5,
          flexShrink: 0,
          [theme.breakpoints.down("md")]: { flexWrap: "wrap", rowGap: 1 },
        })}
      >
        <Box
          sx={(theme) => ({
            display: "flex",
            alignItems: "center",
            gap: 1,
            minWidth: 0,
            [theme.breakpoints.down("md")]: {
              flexWrap: "wrap",
              flexBasis: "100%",
            },
          })}
        >
          <IconButton size="small" onClick={onBack} sx={{ p: 0.5 }}>
            <Iconify icon="solar:arrow-left-linear" width={18} />
          </IconButton>
          <Typography variant="subtitle1" fontWeight={600} noWrap>
            {fullEval?.name || evalData?.name}
          </Typography>
          <ShowComponent condition={!isSystemEval}>
            {/* L7c g7 (editor:header): the badge names the version being
                configured (the select's), else the template's current; where
                the default version runs, that version. */}
            <span title={RECORDED_VERSION_TOOLTIP}>
              <VersionBadge version={`Version label: ${shownVersion}`} />
            </span>
          </ShowComponent>
          <EvalTypeBadge type={evalType} />
          {hasPendingChanges && (
            <Chip
              label="Edited"
              size="small"
              color="warning"
              variant="outlined"
            />
          )}
        </Box>
        {/* Save version is legacy for every source; execution-pin isolation
            belongs at the creation payload boundary, not around this action. */}
        <Box
          sx={(theme) => ({
            display: "flex",
            gap: 1,
            alignItems: "center",
            [theme.breakpoints.down("md")]: { flexWrap: "wrap", minWidth: 0 },
          })}
        >
          {/* Host-supplied progress (multi-eval queue walk). Built-in evals
              hide the version controls, so a bar floating mid-header reads as
              misplaced — it sits with the version controls instead. */}
          {progress}
          {/* Save-as-new-version — user evals only. System evals are
              read-only by product policy (editing triggers Copy flow).
              Sits beside the existing version dropdown so the user can
              edit, save a new version, then pick it from the dropdown
              and click Add Evaluation. */}
          {/* integration S10b: a typed eval saves its versions in its own editor
              (Edit definition); H-A2 lets a run pin one. */}
          {!isSystemEval && !isComposite && !isTypedEvalType(evalType) && (
            <LoadingButton
              size="small"
              variant="outlined"
              color="primary"
              loading={updateEval.isPending || createVersion.isPending}
              disabled={
                updateEval.isPending ||
                createVersion.isPending ||
                Boolean(decision.blockedReason || choiceError)
              }
              onClick={handleSaveVersion}
              startIcon={<Iconify icon="solar:diskette-bold" width={13} />}
            >
              Save version
            </LoadingButton>
          )}
          {/* The version choice, where the host saves a picked version and
              runs it (versionPickHosts.js). */}
          {versionChoice === "pick" && versions.length > 0 && (() => {
            const defaultNum =
              defaultVersion?.version_number ??
              versions[0]?.version_number ??
              null;
            const isExplicitPin = Boolean(
              selectedVersionId &&
                selectedVersionId !== "latest" &&
                selectedVersion,
            );
            const isLegacyLatest = selectedVersionId === "latest";
            const pinBadgeLabel = isExplicitPin
              ? `Pinned · V${selectedVersion.version_number}`
              : isLegacyLatest
                ? "Pinned · Latest"
                : defaultNum
                  ? `Auto · Default (V${defaultNum})`
                  : "Auto · Default";
            const pinBadgeTooltip = isExplicitPin
              ? `Explicitly pinned to V${selectedVersion.version_number}. Later edits to this evaluator will not change runs using this binding.`
              : isLegacyLatest
                ? "Tracks the newest saved version until pinned to a numbered version."
                : "Automatically uses the evaluator's current default version.";
            return (
              <Box sx={{ display: "flex", alignItems: "center", gap: 0.75 }}>
                <Select
                  size="small"
                  value={selectedVersionId || ""}
                  onChange={handleVersionChange}
                  displayEmpty
                  inputProps={{ "aria-label": "Saved eval version" }}
                  SelectDisplayProps={{
                    "aria-label": "Saved eval version",
                    "data-testid": "eval-picker-version-select",
                  }}
                  sx={{ fontSize: "11px", minWidth: 130, height: 30 }}
                >
                  <MenuItem value="">Default version</MenuItem>
                  {/* A stored latest pin is shown as it is; it is not offered. */}
                  {selectedVersionId === "latest" && (
                    <MenuItem value="latest" disabled>
                      Latest
                    </MenuItem>
                  )}
                  {versions.map((v) => (
                    <MenuItem key={v.id} value={v.id}>
                      V{v.version_number}
                      {v.is_default ? " (default)" : ""}
                    </MenuItem>
                  ))}
                </Select>
                <CustomTooltip title={pinBadgeTooltip} arrow>
                  <Chip
                    size="small"
                    variant={isExplicitPin ? "filled" : "outlined"}
                    color={
                      isExplicitPin
                        ? "primary"
                        : isLegacyLatest
                          ? "warning"
                          : "default"
                    }
                    label={pinBadgeLabel}
                    data-testid="eval-picker-pin-status"
                  />
                </CustomTooltip>
                {/* Results carry the choice they were made with, so another
                    choice replaces them, even one that names the version that
                    already runs. */}
                {hasEarlierResults &&
                  isEditMode &&
                  versionSelectionChanged &&
                  (selectedVersionId || null) !==
                    (storedPinReference || null) && (
                    <Typography
                      role="status"
                      variant="caption"
                      color="text.secondary"
                      sx={{ maxWidth: 280 }}
                    >
                      Results this evaluation already has are evaluated again
                      with this choice, and billed again.
                    </Typography>
                  )}
              </Box>
            );
          })()}
          {/* Where the host sends no version, it runs the evaluation's current
              settings: the choice names no version and cannot be changed. */}
          {versionChoice === "default only" && (
            <>
              <Select
                size="small"
                value=""
                disabled
                displayEmpty
                sx={{ fontSize: "11px", minWidth: 130, height: 30 }}
              >
                <MenuItem value="">Current settings</MenuItem>
              </Select>
              <Typography variant="caption" color="text.secondary">
                {DEFAULT_VERSION_RUNS_LINE}
              </Typography>
            </>
          )}
          {showClose && (
            <IconButton onClick={onClose} size="small" sx={{ p: 0.5 }}>
              <Iconify icon="solar:close-linear" width={14} />
            </IconButton>
          )}
        </Box>
      </Box>

      {/* ── Eval Name ── */}
      <Box sx={{ py: 1.5, flexShrink: 0 }}>
        <Typography variant="subtitle2" sx={{ mb: 0.5 }}>
          Name
          <RequiredMark />
        </Typography>
        <TextField
          fullWidth
          size="small"
          placeholder="e.g. toxicity-check, my-custom-eval"
          value={evalName}
          disabled={nameLocked}
          onChange={(e) => {
            // Sanitise: lowercase, replace spaces with hyphens, only allow a-z 0-9 _ -
            // An experiment's eval names are free text ("Task completion").
            const raw = namedLikeWizard
              ? e.target.value
              : e.target.value
                  .toLowerCase()
                  .replace(/\s+/g, "-")
                  .replace(/[^a-z0-9_-]/g, "");
            setEvalName(raw);
            setNameEdited(true);
            setIsDirty(true);
          }}
          error={!nameLocked && evalName.length >= 51}
          helperText={
            nameLocked
              ? undefined
              : evalName.length >= 51
                ? "Name can't be longer than 50 characters"
                : namedLikeWizard
                  ? `${evalName.length}/50`
                  : `Lowercase letters, numbers, hyphens and underscores only · ${evalName.length}/50`
          }
          FormHelperTextProps={{ sx: { fontSize: "11px", mt: 0.25, mx: 0 } }}
          sx={{ "& .MuiInputBase-root": { fontSize: "11px", height: 32 } }}
        />
      </Box>

      {showInstanceDescription && (
        <Box sx={{ pb: 1.5, flexShrink: 0 }}>
          <Typography variant="subtitle2" sx={{ mb: 0.5 }}>
            Description
          </Typography>
          <TextField
            fullWidth
            size="small"
            multiline
            minRows={3}
            placeholder="Describe this evaluation (optional)"
            value={evalDescription}
            onChange={(e) => {
              setEvalDescription(e.target.value);
              setIsDirty(true);
            }}
            helperText="Optional. Saved with this evaluation."
          />
        </Box>
      )}

      <Divider />

      {/* ── Two-panel layout (same as EvalDetailPage) ── */}
      {/* On a phone the side-by-side split leaves each panel too narrow to
          read, so the config panel and the variable mapping panel stack at
          full width and scroll together; the resize handle is hidden. */}
      <Box
        sx={(theme) => ({
          flex: 1,
          minHeight: 0,
          pt: 1.5,
          [theme.breakpoints.down("sm")]: {
            overflowY: "auto",
            "& > .panels-container": {
              flexDirection: "column !important",
              height: "auto !important",
              overflow: "visible !important",
            },
            "& > .panels-container > .first-panel, & > .panels-container > .second-panel":
              {
                width: "100% !important",
                height: "auto !important",
                overflow: "visible !important",
              },
            "& > .panels-container > .first-panel > *": { pr: 0 },
            "& > .panels-container > .second-panel > *": {
              pl: 0,
              pt: 2,
              mt: 2,
              borderTop: "1px solid",
              borderColor: "divider",
            },
            "& > .panels-container > .divider-handle": { display: "none" },
          },
        })}
      >
        <ResizablePanels
          initialLeftWidth={55}
          minLeftWidth={35}
          maxLeftWidth={75}
          showIcon
          leftPanel={
            <Box
              sx={{
                display: "flex",
                flexDirection: "column",
                gap: 2.5,
                pr: 2,
                width: "100%",
                minWidth: 0,
                height: "100%",
                overflow: "auto",
              }}
            >
              {/* Composite body: compact summary with children + editable weights.
                  Mirrors the single-eval config flow style instead of the
                  full composite edit panel. */}
              {isComposite && (
                <Box
                  sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
                >
                  {/* Aggregation info */}
                  <Box
                    sx={{
                      p: 1.5,
                      borderRadius: 1,
                      border: "1px solid",
                      borderColor: "divider",
                      backgroundColor: "background.neutral",
                    }}
                  >
                    <Typography
                      variant="caption"
                      fontWeight={600}
                      sx={{ mb: 0.5, display: "block" }}
                    >
                      Aggregation
                    </Typography>
                    <Typography variant="body2" sx={{ fontSize: "11px" }}>
                      {(
                        compositeDetail?.aggregation_function ||
                        fullEval?.aggregation_function ||
                        "weighted_avg"
                      ).replace(/_/g, " ")}
                      {(compositeDetail?.aggregation_enabled ??
                        fullEval?.aggregation_enabled) === false &&
                        " (disabled)"}
                    </Typography>
                  </Box>

                  {/* Children (with editable weights only when aggregation uses weights) */}
                  <Box>
                    <Typography
                      variant="caption"
                      fontWeight={600}
                      sx={{ mb: 0.75, display: "block" }}
                    >
                      Child Evaluators (
                      {(compositeDetail?.children || []).length})
                    </Typography>
                    <Box
                      sx={{
                        display: "flex",
                        flexDirection: "column",
                        gap: 0.75,
                      }}
                    >
                      {(compositeDetail?.children || []).map((child, i) => (
                        <Box
                          key={child.child_id}
                          sx={{
                            p: 1,
                            borderRadius: 1,
                            border: "1px solid",
                            borderColor: "divider",
                          }}
                        >
                          <Box
                            sx={{
                              display: "flex",
                              alignItems: "center",
                              justifyContent: "space-between",
                            }}
                          >
                            <Box sx={{ flex: 1, minWidth: 0 }}>
                              <Typography
                                variant="body2"
                                fontWeight={600}
                                noWrap
                                sx={{ fontSize: "11px" }}
                              >
                                #{i + 1} {child.child_name}
                              </Typography>
                              <Typography
                                variant="caption"
                                color="text.secondary"
                              >
                                {child.eval_type || "llm"}
                              </Typography>
                            </Box>
                            {(compositeDetail?.aggregation_enabled ??
                              fullEval?.aggregation_enabled) !== false &&
                              usesWeights(
                                compositeDetail?.aggregation_function ||
                                  fullEval?.aggregation_function ||
                                  "weighted_avg",
                              ) && (
                                <Box
                                  sx={{
                                    display: "flex",
                                    alignItems: "center",
                                    gap: 0.5,
                                    flexShrink: 0,
                                  }}
                                >
                                  <Typography
                                    variant="caption"
                                    color="text.secondary"
                                    sx={{ fontSize: "11px" }}
                                  >
                                    Weight
                                  </Typography>
                                  <input
                                    type="number"
                                    min="0"
                                    step="0.1"
                                    aria-label={`Weight for ${child.child_name}`}
                                    value={displayCompositeWeightValue(
                                      compositeWeightDrafts,
                                      compositeChildWeights,
                                      child.child_id,
                                      child.weight ?? 1,
                                    )}
                                    onChange={(e) => {
                                      const next = applyCompositeWeightChange(
                                        compositeWeightDrafts,
                                        compositeChildWeights,
                                        child.child_id,
                                        e.target.value,
                                      );
                                      setCompositeWeightDrafts(next.drafts);
                                      if (next.changed) {
                                        setCompositeChildWeights(next.weights);
                                        setIsDirty(true);
                                      }
                                    }}
                                    onBlur={() => {
                                      const next = commitCompositeWeightBlur(
                                        compositeWeightDrafts,
                                        compositeChildWeights,
                                        child.child_id,
                                        child.weight ?? 1,
                                      );
                                      setCompositeWeightDrafts(next.drafts);
                                      setCompositeChildWeights(next.weights);
                                    }}
                                    style={{
                                      width: 50,
                                      padding: "2px 6px",
                                      fontSize: "11px",
                                      borderRadius: 4,
                                      border: "1px solid var(--border-default)",
                                      background: "transparent",
                                      color: "inherit",
                                      textAlign: "center",
                                    }}
                                  />
                                </Box>
                              )}
                          </Box>
                          <CompositeChildParams params={child.config?.params} />
                        </Box>
                      ))}
                    </Box>
                  </Box>
                </Box>
              )}

              {/* System-eval notice: the prompt is shown read-only so users
                  can see what the built-in evaluation checks, but they don't
                  need to (and can't) edit it. Without this copy, users are
                  unsure whether they're supposed to write a prompt. */}
              {isSystemEval &&
                !isComposite &&
                (evalType === "agent" || evalType === "llm") &&
                dataReady && (
                  <Box
                    sx={{
                      display: "flex",
                      alignItems: "center",
                      gap: 0.75,
                      color: "text.secondary",
                    }}
                  >
                    <Iconify
                      icon="solar:info-circle-linear"
                      width={13}
                      sx={{ flexShrink: 0 }}
                    />
                    <Typography
                      variant="caption"
                      sx={{ fontSize: "11px", lineHeight: 1.4 }}
                    >
                      Built-in evaluation: prompt is pre-configured and shown
                      for reference only.
                    </Typography>
                  </Box>
                )}

              {/* integration S10: a typed eval is edited in Evals; its summary here */}
              {!isComposite && isTypedEvalType(evalType) && (
                <TypedEvalBindingConfig
                  evalType={evalType}
                  evalData={fullEval}
                  templateId={templateId}
                />
              )}

              {/* Agent type — only render after data loads so Quill
                  initializes with the actual instructions content */}
              {!isComposite && evalType === "agent" && dataReady && (
                <InstructionEditor
                  openModelMenuSignal={openModelMenuSignal}
                  outputType={normalizeDecisionOutput(outputType)}
                  choiceCount={Object.keys(choiceScores || {}).length}
                  excludeModels={excludeModels}
                  key={`agent-${templateId}-${promptResetCount}`}
                  value={instructions}
                  onChange={(v) => {
                    setInstructions(v);
                    setIsDirty(true);
                  }}
                  model={model}
                  onModelChange={(v) => {
                    setModel(v);
                    setIsDirty(true);
                  }}
                  templateFormat={templateFormat}
                  onTemplateFormatChange={setTemplateFormat}
                  datasetColumns={datasetColumns}
                  datasetJsonSchemas={datasetJsonSchemas}
                  mappedVariables={sourceMapping}
                  disabled={isInstructionsReadOnly}
                  modelSelectorDisabled={false}
                  mode={agentMode}
                  onModeChange={(v) => {
                    setAgentMode(v);
                    setIsDirty(true);
                  }}
                  useInternet={useInternet}
                  onUseInternetChange={(v) => {
                    setUseInternet(v);
                    setIsDirty(true);
                  }}
                  activeSummary={summaryType}
                  onActiveSummaryChange={(v) => {
                    setSummaryType(v);
                    setIsDirty(true);
                  }}
                  activeConnectorIds={connectorIds}
                  onActiveConnectorIdsChange={(v) => {
                    setConnectorIds(v);
                    setIsDirty(true);
                  }}
                  selectedKBs={knowledgeBaseIds}
                  onSelectedKBsChange={(v) => {
                    setKnowledgeBaseIds(v);
                    setIsDirty(true);
                  }}
                  activeContextOptions={contextOptions}
                  onActiveContextOptionsChange={(v) => {
                    setContextOptions(v);
                    setIsDirty(true);
                  }}
                  hideDatasetContextToggle={source === "task"}
                />
              )}

              {/* LLM type. ModelSelector is rendered inline in
                  LLMPromptEditor's top bar (alongside the template
                  format selector) so LLM-as-a-judge has the same
                  top-bar layout as the agent InstructionEditor. */}
              {!isComposite && evalType === "llm" && dataReady && (
                <>
                  <LLMPromptEditor
                    openModelMenuSignal={openModelMenuSignal}
                    outputType={normalizeDecisionOutput(outputType)}
                    choiceCount={Object.keys(choiceScores || {}).length}
                    excludeModels={excludeModels}
                    key={`llm-${templateId}-${promptResetCount}`}
                    messages={messages}
                    onMessagesChange={(msgs) => {
                      setMessages(msgs);
                      const sysMsg = msgs.find((m) => m.role === "system");
                      if (sysMsg) setInstructions(sysMsg.content);
                      if (hasNonEmptyPromptMessage(msgs)) {
                        setPromptMessageError("");
                      }
                      setIsDirty(true);
                    }}
                    templateFormat={templateFormat}
                    onTemplateFormatChange={setTemplateFormat}
                    model={model}
                    onModelChange={(v) => {
                      setModel(v);
                      setIsDirty(true);
                    }}
                    modelParams={modelParams}
                    onModelParamsChange={(v) => {
                      setModelParams(v);
                      setIsDirty(true);
                    }}
                    datasetColumns={datasetColumns}
                    datasetJsonSchemas={datasetJsonSchemas}
                    disabled={isInstructionsReadOnly}
                    modelSelectorDisabled={false}
                  />
                  <FewShotExamples
                    isJevModel={decision.active}
                    modelLabel={decision.label}
                    selectedDatasets={fewShotExamples}
                    onChange={(v) => {
                      setFewShotExamples(v);
                      setIsDirty(true);
                    }}
                    disabled={isInstructionsReadOnly}
                  />
                  {promptMessageError && (
                    <Typography variant="caption" color="error.main">
                      {promptMessageError}
                    </Typography>
                  )}
                </>
              )}

              {/* Code type */}
              {isRegisteredFunction && (
                <Typography variant="body2" color="text.secondary">
                  Built-in function evaluator. Configure its parameters below;
                  no custom code or model is required.
                </Typography>
              )}
              {!isComposite &&
                evalType === "code" &&
                !isRegisteredFunction &&
                dataReady && (
                <CodeEvalEditor
                  key={`code-${templateId}`}
                  code={code}
                  setCode={(v) => {
                    setCode(v);
                    setIsDirty(true);
                  }}
                  codeLanguage={codeLanguage}
                  setCodeLanguage={(v) => {
                    setCodeLanguage(v);
                    setIsDirty(true);
                  }}
                  datasetColumns={datasetColumns}
                  disabled={isTemplateReadOnly}
                />
              )}

              {/* Output Type (not applicable to composites) */}
              {isComposite || isTypedEvalType(evalType) ? null : evalType ===
                "code" ? (
                <Box>
                  <Typography variant="subtitle2" sx={{ mb: 0.5 }}>
                    Scoring
                  </Typography>
                  <Typography
                    variant="caption"
                    color="text.secondary"
                    sx={{ mb: 1.5, display: "block" }}
                  >
                    Code evaluator returns a score between 0 and 1. Set a pass
                    threshold below.
                  </Typography>
                  <Typography
                    variant="subtitle2"
                    sx={{ mb: 0.5, color: "text.primary" }}
                  >
                    Pass Threshold
                  </Typography>
                  <Typography
                    variant="caption"
                    color="text.secondary"
                    sx={{ mb: 1, display: "block" }}
                  >
                    Scores at or above this threshold are considered a pass.
                  </Typography>
                  <Box
                    sx={{
                      display: "flex",
                      alignItems: "center",
                      gap: 2,
                      px: 1,
                    }}
                  >
                    <Typography variant="caption">0</Typography>
                    <Slider
                      value={Math.round(passThreshold * 100)}
                      onChange={(_, val) => {
                        setPassThreshold(val / 100);
                        setIsDirty(true);
                      }}
                      min={0}
                      max={100}
                      size="small"
                      valueLabelDisplay="auto"
                      valueLabelFormat={(v) => `${Math.round(v)}%`}
                      disabled={false}
                    />
                    <Typography variant="caption">100%</Typography>
                  </Box>
                </Box>
              ) : (
                <OutputTypeConfig
                  isJevModel={decision.active}
                  modelLabel={decision.label}
                  outputType={outputType}
                  onOutputTypeChange={(v) => {
                    setOutputType(v);
                    setIsDirty(true);
                  }}
                  choiceScores={choiceScores}
                  onChoiceScoresChange={(v) => {
                    setChoiceScores(v);
                    setIsDirty(true);
                  }}
                  onChoiceErrorChange={setChoiceError}
                  multiChoice={multiChoice}
                  onMultiChoiceChange={(v) => {
                    setMultiChoice(v);
                    setIsDirty(true);
                  }}
                  passThreshold={passThreshold}
                  onPassThresholdChange={(v) => {
                    setPassThreshold(v);
                    setIsDirty(true);
                  }}
                  disabled={isSystemEval}
                  categoryLocked={isOutputTypeCategoryLocked}
                />
              )}

              {decision.active && (
                <>
                  {decisionQuestionLabel && (
                    <Typography
                      variant="body2"
                      data-testid="decision-question-type"
                    >
                      {`Question type: ${decisionQuestionLabel}`}
                    </Typography>
                  )}
                  <JevOutputConfig
                    outputType={normalizeDecisionOutput(outputType)}
                    choiceScores={choiceScores}
                    mapping={decisionMapping}
                    onChange={(next) => {
                      setDecisionMapping(next);
                      setIsDirty(true);
                    }}
                    errors={decision.errors}
                    locked={decision.locked}
                    modelLabel={decision.label}
                    hasExtraMessages={hasExtraJevMessages(
                      evalType === "llm" ? messages : [],
                    )}
                  />
                  {hasDataInjection && (
                    <Button
                      size="small"
                      onClick={() => {
                        setContextOptions(["variables_only"]);
                        setIsDirty(true);
                      }}
                    >
                      Use only mapped variables
                    </Button>
                  )}
                </>
              )}
              {!isComposite &&
                allowNaApplies({
                  evalType,
                  isSystemEval,
                  decisionModel: decision.active,
                  supportsNa: fullEval?.supports_na,
                }) && (
                  <AllowNaSwitch
                    checked={allowNa}
                    onChange={(v) => {
                      setAllowNa(v);
                      setIsDirty(true);
                    }}
                  />
                )}

              {/* Single-eval concern, LLM/Agent only — code evals don't produce
                  the model traces the feature introspects. */}
              {errorLocalizerAvailable &&
                !isComposite &&
                evalType !== "code" &&
                !isTypedEvalType(evalType) && (
                  <CustomTooltip
                    show={agentEvalLocked}
                    type=""
                    arrow
                    title={ERROR_LOCALIZER_LOCKED_TOOLTIP}
                  >
                    <FormControlLabel
                      control={
                        <Checkbox
                          checked={errorLocalizerActive}
                          disabled={agentEvalLocked}
                          onChange={(e) => {
                            setErrorLocalizerEnabled(e.target.checked);
                            setIsDirty(true);
                          }}
                          size="small"
                        />
                      }
                      label={
                        <Box>
                          <Typography variant="body2" fontWeight={500}>
                            Error Localization
                          </Typography>
                          <Typography
                            variant="caption"
                            color="text.secondary"
                            sx={{ display: "block" }}
                          >
                            Pinpoints which parts of the input caused evaluation
                            failures
                          </Typography>
                        </Box>
                      }
                      sx={{ alignItems: "flex-start" }}
                    />
                  </CustomTooltip>
                )}
            </Box>
          }
          rightPanel={
            <Box
              sx={{
                pl: 2,
                width: "100%",
                minWidth: 0,
                height: "100%",
                display: "flex",
                flexDirection: "column",
              }}
            >
              <Box
                sx={{
                  display: "flex",
                  alignItems: "center",
                  gap: 0.75,
                  mb: 1.5,
                }}
              >
                <Typography
                  variant="body2"
                  fontWeight={600}
                  sx={{ fontSize: "11px" }}
                >
                  {source === "composite"
                    ? "Test Playground"
                    : SOURCE_LABELS[source]
                      ? `${SOURCE_LABELS[source]} — Variable Mapping`
                      : "Variable mapping"}
                </Typography>
                {source === "task" && ROW_TYPE_LABELS[sourceRowType] && (
                  <Chip
                    label={ROW_TYPE_LABELS[sourceRowType]}
                    size="small"
                    sx={{
                      bgcolor: "background.neutral",
                      color: "text.secondary",
                      "& .MuiChip-label": { px: 0.75 },
                    }}
                  />
                )}
              </Box>

              {source === "task" && sourceRowType === "sessions" && (
                <Typography
                  variant="caption"
                  color="text.secondary"
                  sx={{ mb: 1.5 }}
                >
                  conversation_complete includes every turn without shortening.
                  transcript and transcript_full are bounded summaries. If the
                  complete conversation exceeds the model&apos;s context limit,
                  the evaluation reports an error instead of scoring fewer
                  turns.
                </Typography>
              )}

              {source === "task" && sourceId && (
                <Box sx={{ mb: 1.5 }}>
                  <Typography
                    variant="caption"
                    color="text.secondary"
                    sx={{ fontSize: "11px", display: "block", mb: 0.75 }}
                  >
                    Narrow down which{" "}
                    {(ROW_TYPE_LABELS[sourceRowType] || "rows").toLowerCase()}{" "}
                    this task runs on
                  </Typography>
                  <TaskFilterBar
                    control={localFilterForm.control}
                    setValue={localFilterForm.setValue}
                    projectId={sourceId}
                    isSimulator={String(sourceRowType || "")
                      .toLowerCase()
                      .startsWith("voice")}
                    rowType={sourceRowType}
                  />
                </Box>
              )}

              <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", pb: 2 }}>
                {(source === "dataset" ||
                  source === "experiment" ||
                  source === "workbench" ||
                  source === "agent-playground" ||
                  source === "run-experiment" ||
                  source === "run-optimization") && (
                  <DatasetTestMode
                    ref={sourceRef}
                    decisionTest={decisionTest}
                    templateId={templateId}
                    evalType={evalType}
                    isSystemEval={isSystemEval}
                    // shared-edit(F68): include structured jury inputs in dataset mappings.
                    variables={datasetModeVariables}
                    model={evalType === "code" ? "" : model}
                    codeParams={sendableCodeParams}
                    runConfig={decisionRunConfig}
                    onTestResult={handleTestResult}
                    onClearResult={handleClearTestResult}
                    onColumnsLoaded={handleColumnsLoaded}
                    initialDatasetId={sourceId}
                    onReadyChange={handleSourceReadyChange}
                    contextOptions={contextOptions}
                    errorLocalizerEnabled={errorLocalizerActive}
                    initialMapping={evalData?.mapping}
                    {...compositeSourceModeProps}
                    // Hosts that map to a fixed set of named values.
                    sourceColumns={
                      source === "workbench" || source === "agent-playground"
                        ? sourceColumns
                        : null
                    }
                    extraColumns={extraColumns}
                  />
                )}
                {source === "tracing" && (
                  <TracingTestMode
                    ref={sourceRef}
                    decisionTest={decisionTest}
                    templateId={templateId}
                    model={evalType === "code" ? "" : model}
                    variables={sourceModeVariables}
                    codeParams={sendableCodeParams}
                    runConfig={decisionRunConfig}
                    onTestResult={handleTestResult}
                    onClearResult={handleClearTestResult}
                    onColumnsLoaded={handleColumnsLoaded}
                    onReadyChange={handleSourceReadyChange}
                    hasDataInjection={hasDataInjection}
                    errorLocalizerEnabled={errorLocalizerActive}
                    initialMapping={evalData?.mapping}
                    evalType={evalType}
                    evalTypeId={evalTypeId}
                    {...compositeSourceModeProps}
                  />
                )}
                {(source === "simulation" || source === "test") && (
                  <SimulationTestMode
                    ref={sourceRef}
                    decisionTest={decisionTest}
                    templateId={templateId}
                    model={evalType === "code" ? "" : model}
                    variables={sourceModeVariables}
                    codeParams={sendableCodeParams}
                    runConfig={decisionRunConfig}
                    onTestResult={handleTestResult}
                    onClearResult={handleClearTestResult}
                    onColumnsLoaded={handleColumnsLoaded}
                    onReadyChange={handleSourceReadyChange}
                    errorLocalizerEnabled={errorLocalizerActive}
                    initialMapping={evalData?.mapping}
                    initialRunTestId={sourceId}
                    sourceColumns={sourceColumns}
                    {...compositeSourceModeProps}
                  />
                )}
                {source === "create-simulate" && (
                  <CreateSimulationPreviewMode
                    ref={sourceRef}
                    variables={variables}
                    onTestResult={handleTestResult}
                    onClearResult={handleClearTestResult}
                    onColumnsLoaded={handleColumnsLoaded}
                    onReadyChange={handleSourceReadyChange}
                    previewData={sourcePreviewData}
                    initialMapping={evalData?.mapping}
                  />
                )}
                {source === "task" && (
                  <TracingTestMode
                    ref={sourceRef}
                    decisionTest={decisionTest}
                    templateId={templateId}
                    model={evalType === "code" ? "" : model}
                    variables={sourceModeVariables}
                    codeParams={sendableCodeParams}
                    runConfig={decisionRunConfig}
                    onTestResult={handleTestResult}
                    onClearResult={handleClearTestResult}
                    onColumnsLoaded={handleColumnsLoaded}
                    onReadyChange={handleSourceReadyChange}
                    hasDataInjection={hasDataInjection}
                    initialProjectId={sourceId}
                    initialRowType={sourceRowType}
                    requiredVariables={taskRequiredVariables}
                    initialMapping={
                      taskComposite
                        ? { ...evalData?.mapping, ...taskPathEdits }
                        : evalData?.mapping
                    }
                    onMappingEdit={taskComposite ? rememberTaskPath : undefined}
                    errorLocalizerEnabled={errorLocalizerActive}
                    localFilters={localApiFilters}
                    onReadinessChange={handleReadinessChange}
                    taskMapping
                    autoMapVariables={!savedTaskEvalUsesContext}
                    allowCustomFieldPath
                    evalType={evalType}
                    evalTypeId={evalTypeId}
                    {...compositeSourceModeProps}
                  />
                )}
                {source === "custom" && (
                  <DatasetTestMode
                    ref={sourceRef}
                    decisionTest={decisionTest}
                    templateId={templateId}
                    evalType={evalType}
                    isSystemEval={isSystemEval}
                    variables={variables}
                    model={evalType === "code" ? "" : model}
                    codeParams={sendableCodeParams}
                    runConfig={decisionRunConfig}
                    onTestResult={handleTestResult}
                    onClearResult={handleClearTestResult}
                    onColumnsLoaded={handleColumnsLoaded}
                    initialDatasetId={sourceId}
                    onReadyChange={handleSourceReadyChange}
                    contextOptions={contextOptions}
                    errorLocalizerEnabled={errorLocalizerActive}
                    {...compositeSourceModeProps}
                  />
                )}
                {source === "composite" && (
                  // Use the same rich preview component as the eval
                  // details page so users can run the eval against any
                  // source (dataset / tracing / simulation) before
                  // committing it to the composite. The internal tabs
                  // let them switch sources and pick a dataset/trace
                  // even though the composite itself isn't bound yet.
                  <TestPlayground
                    ref={sourceRef}
                    templateId={templateId}
                    evalName={evalName || ""}
                    instructions={evalType === "code" ? "" : instructions}
                    evalType={evalType}
                    evalTypeId={evalTypeId}
                    isSystemEval={isSystemEval}
                    requiredKeys={variables}
                    showVersions={!(isSystemEval && evalType === "code")}
                    onTestResult={handleTestResult}
                    onColumnsLoaded={handleColumnsLoaded}
                    onReadyChange={handleSourceReadyChange}
                    isComposite={false}
                    model={model}
                    functionParamsSchema={functionParamsSchema}
                    configParamsDesc={configParamsDesc}
                    codeParams={sendableCodeParams}
                    runConfig={decisionRunConfig}
                    onCodeParamsChange={setCodeParams}
                  />
                )}

                {source !== "composite" &&
                  visibleCodeParamEntries.length > 0 && (
                    <CodeParamList
                      entries={visibleCodeParamEntries}
                      values={codeParams}
                      descriptions={configParamsDesc}
                      onChange={handleCodeParamChange}
                      mappableParams={ownCodeSplit.configParams}
                      mappedParams={mappedParams}
                      onMappedChange={setParamMapped}
                    />
                  )}
              </Box>
            </Box>
          }
        />
      </Box>

      {isEditMode &&
        normalizedFullEval?.owner === "user" &&
        (source === "dataset" ||
          source === "experiment" ||
          source === "run-optimization") && (
          <Typography variant="caption" color="text.secondary">
            Saving settings can create a new template-wide default version.
          </Typography>
        )}

      {/* ── Bottom action bar (same as EvalDetailPage) ── */}
      {/* On a phone a status line takes its own row above the buttons
          instead of being squeezed into a narrow column beside them. */}
      <Box
        data-testid="eval-config-action-bar"
        sx={(theme) => ({
          display: "flex",
          justifyContent: "flex-end",
          alignItems: "center",
          gap: 1,
          pt: 1.5,
          borderTop: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
          pb: 0.5,
          [theme.breakpoints.down("sm")]: {
            flexWrap: "wrap",
            "& > .MuiTypography-root": { flexBasis: "100%" },
          },
        })}
      >
        {testError && (
          <Typography
            variant="caption"
            color="error.main"
            sx={{ mr: "auto", fontSize: "11px", maxWidth: 300 }}
            noWrap
          >
            {testError}
          </Typography>
        )}
        {testPassed && !testError && (
          <Box
            sx={{ display: "flex", alignItems: "center", gap: 0.5, mr: "auto" }}
          >
            <Iconify
              icon="solar:check-circle-bold"
              width={14}
              sx={{ color: "success.main" }}
            />
            <Typography
              variant="caption"
              color="success.main"
              sx={{ fontSize: "11px" }}
            >
              Test completed
            </Typography>
          </Box>
        )}
        {/* When composing a parent eval there's no dataset to map
            against, so we drop the "map all variables" requirement and
            let the user confirm the picked child with version + scoring
            settings only. */}
        {source !== "composite" &&
          !sourceReady &&
          !hasDataInjection &&
          !testError &&
          !testPassed && (
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ mr: "auto", fontSize: "11px" }}
            >
              {source === "task" && sourceBlocker
                ? sourceBlocker
                : "Map all variables to enable testing & adding"}
            </Typography>
          )}
        {schemaBlocker && (
          <Typography
            variant="caption"
            role="status"
            color="text.secondary"
            sx={{ fontSize: "11px" }}
          >
            {schemaBlocker}
            {childInputsFailed && (
              <Button size="small" onClick={retrySchema}>
                Retry loading inputs
              </Button>
            )}
          </Typography>
        )}
        {hasPendingChanges &&
          (bindingEdit || (sourceReady && !testPassed && !testError)) && (
            <Typography
              variant="caption"
              color="warning.main"
              sx={{ mr: "auto", fontSize: "11px" }}
            >
              Unsaved changes
            </Typography>
          )}

        {source !== "composite" &&
          source !== "workbench" &&
          source !== "create-simulate" &&
          // W7 (H-S10b): a remote scorer is tested on one row in Evals
          // (Edit in Evals); this panel's test has nothing to run for it.
          evalType !== "remote" &&
          (() => {
            // LLM evals may keep prompt content in User / Assistant turns
            // even if the System-derived instructions field is empty.
            const hasInstructions =
              !!(instructions || "").trim() ||
              (evalType === "llm" &&
                Array.isArray(messages) &&
                messages.some((m) => (m?.content || "").trim()));
            const hasVariables =
              Array.isArray(variables) && variables.length > 0;

            let testDisabled = Boolean(decision.blockedReason);
            let testDisabledReason = decision.blockedReason;

            if (isTesting) {
              testDisabled = true;
              testDisabledReason = "Test is already running.";
            } else if (isComposite) {
              // Composite templates have no instructions/variables of their
              // own — they're driven by child evaluations + required_keys.
              // Skip the content checks; sourceReady below still applies.
            } else if (evalType === "code") {
              if (!isRegisteredFunction && !(code || "").trim()) {
                testDisabled = true;
                testDisabledReason = "Write some code before running a test.";
              } else {
                const missingRequiredParam = visibleCodeParamEntries.find(
                  ([key, schema]) => {
                    if (!schema?.required) return false;
                    if (schema.nullable) return false;
                    if (schema.default !== null && schema.default !== undefined)
                      return false;
                    const v = codeParams[key];
                    return (
                      v === undefined ||
                      v === null ||
                      (typeof v === "string" && v.trim() === "")
                    );
                  },
                );
                if (missingRequiredParam) {
                  testDisabled = true;
                  testDisabledReason = `Set ${missingRequiredParam[0]} before running a test.`;
                }
              }
            } else if (!hasInstructions) {
              testDisabled = true;
              testDisabledReason = "Add instructions before running a test.";
            } else if (!hasVariables && !hasDataInjection) {
              testDisabled = true;
              testDisabledReason =
                templateFormat === "jinja"
                  ? "Your Jinja template has no variables. Reference an input with a {{ variable }} expression or a {% ... %} block (e.g. {{ input }}) so test input can be passed in."
                  : "Your Mustache template has no variables. Add a {{variable}} placeholder (e.g. {{input}}) so test input can be passed in.";
            }

            if (!testDisabled && childInputsPending) {
              testDisabled = true;
              testDisabledReason = "Loading child evaluation inputs.";
            }

            if (!testDisabled && !sourceReady && !hasDataInjection) {
              testDisabled = true;
              testDisabledReason =
                source === "task" && sourceBlocker
                  ? sourceBlocker
                  : "Map all variables before running a test.";
            }

            return (
              <ShowComponent condition={!hasDataInjection}>
                <CustomTooltip
                  show={testDisabled && !!testDisabledReason}
                  type=""
                  title={testDisabledReason}
                  arrow
                >
                  <span>
                    <Button
                      variant="outlined"
                      color="primary"
                      size="small"
                      onClick={handleTestEvaluation}
                      disabled={testDisabled || taskMappingBlocked}
                      startIcon={
                        isTesting ? (
                          <CircularProgress size={14} />
                        ) : (
                          <Iconify icon="solar:play-circle-linear" width={14} />
                        )
                      }
                    >
                      {isTesting ? "Testing..." : "Test Evaluation"}
                    </Button>
                  </span>
                </CustomTooltip>
              </ShowComponent>
            );
          })()}

        {(() => {
          // LLM evals may keep prompt content in User / Assistant turns
          // even if the System-derived instructions field is empty.
          const hasInstructions =
            !!(instructions || "").trim() ||
            (evalType === "llm" &&
              Array.isArray(messages) &&
              messages.some((m) => (m?.content || "").trim()));
          const hasVariables = Array.isArray(variables) && variables.length > 0;
          const actionLabel =
            source === "composite"
              ? "adding this evaluation to the composite"
              : isEditMode
                ? "updating this evaluation"
                : "adding this evaluation";

          let addDisabled = Boolean(decision.blockedReason);
          let addDisabledReason = decision.blockedReason;

          if (isComposite || isTypedEvalType(evalType)) {
            // Composite templates have no instructions/variables of their
            // own — they're driven by child evaluations + required_keys.
            // W7 (H-S10b): a typed eval (a decision tree, a remote scorer)
            // is defined on its own tab in Evals, not by instructions here.
            // Skip the content checks; sourceReady below still applies.
          } else if (evalType === "code") {
            if (!isRegisteredFunction && !(code || "").trim()) {
              addDisabled = true;
              addDisabledReason = `Write some code before ${actionLabel}.`;
            } else {
              // Mirror BE's required-param check so the round-trip never happens.
              const missingRequiredParam = visibleCodeParamEntries.find(
                ([key, schema]) => {
                  if (!schema?.required) return false;
                  if (schema.nullable) return false;
                  if (schema.default !== null && schema.default !== undefined)
                    return false;
                  const v = codeParams[key];
                  return (
                    v === undefined ||
                    v === null ||
                    (typeof v === "string" && v.trim() === "")
                  );
                },
              );
              if (missingRequiredParam) {
                addDisabled = true;
                addDisabledReason = `Set ${missingRequiredParam[0]} before ${actionLabel}.`;
              }
            }
          } else if (!hasInstructions) {
            addDisabled = true;
            addDisabledReason = `Add instructions before ${actionLabel}.`;
          } else if (!hasVariables && !hasDataInjection) {
            addDisabled = true;
            // A system eval's template can't be edited here (isSystemEval
            // locks it read-only), so with requireInputs on, telling the
            // user to add a {{variable}} to it is a dead end — say why the
            // add is actually blocked instead.
            addDisabledReason =
              requireInputs && isSystemEval
                ? "This evaluation has no inputs to map, so it can't run in an environment."
                : templateFormat === "jinja"
                  ? `Your Jinja template has no variables. Reference an input with a {{ variable }} expression or a {% ... %} block (e.g. {{ input }}) before ${actionLabel}.`
                  : `Your Mustache template has no variables. Add a {{variable}} placeholder (e.g. {{input}}) before ${actionLabel}.`;
          }

          if (!addDisabled && requireInputs && variables.length === 0) {
            addDisabled = true;
            addDisabledReason =
              "This evaluation has no inputs to map, so it can't run in an environment.";
          }

          if (!addDisabled && source !== "composite" && childInputsPending) {
            addDisabled = true;
            addDisabledReason = "Loading child evaluation inputs.";
          }

          if (
            !addDisabled &&
            source !== "composite" &&
            !sourceReady &&
            !hasDataInjection
          ) {
            addDisabled = true;
            addDisabledReason =
              source === "task" && sourceBlocker
                ? sourceBlocker
                : `Map all variables before ${actionLabel}.`;
          }
          // Adding an evaluation as it was saved is never held up; only the
          // choices edited here are.
          if (!addDisabled && choiceError && isDirty) {
            addDisabled = true;
            addDisabledReason = choiceError;
          }
          if (!addDisabled && !canUpdate) {
            addDisabled = true;
            addDisabledReason = "No changes to save.";
          }

          return (
            <CustomTooltip
              show={addDisabled && !!addDisabledReason}
              type=""
              title={addDisabledReason}
              arrow
            >
              <span>
                <LoadingButton
                  variant="contained"
                  color="primary"
                  size="small"
                  loading={isSaving}
                  onClick={handleAdd}
                  disabled={addDisabled || !canUpdate || taskMappingBlocked}
                >
                  {primaryLabel ||
                    (source === "composite"
                      ? "Add to Composite"
                      : isEditMode
                        ? "Update Evaluation"
                        : "Add Evaluation")}
                </LoadingButton>
              </span>
            </CustomTooltip>
          );
        })()}
      </Box>
      <ConfirmDialog
        open={pinnedEditPromptOpen}
        onClose={() => setPinnedEditPromptOpen(false)}
        title={PINNED_EDIT_COPY.title[pinnedEditKind || "prompt"](
          confirmVersion,
        )}
        cancelLabel={PINNED_EDIT_COPY.cancel}
        content={
          <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
            <Typography variant="body2">
              {runsDefaultVersion
                ? PINNED_EDIT_COPY.defaultBody(confirmVersion)
                : PINNED_EDIT_COPY.body(confirmVersion)}
            </Typography>
            {isSystemEval ? (
              <Typography variant="body2">
                {PINNED_EDIT_COPY.systemNote}
              </Typography>
            ) : (
              <Box>
                <Typography variant="body2" fontWeight={600}>
                  {PINNED_EDIT_COPY.save[pinnedEditAction]}
                </Typography>
                <Typography variant="body2">
                  {runsDefaultVersion
                    ? PINNED_EDIT_COPY.defaultSaveLine(confirmVersion)
                    : PINNED_EDIT_COPY.saveLine[pinnedEditAction]}
                </Typography>
              </Box>
            )}
            <Box>
              <Typography variant="body2" fontWeight={600}>
                {PINNED_EDIT_COPY.asSaved[pinnedEditAction](confirmVersion)}
              </Typography>
              <Typography variant="body2">
                {PINNED_EDIT_COPY.asSavedLine(
                  confirmVersion,
                  modelDisplayNameOf(versionModel),
                )}
              </Typography>
            </Box>
          </Box>
        }
        action={
          <>
            <Button
              size="small"
              variant="outlined"
              color="primary"
              onClick={handleAddAsSaved}
            >
              {PINNED_EDIT_COPY.asSaved[pinnedEditAction](confirmVersion)}
            </Button>
            {!isSystemEval && (
              <Button
                size="small"
                variant="contained"
                color="primary"
                onClick={handleSaveEditsAndAdd}
              >
                {PINNED_EDIT_COPY.save[pinnedEditAction]}
              </Button>
            )}
          </>
        }
      />
    </Box>
  );
};

EvalPickerConfigFull.propTypes = {
  evalData: PropTypes.object.isRequired,
  onBack: PropTypes.func.isRequired,
  onSave: PropTypes.func.isRequired,
  isSaving: PropTypes.bool,
  progress: PropTypes.node,
  primaryLabel: PropTypes.string,
  showClose: PropTypes.bool,
};

/**
 * W1: the evaluator picker's model menus list decision models (BYOK), and
 * the picker saves the decision question with the eval.
 */
const EvalPickerConfigFullWithDecisions = (props) => (
  <DecisionJudgesContext.Provider value>
    <EvalPickerConfigFull
      key={props.evalData?.userEvalId || props.evalData?.id}
      {...props}
    />
  </DecisionJudgesContext.Provider>
);
EvalPickerConfigFullWithDecisions.propTypes = EvalPickerConfigFull.propTypes;

export default EvalPickerConfigFullWithDecisions;
