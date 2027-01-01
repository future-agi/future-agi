import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Divider,
  IconButton,
  Slider,
  Tab,
  TextField,
  Typography,
  useMediaQuery,
  useTheme,
} from "@mui/material";
import { SegmentedTabs } from "src/components/tabs/tabs";
import { LoadingButton } from "@mui/lab";
import PropTypes from "prop-types";
import React, {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";
import { useWatch } from "react-hook-form";
import Iconify from "src/components/iconify";
import { visuallyHidden } from "src/components/empty-state/useCopyCode";
import { ShowComponent } from "src/components/show/ShowComponent";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import ResizablePanels from "src/components/resizablePanels/ResizablePanels";
import TaskFilterBar from "src/sections/tasks/components/TaskFilterBar";
import { buildApiFilterArray } from "src/sections/tasks/components/TaskLivePreview";
import { ROW_TYPE_LABELS } from "src/utils/constants";
import { useSnackbar } from "notistack";
import { useFeatureLocked, CAPABILITY } from "src/hooks/useCapabilities";

// Same components as EvalCreatePage
import { useCreateEval } from "src/sections/evals/hooks/useCreateEval";
import { useUpdateEval } from "src/sections/evals/hooks/useEvalDetail";
import { useCreateCompositeEval } from "src/sections/evals/hooks/useCompositeEval";
import { FAGI_MODEL_VALUES } from "src/sections/evals/components/ModelSelector";
import InstructionEditor from "src/sections/evals/components/InstructionEditor";
import { extractJinjaVariables } from "src/utils/jinjaVariables";
import LLMPromptEditor from "src/sections/evals/components/LLMPromptEditor";
import CodeEvalEditor from "src/sections/evals/components/CodeEvalEditor";
import OutputTypeConfig from "src/sections/evals/components/OutputTypeConfig";
import FewShotExamples from "src/sections/evals/components/FewShotExamples";
import JevOutputConfig from "src/sections/evals/components/JevOutputConfig";
import { hasExtraJevMessages } from "src/sections/evals/utils/jevMapping";
import useDecisionBinding from "./useDecisionBinding";
import CompositeDetailPanel from "src/sections/evals/components/CompositeDetailPanel";
import TestPlayground from "src/sections/evals/components/TestPlayground";
import { useCompositeChildrenUnionKeys } from "src/sections/evals/hooks/useCompositeChildrenKeys";
import DatasetTestMode from "src/sections/evals/components/DatasetTestMode";
import TracingTestMode from "src/sections/evals/components/TracingTestMode";
import SimulationTestMode from "src/sections/evals/components/SimulationTestMode";
import { useEvalPickerContext } from "./context/EvalPickerContext";
import AllowNaSwitch from "./AllowNaSwitch";
import { createNameErrorOf } from "src/sections/evals/components/createNameError";
import { allowNaApplies } from "./allowNaModel";
import { buildCompositeChildConfigs } from "src/sections/evals/Helpers/compositeRuntimeConfig";
import CodeParamList from "./CodeParamList";
import useMappedCodeParams from "./hooks/useMappedCodeParams";
import {
  contextOptionsForRowType,
  defaultExperimentEvalName,
  splitCodeEvaluateParams,
  sendableContextOptions,
} from "./evalPickerConfigUtils";
import { useParams } from "react-router";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";

const TRACING_ROW_TYPE_TO_KEY = {
  Span: "spans",
  Trace: "traces",
  Session: "sessions",
  VoiceCall: "voiceCalls",
};

const dataInjectionFromContextOptions = (opts) => {
  if (
    !opts ||
    opts.length === 0 ||
    (opts.length === 1 && opts[0] === "variables_only")
  ) {
    return { variables_only: true };
  }
  const flags = {};
  if (opts.includes("dataset_row")) flags.full_row = true;
  if (opts.includes("span_context")) flags.span_context = true;
  if (opts.includes("trace_context")) flags.trace_context = true;
  if (opts.includes("session_context")) flags.session_context = true;
  if (opts.includes("call_context")) flags.call_context = true;
  return Object.keys(flags).length > 0 ? flags : { variables_only: true };
};

const PYTHON_CODE_TEMPLATE = `from typing import Any

def evaluate(input: Any, output: Any, expected: Any, context: dict, **kwargs):
    # Your evaluation logic here
    return {"score": 1.0, "reason": "Evaluation passed"}
`;

// Code is always listed, as on Create evaluation; where the deployment does
// not run code evaluations it shows turned off, with the sentence the
// capabilities answer carries.
const EVAL_TYPE_TABS = [
  { value: "agent", label: "Agents" },
  { value: "llm", label: "LLM-As-A-Judge" },
  { value: "code", label: "Code" },
];

// Top-level mode toggle — mirrors EvalCreatePage so the drawer and the
// full page offer the same composite affordance. Composite lives under
// its own mode rather than as a flat 4th eval-type tab because its
// config surface is structurally different (no model / prompt / code,
// child picker + weights instead).
const MODE_TABS = [
  { value: "single", label: "Single" },
  { value: "composite", label: "Composite" },
];

// The new eval's name is reused as the binding name when it is added to
// the current context, and the binding name is capped at 50 characters.
const EVAL_NAME_MAX_LENGTH = 50;

// Phone layout of the resizable split: the open pane takes the full width,
// the other pane and the resize handle are hidden. Both panes stay mounted,
// so the mapping and test state survive switching between them.
const phonePanesSx = (pane) => ({
  flex: 1,
  minHeight: 0,
  pt: 1.5,
  "& > .panels-container > .first-panel, & > .panels-container > .second-panel":
    { width: "100% !important" },
  "& > .panels-container > .divider-handle": { display: "none" },
  [`& > .panels-container > .${pane === "details" ? "second" : "first"}-panel`]:
    { display: "none" },
});

const SOURCE_LABELS = {
  dataset: "Dataset",
  tracing: "Tracing",
  simulation: "Simulation",
  task: "Task",
  custom: "Custom",
};

const EvalPickerCreateNew = ({ onBack, onSave }) => {
  const {
    source,
    sourceId,
    sourceRowType,
    sourceColumns,
    excludeModels,
    setSelectedEval,
    setStep,
    onFiltersChange,
    sourceTimeWindow,
    filterForm: localFilterForm,
    requireInputs,
    hideCompositeCreate,
    defaultContextOptions,
    existingEvals,
    takenEvalNames,
  } = useEvalPickerContext();
  const { enqueueSnackbar } = useSnackbar();
  // Fail closed while capabilities load (both flags true) so we never flash
  // Turing models or agent evals as available before the fetch resolves.
  const { locked: fagiLocked, isLoading: capabilitiesLoading } =
    useFeatureLocked(CAPABILITY.TURING_MODELS);
  const { locked: agentEvalLocked } = useFeatureLocked(CAPABILITY.AGENTIC_EVAL);
  // Code is off only on the server's answer that carries its sentence; while
  // loading, on a failed read or on an older server it works as before.
  const { locked: codeEvalsLocked, reason: codeEvalsReason } = useFeatureLocked(
    CAPABILITY.CUSTOM_CODE_EVALS,
  );
  const codeEvalsOff = codeEvalsLocked && Boolean(codeEvalsReason);
  const codeEvalsReasonId = useId();
  // Confirmed denial (loaded AND not allowed). Seed model/evalType defaults raw
  // and only strip them on confirmed denial — seeding off `locked` (true while
  // loading) blanks the default model / flips the eval type for entitled users.
  const fagiModelsDenied = fagiLocked && !capabilitiesLoading;
  const createEval = useCreateEval();
  const createComposite = useCreateCompositeEval();
  const sourceRef = useRef(null);
  const { testId, executionId } = useParams();
  // Form state (same as EvalCreatePage)
  const [name, setName] = useState("");
  const [mode, setMode] = useState("single");
  const [evalType, setEvalType] = useState("agent");
  const [instructions, setInstructions] = useState("");
  const [code, setCode] = useState(PYTHON_CODE_TEMPLATE);
  const [codeLanguage, setCodeLanguage] = useState("python");
  const [model, setModel] = useState("turing_large");
  const [openModelMenuSignal, setOpenModelMenuSignal] = useState(0);
  const [outputType, setOutputType] = useState("pass_fail");
  const [passThreshold, setPassThreshold] = useState(0.5);
  // W1-4: the judge may answer N/A (saved on the template as allow_na).
  const [allowNa, setAllowNa] = useState(false);
  const [choiceScores, setChoiceScores] = useState({});
  // Why the choices on screen cannot be saved (OutputTypeConfig).
  const [choiceError, setChoiceError] = useState("");
  const [decisionMapping, setDecisionMapping] = useState({});
  const [agentMode, setAgentMode] = useState("agent");
  const [description, setDescription] = useState("");
  const [tags, setTags] = useState([]);
  const [fewShotExamples, setFewShotExamples] = useState([]);
  const [messages, setMessages] = useState([{ role: "system", content: "" }]);
  const [templateFormat, setTemplateFormat] = useState("mustache");
  const [datasetColumns, setDatasetColumns] = useState([]);
  const [datasetJsonSchemas, setDatasetJsonSchemas] = useState({});
  const [contextOptions, setContextOptions] = useState(
    () =>
      (Array.isArray(defaultContextOptions) && defaultContextOptions.length
        ? [...defaultContextOptions]
        : null) ||
      contextOptionsForRowType(sourceRowType) || ["variables_only"],
  );

  const evalTypeDefaulted = useRef(false);
  useEffect(() => {
    if (capabilitiesLoading || evalTypeDefaulted.current) return;
    evalTypeDefaulted.current = true;
    setEvalType(agentEvalLocked ? "llm" : "agent");
  }, [capabilitiesLoading, agentEvalLocked]);

  // Drop the seeded Turing default only once denial is confirmed, so entitled
  // users keep "turing_large" through the capabilities fetch.
  useEffect(() => {
    if (fagiModelsDenied && FAGI_MODEL_VALUES.has(model)) setModel("");
  }, [fagiModelsDenied, model]);

  const handleSourceRowTypeChange = useCallback((rt) => {
    const map = TRACING_ROW_TYPE_TO_KEY;
    const key = map[rt];
    const seeded = key ? contextOptionsForRowType(key) : null;
    if (seeded) setContextOptions(seeded);
  }, []);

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

  // Composite eval state (only used when evalType === "composite")
  const [selectedChildren, setSelectedChildren] = useState([]);
  const [childWeights, setChildWeights] = useState({});
  const [aggregationEnabled, setAggregationEnabled] = useState(true);
  const [aggregationFunction, setAggregationFunction] =
    useState("weighted_avg");
  const [compositeChildAxis, setCompositeChildAxis] = useState("pass_fail");
  // Union of every child template's required_keys — drives the top
  // TestPlayground so the user sees inputs for all child variables.
  const compositeUnionKeys = useCompositeChildrenUnionKeys(selectedChildren);
  const compositeAdhocConfig = useMemo(
    () =>
      mode !== "composite"
        ? null
        : {
            child_template_ids: selectedChildren.map((c) => c.child_id),
            child_configs: buildCompositeChildConfigs(selectedChildren),
            aggregation_enabled: aggregationEnabled,
            aggregation_function: aggregationFunction,
            composite_child_axis: compositeChildAxis || "",
            child_weights:
              Object.keys(childWeights || {}).length > 0 ? childWeights : null,
            pass_threshold: passThreshold ?? 0.5,
          },
    [
      mode,
      selectedChildren,
      aggregationEnabled,
      aggregationFunction,
      compositeChildAxis,
      childWeights,
      passThreshold,
    ],
  );

  // Draft management
  const [draftId, setDraftId] = useState(null);
  const [draftError, setDraftError] = useState(null);
  const [draftAttempt, setDraftAttempt] = useState(0);
  const [isDraftPending, setIsDraftPending] = useState(false);
  const updateDraft = useUpdateEval(draftId, { isDraft: true });
  const publishDraft = useUpdateEval(draftId, { isDraft: false });
  const draftCreating = useRef(false);

  // Test state
  const [isTesting, setIsTesting] = useState(false);
  const [testPassed, setTestPassed] = useState(false);
  const [testError, setTestError] = useState(null);
  const [sourceReady, setSourceReady] = useState(false);
  const [sourceMapping, setSourceMapping] = useState({});
  const [codeParams, setCodeParams] = useState({});
  // Static params of a code eval: a parameter with an int, float, bool or str
  // literal default (e.g. `max_words_length=100`). Every other named param
  // stays a mapping row.
  const liveCodeSplit = useMemo(
    () =>
      evalType === "code" ? splitCodeEvaluateParams(code, codeLanguage) : null,
    [evalType, code, codeLanguage],
  );
  const codeParamEntries = useMemo(
    () => Object.entries(liveCodeSplit?.functionParamsSchema || {}),
    [liveCodeSplit],
  );
  const { mappedParams, setParamMapped, sentMapping } = useMappedCodeParams({
    configParams: liveCodeSplit?.configParams,
    mapping: sourceMapping,
  });
  // Only values for params the code still declares: a value left from a
  // renamed or removed param would fail the backend's unknown-params check.
  // A mapped param has its value in the mapping.
  const sendableCodeParams = useMemo(() => {
    const declared = new Set(codeParamEntries.map(([key]) => key));
    return Object.fromEntries(
      Object.entries(codeParams).filter(
        ([key, value]) =>
          declared.has(key) &&
          !mappedParams.includes(key) &&
          value !== undefined,
      ),
    );
  }, [codeParams, codeParamEntries, mappedParams]);
  const handleCodeParamChange = useCallback((key, value) => {
    setCodeParams((prev) => ({ ...prev, [key]: value }));
  }, []);
  const [isSaving, setIsSaving] = useState(false);
  // Inline field-level validation errors. Cleared on the corresponding
  // field edit so the form feels responsive rather than nagging.
  const [errors, setErrors] = useState({});
  // On a phone the details form and the variable mapping / test pane are
  // shown one at a time at the drawer's full width; from sm up they sit side
  // by side in the resizable split.
  const theme = useTheme();
  const isPhone = useMediaQuery(theme.breakpoints.down("sm"));
  const [phonePane, setPhonePane] = useState("details");
  // A save blocked by a details field brings the details form back into
  // view, so the flagged field is on screen.
  useEffect(() => {
    if (
      errors.name ||
      errors.instructions ||
      errors.passThreshold ||
      errors.choiceScores
    ) {
      setPhonePane("details");
    }
  }, [errors]);
  // Opens the model menu in the details form. On a phone the details form is
  // brought into view first, so the menu opens next to its model pill.
  const openModelMenu = useCallback(() => {
    setPhonePane("details");
    setOpenModelMenuSignal((n) => n + 1);
  }, []);

  const handleColumnsLoaded = useCallback((cols, jsonSchemas) => {
    setDatasetColumns(cols || []);
    setDatasetJsonSchemas(jsonSchemas || {});
  }, []);

  const handleSourceReadyChange = useCallback(
    (ready, mapping) => {
      setSourceReady(ready);
      if (mapping) setSourceMapping(mapping);
      if (ready && errors.mapping)
        setErrors((prev) => ({ ...prev, mapping: undefined }));
    },
    [errors.mapping],
  );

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

  // Create draft on mount.
  // Must include `is_draft: true` — the backend EvalTemplateCreateV2View
  // validates `instructions`, name format and uniqueness on non-draft
  // creates. Without the flag we get a "Instructions are required" 400
  // the moment the user clicks "Create New Eval", before they've typed
  // anything. EvalCreatePage uses the same flag for the same reason.
  useEffect(() => {
    if (draftCreating.current || draftId) return;
    draftCreating.current = true;
    setIsDraftPending(true);
    (async () => {
      try {
        const data = await createEval.mutateAsync({
          is_draft: true,
          // eval_type: "agent",
          output_type: "pass_fail",
          model: "turing_large",
          pass_threshold: 0.5,
        });
        if (!data?.id) throw new Error("Draft response missing id");
        setDraftId(data.id);
        setDraftError(null);
      } catch {
        setDraftError("Draft not ready yet, please try again");
      } finally {
        draftCreating.current = false;
        setIsDraftPending(false);
      }
    })();
  }, [draftAttempt]); // eslint-disable-line react-hooks/exhaustive-deps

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
    messages: evalType === "llm" ? messages : [],
    isComposite: mode === "composite",
    config: {
      few_shot_examples: fewShotExamples,
      ...(evalType === "agent"
        ? {
            agent_mode: agentMode,
            data_injection: dataInjectionFromContextOptions(sentContextOptions),
          }
        : {}),
    },
  });

  // Auto-save to draft
  const buildPayload = useCallback(
    () => ({
      eval_type: evalType,
      instructions: evalType === "code" ? undefined : instructions || undefined,
      code: evalType === "code" ? code : undefined,
      code_language: evalType === "code" ? codeLanguage : undefined,
      model,
      output_type: outputType,
      pass_threshold: passThreshold,
      choice_scores:
        Object.keys(choiceScores || {}).length > 0 ? choiceScores : null,
      messages: evalType === "llm" ? messages : undefined,
      few_shot_examples:
        evalType === "llm"
          ? fewShotExamples.map((ds) => ({ id: ds.id, name: ds.name }))
          : undefined,
      template_format: templateFormat,
      ...(decision.active ? decision.payload : {}),
      mode: evalType === "agent" ? agentMode : undefined,
      data_injection:
        evalType === "agent"
          ? dataInjectionFromContextOptions(sentContextOptions)
          : undefined,
      ...(allowNaApplies({ evalType }) ? { allow_na: allowNa } : {}),
    }),
    [
      allowNa,
      evalType,
      instructions,
      code,
      codeLanguage,
      model,
      outputType,
      passThreshold,
      choiceScores,
      messages,
      fewShotExamples,
      templateFormat,
      sentContextOptions,
      agentMode,
      decision.active,
      decision.payload,
    ],
  );

  const autoSaveTimer = useRef(null);
  const skipFirst = useRef(true);
  useEffect(() => {
    // Do not autosave a half-authored rubric or incompatible typed setup.
    if (!draftId || decision.blockedReason) return;
    if (skipFirst.current) {
      skipFirst.current = false;
      return;
    }
    if (autoSaveTimer.current) clearTimeout(autoSaveTimer.current);
    autoSaveTimer.current = setTimeout(() => {
      updateDraft.mutate(buildPayload());
    }, 800);
    return () => {
      if (autoSaveTimer.current) clearTimeout(autoSaveTimer.current);
    };
  }, [draftId, buildPayload, decision.blockedReason]); // eslint-disable-line react-hooks/exhaustive-deps

  // Test
  const handleTestEvaluation = useCallback(async () => {
    if (decision.blockedReason) {
      enqueueSnackbar(decision.blockedReason, { variant: "error" });
      return;
    }
    // options-truth L3 G2 (evals:create-new): a composite tests its unsaved
    // children, weights and aggregation (execute-adhoc), no draft needed.
    // On a phone a started test shows the test pane, where its result lands.
    if (mode === "composite") {
      setPhonePane("test");
      setIsTesting(true);
      setTestError(null);
      setTestPassed(false);
      sourceRef.current?.runTest?.();
      setTimeout(() => setIsTesting((v) => (v ? false : v)), 60000);
      return;
    }
    if (fagiLocked && evalType !== "code" && !model) {
      enqueueSnackbar("Please select a model.", { variant: "error" });
      openModelMenu();
      return;
    }
    if (!draftId) return;
    setPhonePane("test");
    setIsTesting(true);
    setTestError(null);
    setTestPassed(false);
    try {
      await updateDraft.mutateAsync(buildPayload());
      sourceRef.current?.runTest?.(draftId);
      setTimeout(() => setIsTesting((v) => (v ? false : v)), 60000);
    } catch (error) {
      handleTestResult(
        false,
        getSafeActionErrorMessage(error, "Failed to test evaluation"),
      );
    }
  }, [
    draftId,
    mode,
    fagiLocked,
    evalType,
    model,
    buildPayload,
    updateDraft,
    handleTestResult,
    enqueueSnackbar,
    openModelMenu,
    decision.blockedReason,
  ]);

  const hasDataInjection = useMemo(
    () =>
      evalType === "agent" &&
      (source === "task" || source === "tracing") &&
      Array.isArray(contextOptions) &&
      contextOptions.some((o) => o && o !== "variables_only"),
    [evalType, source, contextOptions],
  );

  // Validate all required fields for single-eval mode. Composite mode has
  // its own light validation (name + at least one child) inside
  // handleSaveAndAddComposite, so this gate is only applied to the
  // single path. Returns true if valid; sets inline errors and returns
  // false otherwise.
  const validate = useCallback(() => {
    const next = {};

    // Name rules
    if (!name.trim()) {
      next.name = "Eval name is required";
    } else if (!/^[a-z0-9_-]+$/.test(name)) {
      next.name =
        "Name can only contain lowercase letters, numbers, underscores, and hyphens";
    } else if (/^[-_]|[-_]$/.test(name)) {
      next.name =
        "Name cannot start or end with hyphens (-) or underscores (_)";
    } else if (/_-|-_/.test(name)) {
      next.name = "Name cannot contain consecutive separators (_- or -_)";
    } else if (name.trim().length > EVAL_NAME_MAX_LENGTH) {
      next.name = `Name must be ${EVAL_NAME_MAX_LENGTH} characters or fewer`;
    }

    // Instructions / code rules
    if (evalType === "code") {
      if (!code.trim()) next.instructions = "Code is required";
    } else if (!instructions.trim()) {
      next.instructions = "Instructions are required";
    } else if (instructions.trim().length < 10) {
      next.instructions = "Instructions must be at least 10 characters.";
    } else if (!hasDataInjection) {
      const hasVar =
        templateFormat === "jinja"
          ? extractJinjaVariables(instructions).length > 0
          : /\{\{\s*[^{}]+?\s*\}\}/.test(instructions);
      if (!hasVar) {
        const dialect = templateFormat === "jinja" ? "Jinja" : "Mustache";
        next.instructions = `Instructions must contain at least one ${dialect} variable (e.g. {{input}})`;
      }
    }

    if (!sourceReady && source !== "composite" && !hasDataInjection) {
      next.mapping = "Map all variables before saving";
    }

    // pass_threshold must be 0–1
    if (passThreshold < 0 || passThreshold > 1) {
      next.passThreshold = "pass_threshold must be between 0 and 1";
    }

    // choice_scores required and valid for deterministic output
    if (outputType === "deterministic") {
      if (!choiceScores || Object.keys(choiceScores).length === 0) {
        next.choiceScores =
          "choice_scores is required when output_type is 'deterministic'";
      } else {
        const invalid = Object.entries(choiceScores).find(
          ([k, v]) => !k.trim() || typeof v !== "number" || v < 0 || v > 1,
        );
        if (invalid) {
          next.choiceScores = `Choice '${invalid[0]}' score must be between 0 and 1`;
        }
      }
    }

    setErrors(next);
    return Object.keys(next).length === 0;
  }, [
    name,
    evalType,
    code,
    instructions,
    sourceReady,
    source,
    passThreshold,
    outputType,
    choiceScores,
    hasDataInjection,
  ]);

  // Field-change wrappers — set the value and clear the corresponding
  // inline error so the user sees immediate feedback when they fix a
  // field flagged by validate().
  const handleInstructionsChange = useCallback(
    (val) => {
      setInstructions(val);
      if (errors.instructions)
        setErrors((prev) => ({ ...prev, instructions: undefined }));
    },
    [errors.instructions],
  );

  const handlePassThresholdChange = useCallback(
    (val) => {
      setPassThreshold(val);
      if (errors.passThreshold)
        setErrors((prev) => ({ ...prev, passThreshold: undefined }));
    },
    [errors.passThreshold],
  );

  const handleChoiceScoresChange = useCallback(
    (val) => {
      setChoiceScores(val);
      if (errors.choiceScores)
        setErrors((prev) => ({ ...prev, choiceScores: undefined }));
    },
    [errors.choiceScores],
  );

  const handleOutputTypeChange = useCallback(
    (val) => {
      setOutputType(val);
      if (errors.choiceScores)
        setErrors((prev) => ({ ...prev, choiceScores: undefined }));
    },
    [errors.choiceScores],
  );

  // Save & Add
  const handleSaveAndAdd = useCallback(async () => {
    if (decision.blockedReason) {
      enqueueSnackbar(decision.blockedReason, { variant: "error" });
      return;
    }
    if (agentEvalLocked && evalType === "agent") {
      // Code is named only where code evaluations run.
      enqueueSnackbar(
        codeEvalsOff
          ? "Agent evaluations aren't enabled for this workspace. Use LLM-as-a-Judge instead."
          : "Agent evaluations aren't enabled for this workspace. Use LLM-as-a-Judge or Code evaluations instead.",
        { variant: "error" },
      );
      return;
    }
    if (fagiLocked && FAGI_MODEL_VALUES.has(model)) {
      enqueueSnackbar(
        "Turing models aren't enabled for this workspace. Please select your own model.",
        { variant: "error" },
      );
      openModelMenu();
      return;
    }
    if (fagiLocked && evalType !== "code" && !model) {
      enqueueSnackbar("Please select a model.", { variant: "error" });
      openModelMenu();
      return;
    }
    if (!validate()) return;
    if (requireInputs && Object.keys(sourceMapping || {}).length === 0) {
      // Defensive: the mapping step normally guarantees at least one mapped
      // input, but an eval stored with an empty mapping reads back as a
      // result column and is never graded, so never save one here.
      enqueueSnackbar(
        "This evaluation has no inputs to map, so it can't run in an environment.",
        { variant: "error" },
      );
      return;
    }
    if (!draftId) {
      enqueueSnackbar("Draft not ready, please wait a moment", {
        variant: "warning",
      });
      return;
    }
    setIsSaving(true);
    try {
      await publishDraft.mutateAsync({
        name: name.trim(),
        ...buildPayload(),
        description: description || null,
        tags,
        publish: true,
      });
      if (source === "task" && onFiltersChange) {
        onFiltersChange(localFilterForm.getValues("filters") || []);
      }
      // Now add to the current context. data_injection (seeded from
      // sourceRowType) is forwarded so the consumer's serializeEvalConfig
      // captures it inside config.run_config — same shape an existing
      // eval would emit through EvalPickerConfigFull.
      onSave({
        templateId: draftId,
        evalTemplateId: draftId,
        // The template keeps the typed name; the experiment's eval is named
        // as the wizard names one added from that template.
        name:
          source === "experiment"
            ? defaultExperimentEvalName(name, [
                ...takenEvalNames,
                ...existingEvals.map((e) => e?.name),
              ])
            : name.trim(),
        model,
        mapping: sentMapping,
        ...(evalType === "code" && Object.keys(sendableCodeParams).length > 0
          ? { params: sendableCodeParams }
          : {}),
        evalType,
        outputType,
        instructions,
        ...(allowNaApplies({ evalType })
          ? { config: { allow_na: allowNa } }
          : {}),
        ...(decision.active
          ? {
              ...decision.payload,
              config: { model, ...decision.payload },
              agent_mode: "quick",
            }
          : {}),
        data_injection:
          evalType === "agent"
            ? dataInjectionFromContextOptions(sentContextOptions)
            : undefined,
      });
    } catch (error) {
      // L7c g7 (evalcreate:name): a name the workspace already uses (or
      // one the rules refuse) is said at the field, not only in a toast.
      const msg = createNameErrorOf(error);
      if (msg) setErrors((prev) => ({ ...prev, name: msg }));
      enqueueSnackbar(
        msg ?? getSafeActionErrorMessage(error, "Failed to save"),
        {
          variant: "error",
        },
      );
    } finally {
      setIsSaving(false);
    }
  }, [
    validate,
    requireInputs,
    draftId,
    name,
    description,
    tags,
    buildPayload,
    publishDraft,
    onSave,
    model,
    sourceMapping,
    sentMapping,
    sendableCodeParams,
    evalType,
    outputType,
    instructions,
    allowNa,
    sentContextOptions,
    enqueueSnackbar,
    agentEvalLocked,
    codeEvalsOff,
    fagiLocked,
    source,
    existingEvals,
    takenEvalNames,
    onFiltersChange,
    localFilterForm,
    decision.active,
    decision.payload,
    decision.blockedReason,
    openModelMenu,
  ]);

  // Save & Add — composite branch. Composite templates are created via
  // `POST eval_templates/composite`, then we hand off to the existing
  // EvalPickerConfigFull screen so the user can map the composite's
  // child variables to dataset columns. Without this hand-off the eval
  // would be added with an empty mapping and silently fail at run time.
  const handleSaveAndAddComposite = useCallback(async () => {
    if (!name.trim()) {
      enqueueSnackbar("Enter an eval name", { variant: "warning" });
      return;
    }
    if (selectedChildren.length === 0) {
      enqueueSnackbar("Pick at least one child evaluation", {
        variant: "warning",
      });
      return;
    }
    setIsSaving(true);
    try {
      const childIds = selectedChildren.map((c) => c.child_id || c.id);
      const weights = childIds.reduce((acc, id) => {
        if (childWeights[id] != null) acc[id] = childWeights[id];
        return acc;
      }, {});
      const result = await createComposite.mutateAsync({
        name: name.trim(),
        description: description || null,
        child_template_ids: childIds,
        child_configs: buildCompositeChildConfigs(selectedChildren),
        aggregation_enabled: aggregationEnabled,
        aggregation_function: aggregationFunction,
        composite_child_axis: compositeChildAxis,
        child_weights: Object.keys(weights).length > 0 ? weights : null,
      });
      // Route into the config step so the user maps the union of child
      // required_keys to dataset columns. EvalPickerConfigFull handles
      // composite templates natively (loads composite detail, shows
      // weights, etc.) and on its own Save button forwards through to
      // the parent's onSave (→ /addEval).
      setSelectedEval({
        id: result?.id,
        name: name.trim(),
        templateType: "composite",
        evalType: result?.eval_type || "llm",
        outputType:
          compositeChildAxis === "percentage" ? "percentage" : "pass_fail",
        // EvalPickerConfigFull seeds its mapping panel from this.
        mapping: sourceMapping,
      });
      setStep("config");
    } catch (error) {
      enqueueSnackbar(
        getSafeActionErrorMessage(
          error,
          "Failed to create composite evaluation",
        ),
        { variant: "error" },
      );
    } finally {
      setIsSaving(false);
    }
  }, [
    name,
    description,
    selectedChildren,
    childWeights,
    aggregationEnabled,
    aggregationFunction,
    compositeChildAxis,
    createComposite,
    setSelectedEval,
    setStep,
    enqueueSnackbar,
    sourceMapping,
  ]);

  const isComposite = mode === "composite";
  // `source === "composite"` means this drawer was opened from a composite's
  // child picker with no dataset bound — there's no variable mapping to
  // complete here, so don't gate saving on `sourceReady`.
  const hasTemplateVariable =
    templateFormat === "jinja"
      ? extractJinjaVariables(instructions).length > 0
      : /\{\{\s*[^{}]+?\s*\}\}/.test(instructions);

  const needsTemplateVariable =
    evalType !== "code" && !hasDataInjection && !hasTemplateVariable;

  const canSave = isComposite
    ? !!name.trim() && selectedChildren.length > 0
    : !!draftId &&
      !decision.blockedReason &&
      !choiceError &&
      name.trim() &&
      (evalType === "code"
        ? code.trim()
        : instructions.trim() && !needsTemplateVariable) &&
      (source === "composite" || sourceReady || hasDataInjection);

  const getDisabledReason = () => {
    if (!isComposite && !draftId)
      return "Draft not ready yet, please try again";
    if (!isComposite && decision.blockedReason) return decision.blockedReason;
    if (!isComposite && choiceError) return choiceError;
    if (!name.trim()) return "Name is required";
    if (isComposite) {
      if (selectedChildren.length === 0) {
        return "Select at least one child evaluation";
      }
      return null;
    }
    if (evalType === "code") {
      if (!code.trim()) return "Code is required";
      return null;
    }
    if (!instructions.trim()) return "Instructions are required";
    if (needsTemplateVariable) {
      const dialect = templateFormat === "jinja" ? "Jinja" : "Mustache";
      return `Instructions must contain at least one ${dialect} variable (e.g. {{input}})`;
    }
    return null;
  };
  const disabledReason = getDisabledReason();

  // Variables from instructions
  const variables = useMemo(() => {
    if (evalType === "code") {
      // Live-parse the user's `def evaluate(...)` signature: standard row vars
      // surface in Variable Mapping while configurable params surface in
      // Parameters, unless the person maps them too.
      const mappingVars = liveCodeSplit?.mappingVars || [];
      const configParams = liveCodeSplit?.configParams || [];
      if (mappingVars.length > 0 || configParams.length > 0) {
        return [...new Set([...mappingVars, ...mappedParams])];
      }
      return ["input", "output", "expected"];
    }
    if (!instructions) return [];
    let vars;
    if (templateFormat === "jinja") {
      vars = extractJinjaVariables(instructions || "");
    } else {
      const matches =
        (instructions || "").match(/\{\{\s*([^{}]+?)\s*\}\}/g) || [];
      vars = matches.map((m) => m.replace(/\{\{|\}\}/g, "").trim());
    }
    return [...new Set(vars)];
  }, [instructions, evalType, templateFormat, liveCodeSplit, mappedParams]);

  if (capabilitiesLoading) {
    return null;
  }

  // Phone-only class names for the action bar's wrapping layout.
  const statusClass = isPhone ? "eval-create-status" : undefined;
  const actionClass = isPhone ? "eval-create-action" : undefined;

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        overflow: "hidden",
      }}
    >
      {/* Header */}
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          pb: 1.5,
          flexShrink: 0,
        }}
      >
        <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
          <IconButton
            size="small"
            onClick={onBack}
            sx={{ p: 0.5 }}
            aria-label="Back to evaluations"
          >
            <Iconify icon="solar:arrow-left-linear" width={18} />
          </IconButton>
          <Typography variant="subtitle1" fontWeight={600}>
            Create New Evaluation
          </Typography>
          {draftId && (
            <Typography
              variant="caption"
              sx={{
                fontFamily: "monospace",
                fontSize: "11px",
                color: "text.disabled",
                bgcolor: "action.hover",
                px: 0.75,
                py: 0.25,
                borderRadius: "4px",
              }}
            >
              Draft
            </Typography>
          )}
        </Box>
      </Box>

      <Divider />
      {draftError && !isComposite && (
        <Alert
          severity="error"
          action={
            <Button
              color="inherit"
              size="small"
              disabled={isDraftPending}
              onClick={() => {
                if (!draftCreating.current)
                  setDraftAttempt((value) => value + 1);
              }}
            >
              Retry
            </Button>
          }
        >
          {draftError}
        </Alert>
      )}

      {/* Phone: one full-width button opens the other pane */}
      {isPhone && (
        <Box sx={{ pt: 1.5, flexShrink: 0 }}>
          {phonePane === "details" ? (
            <Button
              fullWidth
              variant="outlined"
              size="small"
              onClick={() => setPhonePane("test")}
              endIcon={<Iconify icon="solar:arrow-right-linear" width={14} />}
            >
              {isComposite ? "Composite test" : "Variable mapping & test"}
            </Button>
          ) : (
            <Button
              fullWidth
              variant="outlined"
              size="small"
              onClick={() => setPhonePane("details")}
              startIcon={<Iconify icon="solar:arrow-left-linear" width={14} />}
            >
              Back to details
            </Button>
          )}
        </Box>
      )}

      {/* Two-panel layout */}
      <Box
        sx={
          isPhone ? phonePanesSx(phonePane) : { flex: 1, minHeight: 0, pt: 1.5 }
        }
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
                pr: isPhone ? 0 : 2,
                height: "100%",
                overflow: "auto",
              }}
            >
              {/* Single / Composite mode toggle — same UX as EvalCreatePage */}
              <Box
                sx={{
                  display: "flex",
                  justifyContent: "space-between",
                  alignItems: "center",
                  ...(isPhone && { flexWrap: "wrap", gap: 1 }),
                }}
              >
                <Typography variant="subtitle1" fontWeight={600}>
                  Eval details
                </Typography>
                {!hideCompositeCreate && (
                  <SegmentedTabs
                    wrap={isPhone}
                    value={mode}
                    onChange={(_, val) => setMode(val)}
                  >
                    {MODE_TABS.map((tab) => (
                      <Tab
                        key={tab.value}
                        value={tab.value}
                        label={tab.label}
                      />
                    ))}
                  </SegmentedTabs>
                )}
              </Box>

              {/* Eval Name — CompositeDetailPanel has its own name field,
                  so we hide this for composite to avoid two inputs writing
                  to the same state. */}
              {!isComposite && (
                <Box>
                  <Typography variant="body2" fontWeight={600} sx={{ mb: 0.5 }}>
                    Eval Name*
                  </Typography>
                  <TextField
                    fullWidth
                    size="small"
                    placeholder="e.g. hallucination_detector"
                    value={name}
                    inputProps={{ maxLength: EVAL_NAME_MAX_LENGTH }}
                    error={!!errors.name}
                    helperText={
                      errors.name ||
                      "Lowercase, numbers, underscores, hyphens only"
                    }
                    onChange={(e) => {
                      setName(
                        e.target.value
                          .toLowerCase()
                          .replace(/\s+/g, "_")
                          .replace(/[^a-z0-9_-]/g, ""),
                      );
                      if (errors.name)
                        setErrors((prev) => ({ ...prev, name: undefined }));
                    }}
                  />
                </Box>
              )}

              {/* Composite branch: full child picker + weights + aggregation */}
              {isComposite && (
                <CompositeDetailPanel
                  editable
                  name={name}
                  description={description}
                  aggregationEnabled={aggregationEnabled}
                  aggregationFunction={aggregationFunction}
                  compositeChildAxis={compositeChildAxis}
                  childWeights={childWeights}
                  children={selectedChildren}
                  // Forward the source context so the inner child
                  // picker shows the variable-mapping screen for each
                  // child against the same source the parent composite
                  // was opened from (task, dataset, tracing, ...).
                  pickerSource={source}
                  pickerSourceId={sourceId}
                  pickerSourceRowType={sourceRowType}
                  pickerSourceColumns={sourceColumns}
                  pickerSourceFilters={localFormFilters}
                  pickerOnFiltersChange={(f) =>
                    localFilterForm.setValue("filters", f || [])
                  }
                  onNameChange={setName}
                  onDescriptionChange={setDescription}
                  onAggregationEnabledChange={setAggregationEnabled}
                  onAggregationFunctionChange={setAggregationFunction}
                  onCompositeChildAxisChange={setCompositeChildAxis}
                  onChildrenChange={setSelectedChildren}
                  onChildWeightsChange={setChildWeights}
                />
              )}

              {/* Single branch: eval-type tabs + the matching editor */}
              {!isComposite && (
                <SegmentedTabs
                  wrap={isPhone}
                  value={evalType}
                  onChange={(_, val) => {
                    if (agentEvalLocked && val === "agent") {
                      enqueueSnackbar(
                        "Agent evaluations aren't enabled for this workspace.",
                        { variant: "info" },
                      );
                      return;
                    }
                    if (codeEvalsOff && val === "code") {
                      enqueueSnackbar(codeEvalsReason, { variant: "info" });
                      return;
                    }
                    setEvalType(val);
                  }}
                  sx={{ width: "fit-content" }}
                >
                  {EVAL_TYPE_TABS.map((tab) => {
                    const locked = agentEvalLocked && tab.value === "agent";
                    const codeOff = codeEvalsOff && tab.value === "code";
                    return (
                      <Tab
                        key={tab.value}
                        value={tab.value}
                        // Turned off but still focusable, so its reason is
                        // read by keyboard and screen reader.
                        {...(codeOff && {
                          "aria-disabled": true,
                          "aria-describedby": codeEvalsReasonId,
                        })}
                        label={
                          codeOff ? (
                            <CustomTooltip
                              show
                              type=""
                              arrow
                              describeChild
                              title={codeEvalsReason}
                            >
                              <Box
                                sx={{
                                  display: "flex",
                                  alignItems: "center",
                                  gap: 0.5,
                                }}
                              >
                                {tab.label}
                                <Iconify icon="solar:lock-linear" width={13} />
                              </Box>
                            </CustomTooltip>
                          ) : locked ? (
                            <CustomTooltip
                              show
                              type=""
                              arrow
                              title="Agent evaluations aren't enabled for this workspace."
                            >
                              <Box
                                sx={{
                                  display: "flex",
                                  alignItems: "center",
                                  gap: 0.5,
                                }}
                              >
                                {tab.label}
                                <Iconify icon="solar:lock-linear" width={13} />
                              </Box>
                            </CustomTooltip>
                          ) : (
                            tab.label
                          )
                        }
                      />
                    );
                  })}
                </SegmentedTabs>
              )}
              {!isComposite && codeEvalsOff && (
                <Box
                  component="span"
                  id={codeEvalsReasonId}
                  sx={visuallyHidden}
                >
                  {codeEvalsReason}
                </Box>
              )}

              {/* Agent type */}
              {!isComposite && evalType === "agent" && (
                <>
                  <InstructionEditor
                    openModelMenuSignal={openModelMenuSignal}
                    outputType={outputType}
                    choiceCount={Object.keys(choiceScores || {}).length}
                    excludeModels={excludeModels}
                    value={instructions}
                    onChange={handleInstructionsChange}
                    model={model}
                    onModelChange={setModel}
                    templateFormat={templateFormat}
                    onTemplateFormatChange={setTemplateFormat}
                    datasetColumns={datasetColumns}
                    datasetJsonSchemas={datasetJsonSchemas}
                    mappedVariables={sourceMapping}
                    mode={agentMode}
                    onModeChange={setAgentMode}
                    activeContextOptions={contextOptions}
                    onActiveContextOptionsChange={setContextOptions}
                  />
                  {errors.instructions && (
                    <Typography variant="caption" color="error.main">
                      {errors.instructions}
                    </Typography>
                  )}
                </>
              )}

              {/* LLM type */}
              {!isComposite && evalType === "llm" && (
                <>
                  <LLMPromptEditor
                    model={model}
                    onModelChange={setModel}
                    openModelMenuSignal={openModelMenuSignal}
                    outputType={outputType}
                    choiceCount={Object.keys(choiceScores || {}).length}
                    excludeModels={excludeModels}
                    messages={messages}
                    onMessagesChange={(msgs) => {
                      setMessages(msgs);
                      const sysMsg = msgs.find((m) => m.role === "system");
                      if (sysMsg) setInstructions(sysMsg.content);
                    }}
                    templateFormat={templateFormat}
                    onTemplateFormatChange={setTemplateFormat}
                    datasetColumns={datasetColumns}
                    datasetJsonSchemas={datasetJsonSchemas}
                  />
                  <FewShotExamples
                    isJevModel={decision.active}
                    modelLabel={decision.label}
                    selectedDatasets={fewShotExamples}
                    onChange={setFewShotExamples}
                  />
                  {errors.instructions && (
                    <Typography variant="caption" color="error.main">
                      {errors.instructions}
                    </Typography>
                  )}
                </>
              )}

              {/* Code type */}
              {!isComposite && evalType === "code" && (
                <>
                  <CodeEvalEditor
                    code={code}
                    setCode={setCode}
                    codeLanguage={codeLanguage}
                    setCodeLanguage={setCodeLanguage}
                    datasetColumns={datasetColumns}
                  />
                  {errors.instructions && (
                    <Typography variant="caption" color="error.main">
                      {errors.instructions}
                    </Typography>
                  )}
                </>
              )}

              {/* Output Type — not shown for composite (CompositeDetailPanel
                  carries its own aggregation + child-axis controls) */}
              {!isComposite &&
                (evalType === "code" ? (
                  <Box>
                    <Typography
                      variant="body2"
                      fontWeight={600}
                      sx={{ mb: 0.5 }}
                    >
                      Pass Threshold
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
                        onChange={(_, val) =>
                          handlePassThresholdChange(val / 100)
                        }
                        min={0}
                        max={100}
                        size="small"
                        valueLabelDisplay="auto"
                        valueLabelFormat={(v) => `${Math.round(v)}%`}
                      />
                      <Typography variant="caption">100%</Typography>
                    </Box>
                    {errors.passThreshold && (
                      <Typography variant="caption" color="error.main">
                        {errors.passThreshold}
                      </Typography>
                    )}
                  </Box>
                ) : (
                  <>
                    <OutputTypeConfig
                      isJevModel={decision.active}
                      modelLabel={decision.label}
                      outputType={outputType}
                      onOutputTypeChange={handleOutputTypeChange}
                      choiceScores={choiceScores}
                      onChoiceScoresChange={handleChoiceScoresChange}
                      onChoiceErrorChange={setChoiceError}
                      passThreshold={passThreshold}
                      onPassThresholdChange={handlePassThresholdChange}
                    />
                    {allowNaApplies({ evalType }) && (
                      <AllowNaSwitch checked={allowNa} onChange={setAllowNa} />
                    )}
                    {errors.choiceScores && (
                      <Typography variant="caption" color="error.main">
                        {errors.choiceScores}
                      </Typography>
                    )}
                    {errors.passThreshold && (
                      <Typography variant="caption" color="error.main">
                        {errors.passThreshold}
                      </Typography>
                    )}
                  </>
                ))}

              {decision.active && (
                <>
                  <JevOutputConfig
                    outputType={outputType}
                    choiceScores={choiceScores}
                    mapping={decisionMapping}
                    onChange={setDecisionMapping}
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
                      onClick={() => setContextOptions(["variables_only"])}
                    >
                      Use only mapped variables
                    </Button>
                  )}
                </>
              )}

              {/* Description — CompositeDetailPanel already has its own */}
              {!isComposite && (
                <Box>
                  <Typography variant="body2" fontWeight={600} sx={{ mb: 0.5 }}>
                    Description
                  </Typography>
                  <TextField
                    fullWidth
                    size="small"
                    multiline
                    minRows={2}
                    placeholder="What does this eval check?"
                    value={description}
                    onChange={(e) => setDescription(e.target.value)}
                  />
                </Box>
              )}
            </Box>
          }
          rightPanel={
            <Box
              sx={{
                pl: isPhone ? 0 : 2,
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
                  {[
                    SOURCE_LABELS[source],
                    isComposite ? "Composite Test" : "Variable mapping",
                  ]
                    .filter(Boolean)
                    .join(" — ")}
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
              <Box sx={{ flex: 1, minHeight: 0, overflow: "auto" }}>
                {(source === "dataset" ||
                  source === "workbench" ||
                  source === "custom" ||
                  source === "experiment" ||
                  source === "run-optimization") && (
                  <DatasetTestMode
                    ref={sourceRef}
                    templateId={draftId}
                    evalType={evalType}
                    variables={isComposite ? compositeUnionKeys : variables}
                    model={evalType === "code" ? "" : model}
                    codeParams={sendableCodeParams}
                    onTestResult={handleTestResult}
                    onColumnsLoaded={handleColumnsLoaded}
                    initialDatasetId={sourceId}
                    onReadyChange={handleSourceReadyChange}
                    isComposite={isComposite}
                    compositeAdhocConfig={compositeAdhocConfig}
                    useWorkingCopy={!isComposite}
                    sourceColumns={
                      source === "workbench" ? sourceColumns : null
                    }
                  />
                )}
                {source === "task" && (
                  <TracingTestMode
                    ref={sourceRef}
                    templateId={draftId}
                    model={evalType === "code" ? "" : model}
                    variables={isComposite ? compositeUnionKeys : variables}
                    codeParams={sendableCodeParams}
                    onTestResult={handleTestResult}
                    onColumnsLoaded={handleColumnsLoaded}
                    onReadyChange={handleSourceReadyChange}
                    hasDataInjection={hasDataInjection}
                    initialProjectId={sourceId}
                    initialRowType={sourceRowType}
                    isComposite={isComposite}
                    compositeAdhocConfig={compositeAdhocConfig}
                    useWorkingCopy={!isComposite}
                    localFilters={localApiFilters}
                    allowCustomFieldPath
                    evalType={evalType}
                  />
                )}
                {source === "tracing" && (
                  <TracingTestMode
                    ref={sourceRef}
                    templateId={draftId}
                    model={evalType === "code" ? "" : model}
                    variables={isComposite ? compositeUnionKeys : variables}
                    codeParams={sendableCodeParams}
                    onTestResult={handleTestResult}
                    onColumnsLoaded={handleColumnsLoaded}
                    onReadyChange={handleSourceReadyChange}
                    hasDataInjection={hasDataInjection}
                    onRowTypeChange={handleSourceRowTypeChange}
                    isComposite={isComposite}
                    compositeAdhocConfig={compositeAdhocConfig}
                    useWorkingCopy={!isComposite}
                    evalType={evalType}
                  />
                )}
                {(source === "simulation" ||
                  source === "test" ||
                  source === "create-simulate") && (
                  <SimulationTestMode
                    ref={sourceRef}
                    templateId={draftId}
                    model={evalType === "code" ? "" : model}
                    variables={isComposite ? compositeUnionKeys : variables}
                    codeParams={sendableCodeParams}
                    onTestResult={handleTestResult}
                    onColumnsLoaded={handleColumnsLoaded}
                    onReadyChange={handleSourceReadyChange}
                    isComposite={isComposite}
                    initialRunTestId={sourceId || testId}
                    initialExecutionId={executionId}
                    sourceColumns={sourceColumns}
                    compositeAdhocConfig={compositeAdhocConfig}
                    useWorkingCopy={!isComposite}
                  />
                )}
                {evalType === "code" &&
                  !isComposite &&
                  codeParamEntries.length > 0 && (
                    <CodeParamList
                      entries={codeParamEntries}
                      values={codeParams}
                      onChange={handleCodeParamChange}
                      mappableParams={liveCodeSplit.configParams}
                      mappedParams={mappedParams}
                      onMappedChange={setParamMapped}
                    />
                  )}
                {/* Fallback: no source context (standalone composite create page) */}
                {isComposite &&
                  !source &&
                  ![
                    "dataset",
                    "workbench",
                    "task",
                    "custom",
                    "run-experiment",
                    "run-optimization",
                    "tracing",
                    "simulation",
                    "test",
                    "create-simulate",
                  ].includes(source) && (
                    <TestPlayground
                      ref={sourceRef}
                      templateId={draftId}
                      evalName={name || ""}
                      instructions=""
                      evalType="llm"
                      requiredKeys={compositeUnionKeys}
                      isComposite
                      compositeAdhocConfig={compositeAdhocConfig}
                    useWorkingCopy={!isComposite}
                      showVersions={false}
                      onTestResult={handleTestResult}
                      onColumnsLoaded={handleColumnsLoaded}
                    />
                  )}
              </Box>
            </Box>
          }
        />
      </Box>

      {/* Bottom action bar. On a phone a status line takes its own row and
          the two buttons share the row below it. */}
      <Box
        sx={{
          display: "flex",
          justifyContent: "flex-end",
          alignItems: "center",
          gap: 1,
          pt: 1.5,
          borderTop: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
          pb: 0.5,
          ...(isPhone && {
            flexWrap: "wrap",
            "& > .eval-create-status": { flexBasis: "100%", maxWidth: "none" },
            "& > .eval-create-action": { flex: "1 1 0", minWidth: 0 },
          }),
        }}
      >
        {testError && (
          <Typography
            className={statusClass}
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
            className={statusClass}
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
        {!sourceReady && !hasDataInjection && !testError && !testPassed && (
          <Typography
            className={statusClass}
            variant="caption"
            color="text.secondary"
            sx={{ mr: "auto", fontSize: "11px" }}
          >
            Map all variables to enable{" "}
            {source === "workbench" ? "saving" : "testing & saving"}
          </Typography>
        )}

        <ShowComponent condition={!hasDataInjection}>
          <CustomTooltip
            show={!!disabledReason}
            title={disabledReason || ""}
            arrow
            size="small"
            type="black"
            placement="top"
          >
            <span className={actionClass}>
              <Button
                fullWidth={isPhone}
                variant="outlined"
                size="small"
                onClick={handleTestEvaluation}
                disabled={
                  isTesting ||
                  !!disabledReason ||
                  !sourceReady ||
                  (!draftId && !isComposite) ||
                  (isComposite && !selectedChildren.length) ||
                  source === "workbench"
                }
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

        <CustomTooltip
          show={!!disabledReason}
          title={disabledReason || ""}
          arrow
          size="small"
          type="black"
          placement="top"
        >
          <span className={actionClass}>
            <LoadingButton
              fullWidth={isPhone}
              variant="contained"
              size="small"
              loading={isSaving}
              disabled={!canSave}
              onClick={
                isComposite ? handleSaveAndAddComposite : handleSaveAndAdd
              }
            >
              {isComposite ? "Create & Configure" : "Save & Add Evaluation"}
            </LoadingButton>
          </span>
        </CustomTooltip>
      </Box>
    </Box>
  );
};

EvalPickerCreateNew.propTypes = {
  onBack: PropTypes.func.isRequired,
  onSave: PropTypes.func.isRequired,
};

export default EvalPickerCreateNew;
