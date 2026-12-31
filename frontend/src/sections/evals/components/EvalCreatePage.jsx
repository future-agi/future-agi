import {
  Box,
  Breadcrumbs,
  Button,
  Checkbox,
  Chip,
  CircularProgress,
  FormControlLabel,
  Link,
  Slider,
  Tab,
  TextField,
  Typography,
} from "@mui/material";
import { SegmentedTabs } from "src/components/tabs/tabs";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Iconify from "src/components/iconify";
import EmptyState from "src/components/empty-state";
import axios, { endpoints } from "src/utils/axios";
import { useQueryClient } from "@tanstack/react-query";
import { useNavigate, useParams } from "react-router";
import {
  useEvalDrawerDirty,
  useEvalRequestClose,
} from "src/pages/dashboard/evals/evalDrawerContext";
import { useSnackbar } from "notistack";
import {
  useFeatureLocked,
  CAPABILITY,
  useFeatureDenied,
} from "src/hooks/useCapabilities";
import { useErrorLocalizationAvailable } from "src/hooks/useErrorLocalization";
import { FAGI_MODEL_VALUES } from "./ModelSelector";
import useDecisionModels from "src/api/evaluations/decision-models";
import {
  findDecisionGroup,
  isDecisionModel,
  isJevDecisionModel,
  isNativeJevModel,
} from "../utils/decisionModels";
import JevOutputConfig from "./JevOutputConfig";
import {
  buildJevMapping,
  getJevValidationErrors,
  hasExtraJevMessages,
  orderChoiceScores,
} from "../utils/jevMapping";

import { useCreateEval } from "../hooks/useCreateEval";
import { usePublishEvalById, useUpdateEval } from "../hooks/useEvalDetail";
import { useCreateCompositeEval } from "../hooks/useCompositeEval";
import FewShotExamples from "./FewShotExamples";
import { isLiteralFewShotExample } from "./FewShotExamplesEditor";
import InstructionEditor from "./InstructionEditor";
import LLMPromptEditor from "./LLMPromptEditor";
import { choiceError as choicesErrorOf } from "../utils/choiceLabels";
import { deriveLlmInstructions } from "../utils/llmMessageInstructions";
import OutputTypeConfig from "./OutputTypeConfig";
import ResizablePanels from "src/components/resizablePanels/ResizablePanels";
import TestPlayground from "./TestPlayground";
import { buildCompositeChildConfigs } from "../Helpers/compositeRuntimeConfig";
import { useCompositeChildrenUnionKeys } from "../hooks/useCompositeChildrenKeys";
import CodeEvalEditor, { PYTHON_CODE_TEMPLATE } from "./CodeEvalEditor";
import CompositeDetailPanel from "./CompositeDetailPanel";
import { publishNameError, publishNameErrorOf } from "./createNameError";
import CustomTagInput from "./CustomTagInput";
import { getEvalTags } from "./evalTags";
import { withPendingTag } from "./tagUtils";
import UnsavedChangesDialog from "src/sections/projects/MonitorsView/UnsavedChangesDialog";
import { useBeforeUnload } from "src/hooks/useBeforeUnload";
import {
  extractVariables,
  extractVariablesFromMessages,
} from "src/utils/utils";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { buildDataInjection } from "src/sections/common/EvalPicker/evalPickerConfigUtils";
import {
  TYPED_EVAL_TYPES,
  isTypedEvalType,
} from "src/sections/common/EvalTypes/typedEvalTypes";
import TypedEvalEditor from "../types/TypedEvalEditor";
import { typedTabsOf } from "../types/typedViews";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";

const ERROR_LOCALIZER_LOCKED_TOOLTIP =
  "Error Localization isn't enabled for this workspace.";

const EVAL_TYPE_TABS = [
  { value: "agent", label: "Agents" },
  { value: "llm", label: "LLM-As-A-Judge" },
  { value: "code", label: "Code" },
];

const EVAL_TAGS = [
  {
    value: "red_teaming",
    label: "Red Teaming",
    icon: "solar:shield-warning-linear",
  },
  {
    value: "retrieval_systems",
    label: "Retrieval Systems",
    icon: "solar:database-linear",
  },
  {
    value: "harmful_objects",
    label: "Harmful Objects",
    icon: "solar:danger-circle-linear",
  },
  {
    value: "chatbot_behaviors",
    label: "Chatbot behaviors",
    icon: "solar:bot-linear",
  },
  {
    value: "output_format",
    label: "Output Format",
    icon: "solar:list-linear",
  },
  { value: "nlp_metrics", label: "NLP Metrics", icon: "solar:chart-2-linear" },
  {
    value: "data_leakage",
    label: "Data Leakage",
    icon: "solar:waterdrop-linear",
  },
  {
    value: "output_validation",
    label: "Output Validation",
    icon: "solar:check-circle-linear",
  },
  { value: "image", label: "Image", icon: "solar:gallery-linear" },
  { value: "audio", label: "Audio", icon: "solar:volume-loud-linear" },
  { value: "medical", label: "Medical", icon: "solar:medical-kit-linear" },
  {
    value: "finance",
    label: "Finance",
    icon: "solar:dollar-minimalistic-linear",
  },
  { value: "agents", label: "Agents", icon: "solar:bot-linear" },
  { value: "compliance", label: "Compliance", icon: "solar:scale-linear" },
  { value: "insurance", label: "Insurance", icon: "solar:shield-linear" },
  { value: "sales", label: "Sales", icon: "solar:hand-shake-linear" },
  {
    value: "tools",
    label: "Tools",
    icon: "solar:settings-minimalistic-linear",
  },
];

const extractSelectedTools = (tools) => {
  if (Array.isArray(tools)) return tools;
  if (tools && typeof tools === "object") {
    return Object.entries(tools)
      .filter(([, enabled]) => !!enabled)
      .map(([name]) => name);
  }
  return [];
};

const buildToolsPayload = (selectedTools) =>
  (selectedTools || []).reduce((acc, toolName) => {
    if (toolName) acc[toolName] = true;
    return acc;
  }, {});

const resolveSummaryType = (summary) => {
  if (summary && typeof summary === "object" && summary.type) {
    return summary.type;
  }
  if (typeof summary === "string" && summary.trim()) return summary;
  return "concise";
};

const resolveContextOptions = (dataInjection) => {
  if (!dataInjection || typeof dataInjection !== "object") {
    return ["variables_only"];
  }
  const opts = [];
  if (dataInjection.full_row || dataInjection.fullRow) opts.push("dataset_row");
  if (dataInjection.span_context || dataInjection.spanContext)
    opts.push("span_context");
  if (dataInjection.trace_context || dataInjection.traceContext)
    opts.push("trace_context");
  if (dataInjection.session_context || dataInjection.sessionContext)
    opts.push("session_context");
  if (dataInjection.call_context || dataInjection.callContext)
    opts.push("call_context");
  if (opts.length > 0) return opts;
  if (
    dataInjection.variables_only === false ||
    dataInjection.variablesOnly === false
  ) {
    return ["full_row"];
  }
  return ["variables_only"];
};

// What Jev's server check reads. While the setup can't run, autosave holds
// these back, so the server keeps the last runnable setup, and saves the rest
// (the prompt, threshold, template format).
const JEV_CHECKED_FIELDS = [
  "eval_type",
  "model",
  "output_type",
  "choice_scores",
  "multi_choice",
  "check_internet",
  "mode",
  "tools",
  "knowledge_bases",
  "data_injection",
  "few_shot_examples",
  "jev_mapping",
];

// What the server refuses while a Choices output has fewer than two choices
// (switching to Choices starts with one).
const CHOICE_FIELDS = ["output_type", "choice_scores", "multi_choice"];

const withoutChoiceFields = (payload) =>
  Object.fromEntries(
    Object.entries(payload).filter(([key]) => !CHOICE_FIELDS.includes(key)),
  );

const withoutJevFields = (payload) => {
  // Messages beyond the system prompt need the confirmation that sits in the
  // held mapping; a system prompt alone saves.
  const held = hasExtraJevMessages(payload.messages)
    ? [...JEV_CHECKED_FIELDS, "messages"]
    : JEV_CHECKED_FIELDS;
  return Object.fromEntries(
    Object.entries(payload).filter(([key]) => !held.includes(key)),
  );
};

// Unentitled workspaces clear model to "" so the pill prompts for a provider
// key; draft/update serializers reject blank model strings, so omit it until picked.
const omitBlankModel = (payload) => {
  if (payload.model) return payload;
  const { model: _unused, ...rest } = payload;
  return rest;
};
const omitBlankNonCodeModel = (payload) =>
  payload.eval_type === "code" ? payload : omitBlankModel(payload);

const serializeDirtySnapshot = ({
  mode,
  name,
  description,
  instructions,
  code,
  tags,
  messages,
  compositeName,
  compositeDescription,
  selectedChildren,
  aggregationEnabled,
  aggregationFunction,
  childWeights,
  compositeChildAxis,
}) =>
  JSON.stringify({
    mode,
    name: (name || "").trim(),
    description: (description || "").trim(),
    instructions: (instructions || "").trim(),
    code: code ?? "",
    tags: Array.isArray(tags) ? tags : [],
    messages: Array.isArray(messages) ? messages : [],
    compositeName: (compositeName || "").trim(),
    compositeDescription: (compositeDescription || "").trim(),
    selectedChildren: Array.isArray(selectedChildren)
      ? selectedChildren.map((c) => c?.id ?? c)
      : [],
    aggregationEnabled: Boolean(aggregationEnabled),
    aggregationFunction: aggregationFunction || "weighted_avg",
    childWeights: childWeights || {},
    compositeChildAxis: compositeChildAxis || "pass_fail",
  });

const INITIAL_EVAL_MESSAGES = [{ role: "system", content: "" }];

const INITIAL_DIRTY_SNAPSHOT = serializeDirtySnapshot({
  mode: "single",
  name: "",
  description: "",
  instructions: "",
  code: PYTHON_CODE_TEMPLATE,
  tags: [],
  messages: INITIAL_EVAL_MESSAGES,
  compositeName: "",
  compositeDescription: "",
  selectedChildren: [],
  aggregationEnabled: true,
  aggregationFunction: "weighted_avg",
  childWeights: {},
  compositeChildAxis: "pass_fail",
});

// The form creates and autosaves a draft as soon as it mounts, so a role that
// can't edit evals never reaches it.
const EvalCreatePage = () => {
  const { role, loading } = useAuthContext();
  const navigate = useNavigate();
  if (loading) return null;
  const canEditEvals =
    RolePermission.EVALS[PERMISSIONS.EDIT_CREATE_DELETE_EVALS][role];
  if (canEditEvals !== true) {
    return (
      <EmptyState
        icon="solar:lock-keyhole-linear"
        title="You can't create evaluations"
        description="You don't have permission to create or edit evaluations."
        action={
          <Button
            size="small"
            variant="outlined"
            onClick={() => navigate("/dashboard/evaluations")}
          >
            Back to evaluations
          </Button>
        }
      />
    );
  }
  return <EvalCreateForm />;
};

function EvalCreateForm() {
  const { draftId: urlDraftId } = useParams();
  const navigate = useNavigate();
  const { enqueueSnackbar } = useSnackbar();
  // Fail closed while capabilities load (both flags true) so we never flash
  // Turing models or agent evals as available before the fetch resolves.
  const { locked: fagiLocked } = useFeatureLocked(CAPABILITY.TURING_MODELS);
  // Only a confirmed denial locks Jev: not while capabilities load, and not
  // when their fetch fails (self-hosted always allows Jev; the server checks).
  const jevLocked = useFeatureDenied(CAPABILITY.JEV_MODELS);
  const { locked: agentEvalLocked, isLoading: capabilitiesLoading } =
    useFeatureLocked(CAPABILITY.AGENTIC_EVAL);
  const errorLocalizerAvailable = useErrorLocalizationAvailable();
  // Confirmed denial (loaded AND not allowed). Seed defaults raw and only
  // strip them on confirmed denial — seeding off `locked` (which is true
  // while loading) would blank the default model / flip the eval type for
  // entitled cloud/EE users too, and never restore it.
  const fagiModelsDenied = fagiLocked && !capabilitiesLoading;
  const createEval = useCreateEval();
  const createComposite = useCreateCompositeEval();
  const testPlaygroundRef = useRef(null);

  // Mode: single or composite
  const [mode, setMode] = useState("single");
  const isComposite = mode === "composite";

  // --- Single eval state ---
  const [name, setName] = useState("");
  const nameInputRef = useRef(null);
  const [nameTouched, setNameTouched] = useState(false);
  const [rejectedName, setRejectedName] = useState(null);
  const nameError =
    rejectedName?.value === name
      ? rejectedName.message
      : nameTouched && publishNameError(name);
  useEffect(() => {
    // Save can be far from the field. Ignore a refusal for a previous edit.
    if (rejectedName?.value === name) nameInputRef.current?.focus();
  }, [name, rejectedName]);
  const [evalType, setEvalType] = useState("agent");
  // A typed eval (Decision tree) has its own editor, test and save route, and
  // no draft: the draft routes only know the agent, LLM and code types.
  const typed = isTypedEvalType(evalType);
  const showTyped = typed && !isComposite;
  // Kept here so the definition survives a look at another tab.
  const [typedDraft, setTypedDraft] = useState(null);
  const [typedSaving, setTypedSaving] = useState(false);
  const queryClient = useQueryClient();
  const [instructions, setInstructions] = useState("");
  const [code, setCode] = useState(PYTHON_CODE_TEMPLATE);
  const [codeLanguage, setCodeLanguage] = useState("python");
  const [model, setModel] = useState("turing_large");
  const [openModelMenuSignal, setOpenModelMenuSignal] = useState(0);
  const [outputType, setOutputType] = useState("pass_fail");
  // Jev question details (criteria, choice descriptions, score levels). The
  // output category locks after save, so they must be editable here.
  const [jevMapping, setJevMapping] = useState({});
  const [passThreshold, setPassThreshold] = useState(0.5);
  const [choiceScores, setChoiceScores] = useState({});
  // Why the choices on screen cannot be saved (OutputTypeConfig).
  const [choiceError, setChoiceError] = useState("");
  const [multiChoice, setMultiChoice] = useState(false);
  const [description, setDescription] = useState("");
  const [checkInternet, setCheckInternet] = useState(false);
  const [agentMode, setAgentMode] = useState("agent");
  // The Agents editor unmounts on tab changes; keep its non-Jev mode here.
  const previousAgentModeRef = useRef(null);
  const [summaryType, setSummaryType] = useState("concise");
  const [customSummary, setCustomSummary] = useState("");
  const [connectorIds, setConnectorIds] = useState([]);
  const [knowledgeBaseIds, setKnowledgeBaseIds] = useState([]);
  const [contextOptions, setContextOptions] = useState(["variables_only"]);
  const [errorLocalizerEnabled, setErrorLocalizerEnabled] = useState(false);
  const errorLocalizerActive =
    errorLocalizerEnabled && !agentEvalLocked && errorLocalizerAvailable;
  const [tags, setTags] = useState([]);
  const [customTagInput, setCustomTagInput] = useState("");
  const [fewShotExamples, setFewShotExamples] = useState([]);
  const [messages, setMessages] = useState(INITIAL_EVAL_MESSAGES);
  const [templateFormat, setTemplateFormat] = useState("mustache");
  const [datasetColumns, setDatasetColumns] = useState([]);
  const [datasetJsonSchemas, setDatasetJsonSchemas] = useState({});

  // Callback from DatasetTestMode → TestPlayground → here
  const handleColumnsLoaded = useCallback((cols, jsonSchemas) => {
    setDatasetColumns(cols || []);
    setDatasetJsonSchemas(jsonSchemas || {});
  }, []);

  // Active test-tab variable→column mapping. Threaded into the
  // InstructionEditor so mapped variables render green; otherwise the
  // {{var}} tokens stay red even after the user binds them in the test
  // panel.
  const [playgroundMapping, setPlaygroundMapping] = useState({});
  const [playgroundReady, setPlaygroundReady] = useState(true);
  const handlePlaygroundReadyChange = useCallback((ready, mapping) => {
    setPlaygroundReady(ready !== false);
    if (mapping && typeof mapping === "object") {
      setPlaygroundMapping(mapping);
    }
  }, []);

  // --- Composite eval state ---
  const [compositeName, setCompositeName] = useState("");
  const [compositeDescription, setCompositeDescription] = useState("");
  // Track full child objects (not just IDs) so we can show names/types
  // in the panel without relying on a separate eval-list lookup.
  const [selectedChildren, setSelectedChildren] = useState([]);
  // Union of every child template's `required_keys`. Drives the
  // TestPlayground in composite mode so the user sees one input per
  // variable across all children.
  const compositeUnionKeys = useCompositeChildrenUnionKeys(selectedChildren);
  const [aggregationEnabled, setAggregationEnabled] = useState(true);
  const [aggregationFunction, setAggregationFunction] =
    useState("weighted_avg");
  const [childWeights, setChildWeights] = useState({}); // { childId: weight }
  const [compositeChildAxis, setCompositeChildAxis] = useState("pass_fail");
  const [dirtyBaseline, setDirtyBaseline] = useState(INITIAL_DIRTY_SNAPSHOT);

  const currentDirtySnapshot = useMemo(
    () =>
      serializeDirtySnapshot({
        mode,
        name,
        description,
        instructions,
        code,
        tags,
        messages,
        compositeName,
        compositeDescription,
        selectedChildren,
        aggregationEnabled,
        aggregationFunction,
        childWeights,
        compositeChildAxis,
      }),
    [
      mode,
      name,
      description,
      instructions,
      code,
      tags,
      messages,
      compositeName,
      compositeDescription,
      selectedChildren,
      aggregationEnabled,
      aggregationFunction,
      childWeights,
      compositeChildAxis,
    ],
  );
  useEvalDrawerDirty(
    currentDirtySnapshot !== dirtyBaseline || typedDraft !== null,
  );
  const requestClose = useEvalRequestClose();

  const [testPassed, setTestPassed] = useState(false);
  const [testError, setTestError] = useState(null);
  const [draftId, setDraftId] = useState(urlDraftId || null);
  const [isTesting, setIsTesting] = useState(false);
  const draftCreating = useRef(false);

  // Warn before switching modes if there's in-flight work we'd lose.
  const [pendingMode, setPendingMode] = useState(null);

  // Test run epoch: increments whenever a test starts OR is invalidated by a
  // mode switch. `activeTestEpochRef` is the epoch of the currently-armed test.
  // If they differ when a result arrives, the result is stale and ignored —
  // prevents a late response from the old mode surfacing in the new mode.
  const testEpochRef = useRef(0);
  const activeTestEpochRef = useRef(0);

  // Hooks for updating vs publishing the draft template
  const updateDraft = useUpdateEval(draftId, { isDraft: true });
  const publishDraft = useUpdateEval(draftId, { isDraft: false });
  const publishNewDraft = usePublishEvalById();

  const handleTestResult = useCallback((success, result) => {
    // Stale result from a test that was invalidated by a mode switch — drop it.
    if (activeTestEpochRef.current !== testEpochRef.current) return;
    setTestPassed(Boolean(success));
    setTestError(
      success
        ? null
        : typeof result === "string"
          ? result
          : JSON.stringify(result),
    );
    setIsTesting(false);
  }, []);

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

  // Load existing draft from URL, or create a new one
  const draftLoaded = useRef(false);
  useEffect(() => {
    if (capabilitiesLoading) return;
    if (draftCreating.current) return;

    // If URL has a draft ID, load its config
    if (urlDraftId && !draftLoaded.current) {
      draftLoaded.current = true;
      (async () => {
        try {
          const { data } = await axios.get(
            endpoints.develop.eval.getEvalDetail(urlDraftId),
          );
          const d = data?.result;
          if (d) {
            const config = d.config || {};
            const hydratedInstructions = d.instructions || "";
            const hydratedCode = config.code || d.code || PYTHON_CODE_TEMPLATE;
            const hydratedDescription = d.description || "";
            const hydratedTags = getEvalTags(d);
            const hydratedMessages = config.messages || INITIAL_EVAL_MESSAGES;

            setEvalType(d.eval_type || "agent");
            setInstructions(hydratedInstructions);
            setCode(hydratedCode);
            setCodeLanguage(config.language || "python");
            setModel(config.model || d.model || "turing_large");
            setOutputType(d.output_type_normalized || "pass_fail");
            setPassThreshold(d.pass_threshold ?? 0.5);
            // jsonb returns choice_scores keys shortest first; autosave them
            // in the order the author saved.
            setChoiceScores(
              orderChoiceScores(
                d.choice_scores || {},
                config.jev_mapping?.choice?.labels || d.choices,
              ),
            );
            setMultiChoice(d.multi_choice ?? config.multi_choice ?? false);
            setDescription(hydratedDescription);
            setCheckInternet(config.check_internet ?? false);
            setAgentMode(config.agent_mode || "agent");
            setSummaryType(resolveSummaryType(config.summary));
            setCustomSummary(config.summary?.custom || "");
            setConnectorIds(extractSelectedTools(config.tools));
            setKnowledgeBaseIds(
              Array.isArray(config.knowledge_bases)
                ? config.knowledge_bases
                : [],
            );
            setContextOptions(resolveContextOptions(config.data_injection));
            setErrorLocalizerEnabled(
              d.error_localizer_enabled ||
                config.error_localizer_enabled ||
                false,
            );
            setTags(hydratedTags);
            setTemplateFormat(
              d.template_format || config.template_format || "mustache",
            );
            if (config.messages) setMessages(hydratedMessages);
            setJevMapping(config.jev_mapping || {});
            if (config.few_shot_examples) {
              setFewShotExamples(config.few_shot_examples || []);
            }
            setDirtyBaseline(
              serializeDirtySnapshot({
                mode: "single",
                name: "",
                description: hydratedDescription,
                instructions: hydratedInstructions,
                code: hydratedCode,
                tags: hydratedTags,
                messages: hydratedMessages,
                compositeName: "",
                compositeDescription: "",
                selectedChildren: [],
                aggregationEnabled: true,
                aggregationFunction: "weighted_avg",
                childWeights: {},
                compositeChildAxis: "pass_fail",
              }),
            );
          }
        } catch {
          // Draft not found — create a new one
          setDraftId(null);
        }
      })();
      return;
    }

    // Do not eagerly POST an empty draft on mount; create one
    // lazily via ensureDraft() once the user actually edits, tests, or saves.
  }, [capabilitiesLoading]); // eslint-disable-line react-hooks/exhaustive-deps

  // Auto-save config to draft (debounced, skip initial load)
  const autoSaveTimer = useRef(null);
  const autoSaveErrorRef = useRef(null);
  const autoSaveSkipFirst = useRef(!!urlDraftId); // skip first trigger when loading existing draft
  // The existing mapping/editor props retain their legacy names on the wire.
  const isJevModel = isDecisionModel(model);
  const decisionCatalog = useDecisionModels(isJevModel);
  const decisionGroup = findDecisionGroup(decisionCatalog.data || [], model);
  const decisionLabel = isNativeJevModel(model)
    ? "Jev"
    : decisionGroup?.label || "This decision model";
  const decisionLocked = isJevDecisionModel(model) && jevLocked;
  const jevErrors = isJevModel
    ? getJevValidationErrors({
        modelLabel: decisionLabel,
        modelGroup: decisionGroup,
        mapping: buildJevMapping(outputType, choiceScores, jevMapping),
        config: {
          check_internet: checkInternet,
          few_shot_examples: fewShotExamples,
          ...(evalType === "agent"
            ? {
                agent_mode: agentMode,
                tools: buildToolsPayload(connectorIds),
                knowledge_bases: knowledgeBaseIds,
                data_injection: buildDataInjection(contextOptions),
              }
            : {}),
        },
        multiChoice,
        choiceScores,
        messages: evalType === "llm" ? messages : [],
      })
    : [];
  // The server refuses a Jev setup these rules reject (a Score with no levels
  // yet, say). Until it is runnable, autosave holds back the fields Jev's
  // check reads and saves the rest; the header says what is not saved yet.
  const jevUnrunnable =
    isJevModel && evalType !== "code" && !typed && jevErrors.length > 0;
  const jevNotSavedReason = jevUnrunnable ? jevErrors[0] : null;
  useBeforeUnload(Boolean(jevNotSavedReason) || typedDraft !== null);
  const [confirmLeave, setConfirmLeave] = useState(false);

  // Until the choices can be saved, autosave holds the output type back too
  // and saves the rest.
  const choicesIncomplete = Boolean(choicesErrorOf(outputType, choiceScores));
  const savablePart = useCallback(
    (payload) => {
      const part = jevUnrunnable ? withoutJevFields(payload) : payload;
      return choicesIncomplete ? withoutChoiceFields(part) : part;
    },
    [jevUnrunnable, choicesIncomplete],
  );

  const buildUpdatePayload = useCallback(() => {
    const dataInjection = buildDataInjection(contextOptions);

    const summary =
      summaryType === "custom"
        ? { type: "custom", custom: customSummary }
        : { type: summaryType };

    const tools = buildToolsPayload(connectorIds);

    return {
      eval_type: evalType,
      instructions:
        evalType === "code"
          ? undefined
          : evalType === "llm"
            ? deriveLlmInstructions(messages) || instructions || undefined
            : instructions || undefined,
      code: evalType === "code" ? code : undefined,
      code_language: evalType === "code" ? codeLanguage : undefined,
      model,
      output_type: outputType,
      pass_threshold: passThreshold,
      choice_scores:
        Object.keys(choiceScores || {}).length > 0 ? choiceScores : null,
      multi_choice: multiChoice,
      check_internet: checkInternet,
      mode: evalType === "agent" ? agentMode : undefined,
      tools: evalType === "agent" ? tools : undefined,
      knowledge_bases: evalType === "agent" ? knowledgeBaseIds : undefined,
      data_injection: evalType === "agent" ? dataInjection : undefined,
      summary: evalType === "agent" ? summary : undefined,
      error_localizer_enabled: errorLocalizerActive,
      messages: evalType === "llm" ? messages : undefined,
      // Send [] for Agent and LLM evals so the BE can persist a user-cleared list.
      few_shot_examples:
        evalType === "agent" || evalType === "llm"
          ? fewShotExamples.map((example) =>
              // A resumed draft may hold examples with their own text.
              isLiteralFewShotExample(example)
                ? example
                : { id: example.id, name: example.name },
            )
          : undefined,
      template_format: templateFormat,
      // Without it the server would keep the draft's earlier mapping, which
      // no longer matches the output type once the user changes it.
      // A code eval runs no model: no Jev mapping for it.
      ...(isJevModel && evalType !== "code"
        ? { jev_mapping: buildJevMapping(outputType, choiceScores, jevMapping) }
        : {}),
    };
  }, [
    evalType,
    instructions,
    code,
    codeLanguage,
    model,
    outputType,
    passThreshold,
    choiceScores,
    multiChoice,
    checkInternet,
    agentMode,
    summaryType,
    customSummary,
    connectorIds,
    knowledgeBaseIds,
    contextOptions,
    errorLocalizerActive,
    messages,
    fewShotExamples,
    templateFormat,
    jevMapping,
    isJevModel,
  ]);

  const draftIdRef = useRef(draftId);
  useEffect(() => {
    draftIdRef.current = draftId;
  }, [draftId]);
  const draftPromiseRef = useRef(null);
  const initialSnapshotRef = useRef(null);

  const ensureDraft = useCallback(async () => {
    if (draftIdRef.current) return draftIdRef.current;
    if (draftPromiseRef.current) return draftPromiseRef.current;
    draftCreating.current = true;
    const payload = buildUpdatePayload();
    const pending = (async () => {
      try {
        const draftPayload = omitBlankModel(savablePart(payload));
        const { data } = await axios.post(
          endpoints.develop.eval.createEvalTemplateV2,
          {
            is_draft: true,
            ...draftPayload,
          },
        );
        const id = data?.result?.id || null;
        if (id) {
          draftIdRef.current = id;
          setDraftId(id);
          navigate(`/dashboard/evaluations/create/${id}`, { replace: true });
        }
        return id;
      } catch {
        return null;
      } finally {
        draftCreating.current = false;
        draftPromiseRef.current = null;
      }
    })();
    draftPromiseRef.current = pending;
    return pending;
  }, [buildUpdatePayload, savablePart, navigate]);

  // Capture the clean form baseline only AFTER capabilities finish loading AND
  // capability-driven defaults (evalType fallback for locked agentic evals and
  // clearing Turing model when TURING_MODELS is denied) have settled.
  const capabilityDefaultsSettled =
    !capabilitiesLoading &&
    evalTypeDefaulted.current &&
    !(agentEvalLocked && evalType === "agent") &&
    !(fagiModelsDenied && FAGI_MODEL_VALUES.has(model));

  useEffect(() => {
    if (urlDraftId || draftId || typed) return;
    if (!capabilityDefaultsSettled) return;
    const currentSnapshot = JSON.stringify({
      name: name.trim(),
      description,
      tags,
      ...buildUpdatePayload(),
    });
    if (initialSnapshotRef.current === null) {
      initialSnapshotRef.current = currentSnapshot;
      return;
    }
    if (currentSnapshot === initialSnapshotRef.current) return;
    if (autoSaveTimer.current) clearTimeout(autoSaveTimer.current);
    autoSaveTimer.current = setTimeout(() => {
      ensureDraft();
    }, 800);
    return () => {
      if (autoSaveTimer.current) clearTimeout(autoSaveTimer.current);
    };
  }, [
    urlDraftId,
    draftId,
    typed,
    capabilityDefaultsSettled,
    name,
    description,
    tags,
    buildUpdatePayload,
    ensureDraft,
  ]);

  useEffect(() => {
    if (!draftId || typed) return;
    if (autoSaveSkipFirst.current) {
      autoSaveSkipFirst.current = false;
      return;
    }
    if (autoSaveTimer.current) clearTimeout(autoSaveTimer.current);
    autoSaveTimer.current = setTimeout(() => {
      const payload = omitBlankNonCodeModel(buildUpdatePayload());
      updateDraft.mutate(savablePart(payload), {
        // A refused autosave used to leave later edits silently unsaved.
        // Say why, once per reason.
        onError: (error) => {
          const message = getSafeActionErrorMessage(
            error,
            "Your latest changes couldn't be saved.",
          );
          if (autoSaveErrorRef.current === message) return;
          autoSaveErrorRef.current = message;
          enqueueSnackbar(message, { variant: "error" });
        },
        onSuccess: () => {
          autoSaveErrorRef.current = null;
        },
      });
    }, 800);
    return () => {
      if (autoSaveTimer.current) clearTimeout(autoSaveTimer.current);
    };
  }, [draftId, typed, buildUpdatePayload, savablePart]); // eslint-disable-line react-hooks/exhaustive-deps

  // Draft cleanup: drafts with visible_ui=False are hidden from the list.
  // No auto-delete — stale drafts can be cleaned up by a backend cron.
  const publishedRef = useRef(false);

  // --- Save handlers ---
  const handleSaveSingle = useCallback(async () => {
    if (agentEvalLocked && evalType === "agent") {
      enqueueSnackbar(
        "Agent evaluations aren't enabled for this workspace. Use LLM-as-a-Judge or Code evaluations instead.",
        { variant: "error" },
      );
      return;
    }
    if (fagiLocked && evalType !== "code" && FAGI_MODEL_VALUES.has(model)) {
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
      const tagsToSave = withPendingTag(tags, customTagInput);
      const publishPayload = {
        name: name.trim(),
        ...omitBlankNonCodeModel(buildUpdatePayload()),
        description: description || null,
        tags: tagsToSave,
        publish: true,
      };
      let targetId = draftId;
      if (!targetId) {
        targetId = await ensureDraft();
        if (!targetId) {
          enqueueSnackbar("Draft not ready yet, please try again", {
            variant: "warning",
          });
          return;
        }
        await publishNewDraft.mutateAsync({
          templateId: targetId,
          payload: publishPayload,
        });
      } else {
        // Publish the draft: set name, mark visible
        await publishDraft.mutateAsync(publishPayload);
      }
      setTags(tagsToSave);
      setCustomTagInput("");
      publishedRef.current = true;
      enqueueSnackbar("Evaluation saved successfully", { variant: "success" });
      navigate(`/dashboard/evaluations/${targetId}`);
    } catch (error) {
      const message = publishNameErrorOf(error);
      if (message) {
        setRejectedName({ value: name, message });
        return;
      }
      enqueueSnackbar(
        getSafeActionErrorMessage(error, "Failed to save evaluation"),
        { variant: "error" },
      );
    }
  }, [
    draftId,
    name,
    description,
    tags,
    customTagInput,
    buildUpdatePayload,
    ensureDraft,
    publishDraft,
    publishNewDraft,
    enqueueSnackbar,
    navigate,
    agentEvalLocked,
    fagiLocked,
    evalType,
    model,
  ]);

  // A typed eval's editor names its create route and body, and shows a refusal.
  const handleSaveTyped = useCallback(
    async (route, body) => {
      const about = description.trim();
      setTypedSaving(true);
      try {
        const { data } = await axios.post(route, {
          ...body,
          name: name.trim(),
          ...(about ? { description: about } : {}),
        });
        queryClient.invalidateQueries({ queryKey: ["evals", "list"] });
        enqueueSnackbar("Evaluation saved successfully", {
          variant: "success",
        });
        navigate(`/dashboard/evaluations/${data.result.id}`);
        return data.result;
      } finally {
        setTypedSaving(false);
      }
    },
    [name, description, queryClient, enqueueSnackbar, navigate],
  );

  const handleSaveComposite = useCallback(async () => {
    try {
      // Build child_weights only for selected children; backend defaults to 1.0 if missing.
      const childIds = selectedChildren.map((c) => c.child_id);
      const weights = childIds.reduce((acc, id) => {
        if (childWeights[id] != null) {
          acc[id] = childWeights[id];
        }
        return acc;
      }, {});
      const pinnedVersions = selectedChildren.reduce((acc, child) => {
        if (child.pinned_version_id) {
          acc[child.child_id] = child.pinned_version_id;
        }
        return acc;
      }, {});
      const payload = {
        name: compositeName.trim(),
        description: compositeDescription || null,
        child_template_ids: childIds,
        child_configs: buildCompositeChildConfigs(selectedChildren),
        aggregation_enabled: aggregationEnabled,
        aggregation_function: aggregationFunction,
        composite_child_axis: compositeChildAxis,
        child_weights: Object.keys(weights).length > 0 ? weights : null,
        child_pinned_versions:
          Object.keys(pinnedVersions).length > 0 ? pinnedVersions : null,
      };
      const result = await createComposite.mutateAsync(payload);
      enqueueSnackbar("Composite evaluation created successfully", {
        variant: "success",
      });
      navigate(`/dashboard/evaluations/${result.id}`);
    } catch (error) {
      enqueueSnackbar(
        getSafeActionErrorMessage(
          error,
          "Failed to create composite evaluation",
        ),
        { variant: "error" },
      );
    }
  }, [
    compositeName,
    compositeDescription,
    selectedChildren,
    aggregationEnabled,
    aggregationFunction,
    compositeChildAxis,
    childWeights,
    createComposite,
    enqueueSnackbar,
    navigate,
  ]);

  // Test Evaluation: draft is always auto-saved, just run it
  const handleTestEvaluation = useCallback(async () => {
    // Composite tests run via the adhoc endpoint — no draft persistence
    // needed since the composite hasn't been (and won't be) saved as a
    // single-eval draft. Single evals still need their draft up to date
    // so the playground sees the latest instructions/code/config.
    if (!playgroundReady) {
      enqueueSnackbar("Fix invalid test input before running a test.", {
        variant: "error",
      });
      return;
    }
    if (fagiLocked && evalType !== "code" && !model && !isComposite) {
      enqueueSnackbar("Please select a model.", { variant: "error" });
      setOpenModelMenuSignal((n) => n + 1);
      return;
    }
    // Arm a fresh epoch for this test. If an older test is still in flight,
    // its late result will compare against this new epoch and be ignored.
    testEpochRef.current += 1;
    activeTestEpochRef.current = testEpochRef.current;
    setIsTesting(true);
    setTestError(null);
    setTestPassed(false);

    try {
      if (mode === "single") {
        let activeId = draftId;
        if (!activeId) {
          activeId = await ensureDraft();
          if (!activeId) {
            setIsTesting(false);
            enqueueSnackbar("Draft not ready yet, please wait", {
              variant: "warning",
            });
            return;
          }
        } else {
          await updateDraft.mutateAsync(omitBlankNonCodeModel(buildUpdatePayload()));
        }
        testPlaygroundRef.current?.runTest?.(activeId);
      } else {
        testPlaygroundRef.current?.runTest?.();
      }
      setTimeout(() => setIsTesting((v) => (v ? false : v)), 60000);
    } catch (error) {
      handleTestResult(
        false,
        getSafeActionErrorMessage(error, "Failed to run test"),
      );
      setIsTesting(false);
    }
  }, [
    mode,
    isComposite,
    draftId,
    playgroundReady,
    fagiLocked,
    evalType,
    model,
    buildUpdatePayload,
    ensureDraft,
    updateDraft,
    handleTestResult,
    enqueueSnackbar,
  ]);

  const isLoading =
    createEval.isLoading ||
    createComposite.isLoading ||
    updateDraft.isLoading ||
    publishDraft.isLoading ||
    publishNewDraft.isLoading;

  // Block mode switch when a test has run or is running. Save-in-flight is
  // excluded: the save button is already disabled while `isLoading`, so the
  // user can't double-fire, and including it here would open a dialog about
  // "clearing test results" when there are none to clear.
  const hasProgressToDiscard = testPassed || testError !== null || isTesting;

  const handleModeChange = useCallback(
    (_, val) => {
      if (val === mode) return;
      if (hasProgressToDiscard) {
        setPendingMode(val);
        return;
      }
      setMode(val);
    },
    [mode, hasProgressToDiscard],
  );

  const handleConfirmModeSwitch = useCallback(() => {
    // Invalidate any in-flight test so its late result won't land in the new
    // mode. activeTestEpochRef is intentionally not touched — the mismatch
    // between it and testEpochRef is what makes handleTestResult bail.
    testEpochRef.current += 1;
    if (pendingMode) setMode(pendingMode);
    setPendingMode(null);
    setTestPassed(false);
    setTestError(null);
    setIsTesting(false);
    // TestPlayground is remounted via `key={mode}`, so its internal state
    // (isRunning / result / error) is discarded automatically — no reset() needed.
  }, [pendingMode]);

  const handleCancelModeSwitch = useCallback(() => {
    setPendingMode(null);
  }, []);
  // Mirrors the Test button's content rules: prompt-based single evals must
  // have a template that actually references inputs, otherwise the saved
  // eval can't be run against real data. For LLM evals the variable can
  // live in any turn (System / User / Assistant), so scan the whole
  // messages array in addition to instructions.
  const singleHasInstructionVariables =
    evalType === "llm"
      ? extractVariablesFromMessages(instructions, messages, templateFormat)
          .length > 0
      : !!instructions.trim() &&
        extractVariables(instructions, templateFormat).length > 0;
  // What the detail page blocks on: a Jev setup Jev can't run, or Jev
  // locked on the plan. Test and Save stay off until it is fixed.
  const jevBlockedReason =
    isJevModel && evalType !== "code"
      ? jevErrors[0] ||
        (decisionLocked ? "Jev models aren't included in your plan." : "")
      : "";
  const canSaveSingle =
    !!name.trim() &&
    !nameError &&
    !jevBlockedReason &&
    !choiceError &&
    (evalType === "code" ? !!code.trim() : singleHasInstructionVariables);
  const canSaveComposite = compositeName.trim() && selectedChildren.length > 0;
  // Single evals require a successful test run before save. Composites
  // don't have a test flow in the create page — their children already exist
  // and can be tested individually.
  const canSave = mode === "single" ? canSaveSingle : canSaveComposite;

  if (capabilitiesLoading) {
    return null;
  }

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        minHeight: 0,
      }}
    >
      {/* Header — breadcrumb only */}
      <Box
        sx={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          mb: 2,
          flexShrink: 0,
        }}
      >
        <Box sx={{ display: "flex", alignItems: "center", gap: 1.5 }}>
          <Breadcrumbs>
            <Link
              underline="hover"
              color="text.secondary"
              sx={{ cursor: "pointer" }}
              onClick={() => {
                if (jevNotSavedReason) setConfirmLeave(true);
                else if (requestClose) requestClose();
                else navigate("/dashboard/evaluations");
              }}
            >
              Evals List
            </Link>
            <Typography color="text.primary" fontWeight={600}>
              Create evaluation
            </Typography>
          </Breadcrumbs>
          {draftId && !showTyped && (
            <Typography
              variant="caption"
              sx={{
                fontFamily: "monospace",
                fontSize: "11px",
                color: "text.disabled",
                backgroundColor: "action.hover",
                px: 0.75,
                py: 0.25,
                borderRadius: "4px",
              }}
            >
              Draft
            </Typography>
          )}
          {jevNotSavedReason && (
            <Typography
              variant="caption"
              color="text.secondary"
              noWrap
              title={jevNotSavedReason}
              sx={{ maxWidth: 520 }}
            >
              Not saved yet: {jevNotSavedReason}
            </Typography>
          )}
        </Box>
      </Box>

      {/* Two-panel layout — resizable, fills remaining height */}
      <Box sx={{ flex: 1, minHeight: 0 }}>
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
                px: 0.5,
                pr: 2,
                py: 0.5,
                height: "100%",
              }}
            >
              {/* Single / Composite toggle */}
              <Box
                sx={{
                  display: "flex",
                  justifyContent: "space-between",
                  alignItems: "center",
                }}
              >
                <Typography variant="subtitle1" fontWeight={600}>
                  Eval details
                </Typography>
                <SegmentedTabs value={mode} onChange={handleModeChange}>
                  <Tab value="single" label="Single" />
                  <Tab value="composite" label="Composite" />
                </SegmentedTabs>
              </Box>

              {mode === "single" ? (
                /* =================== SINGLE EVAL FORM =================== */
                <>
                  {/* Eval Name */}
                  <Box>
                    <Typography
                      component="label"
                      htmlFor="eval-create-name"
                      variant="body2"
                      fontWeight={600}
                      sx={{ display: "block", mb: 0.5 }}
                    >
                      Eval Name
                      <Box
                        component="span"
                        sx={{ color: "status.danger.fg", ml: 0.25 }}
                      >
                        *
                      </Box>
                    </Typography>
                    <TextField
                      fullWidth
                      size="small"
                      placeholder="Eg: Hallucination detector"
                      id="eval-create-name"
                      inputRef={nameInputRef}
                      required
                      value={name}
                      onBlur={() => setNameTouched(true)}
                      onChange={(e) => {
                        setNameTouched(true);
                        setRejectedName(null);
                        setName(
                          e.target.value
                            .toLowerCase()
                            .replace(/[^a-z0-9_-]/g, ""),
                        );
                      }}
                      error={!!nameError}
                      helperText={nameError || "Enter unique evaluation name"}
                      FormHelperTextProps={{ "aria-live": "polite" }}
                    />
                  </Box>

                  {/* Eval Type Toggle — pill tabs (same as EvalAccordion Text/Image/Audio) */}
                  <SegmentedTabs
                    value={evalType}
                    onChange={(_, val) => {
                      if (agentEvalLocked && val === "agent") {
                        enqueueSnackbar(
                          "Agent evaluations aren't enabled for this workspace.",
                          { variant: "info" },
                        );
                        return;
                      }
                      setEvalType(val);
                      if (val === "code") setModel("");
                    }}
                    sx={{ width: "fit-content" }}
                  >
                    {[
                      ...EVAL_TYPE_TABS,
                      ...typedTabsOf(TYPED_EVAL_TYPES),
                    ].map((tab) => {
                      const locked = agentEvalLocked && tab.value === "agent";
                      return (
                        <Tab
                          key={tab.value}
                          value={tab.value}
                          label={
                            locked ? (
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
                                  <Iconify
                                    icon="solar:lock-linear"
                                    width={13}
                                  />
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

                  {/* ═══ Tab-specific content ═══ */}

                  {/* Agents tab — instruction editor with model bar inside */}
                  {evalType === "agent" && (
                    <InstructionEditor
                      value={instructions}
                      onChange={setInstructions}
                      model={model}
                      onModelChange={setModel}
                      openModelMenuSignal={openModelMenuSignal}
                      outputType={outputType}
                      choiceCount={Object.keys(choiceScores || {}).length}
                      placeholder="You are a helpful assistant"
                      templateFormat={templateFormat}
                      onTemplateFormatChange={setTemplateFormat}
                      datasetColumns={datasetColumns}
                      datasetJsonSchemas={datasetJsonSchemas}
                      mappedVariables={playgroundMapping}
                      modelSelectorDisabled={false}
                      mode={agentMode}
                      onModeChange={setAgentMode}
                      previousModeRef={previousAgentModeRef}
                      useInternet={checkInternet}
                      onUseInternetChange={setCheckInternet}
                      activeSummary={summaryType}
                      onActiveSummaryChange={setSummaryType}
                      activeConnectorIds={connectorIds}
                      onActiveConnectorIdsChange={setConnectorIds}
                      selectedKBs={knowledgeBaseIds}
                      onSelectedKBsChange={setKnowledgeBaseIds}
                      activeContextOptions={contextOptions}
                      onActiveContextOptionsChange={setContextOptions}
                    />
                  )}

                  {/* LLM-As-A-Judge tab — message editor (with model +
                      template format in its top bar) and few-shot. */}
                  {evalType === "llm" && (
                    <>
                      {/* Message editor with Falcon AI. Model + template
                          format render inline in LLMPromptEditor's top
                          bar, matching the agent InstructionEditor. */}
                      <LLMPromptEditor
                        openModelMenuSignal={openModelMenuSignal}
                        outputType={outputType}
                        choiceCount={Object.keys(choiceScores || {}).length}
                        messages={messages}
                        onMessagesChange={(msgs) => {
                          setMessages(msgs);
                          setInstructions(deriveLlmInstructions(msgs));
                        }}
                        templateFormat={templateFormat}
                        onTemplateFormatChange={setTemplateFormat}
                        model={model}
                        onModelChange={setModel}
                        datasetColumns={datasetColumns}
                        datasetJsonSchemas={datasetJsonSchemas}
                      />

                    </>
                  )}

                  {/* Few-shot examples — shared dataset selector across Agents and LLM-As-A-Judge */}
                  {(evalType === "agent" || evalType === "llm") && (
                    <FewShotExamples
                      isJevModel={isJevModel}
                      modelLabel={decisionLabel}
                      selectedDatasets={fewShotExamples}
                      onChange={setFewShotExamples}
                    />
                  )}

                  {/* Code tab — Monaco editor with Falcon AI */}
                  {evalType === "code" && (
                    <CodeEvalEditor
                      code={code}
                      setCode={setCode}
                      codeLanguage={codeLanguage}
                      setCodeLanguage={setCodeLanguage}
                      datasetColumns={datasetColumns}
                    />
                  )}

                  {/* Output Type — Code evals only have scoring (0-1) with pass threshold */}
                  {evalType === "code" ? (
                    <Box>
                      <Typography
                        variant="body2"
                        fontWeight={600}
                        sx={{ mb: 0.5 }}
                      >
                        Scoring
                      </Typography>
                      <Typography
                        variant="caption"
                        color="text.secondary"
                        sx={{ mb: 1.5, display: "block" }}
                      >
                        Code evaluator returns a score between 0 and 1. Set a
                        pass threshold below.
                      </Typography>
                      <Typography
                        variant="body2"
                        fontWeight={600}
                        sx={{ mb: 0.5 }}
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
                          onChange={(_, val) => setPassThreshold(val / 100)}
                          min={0}
                          max={100}
                          size="small"
                          valueLabelDisplay="auto"
                          valueLabelFormat={(v) => `${Math.round(v)}%`}
                        />
                        <Typography variant="caption">100%</Typography>
                      </Box>
                    </Box>
                  ) : typed ? null : (
                    <OutputTypeConfig
                      outputType={outputType}
                      onOutputTypeChange={setOutputType}
                      choiceScores={choiceScores}
                      onChoiceScoresChange={setChoiceScores}
                      onChoiceErrorChange={setChoiceError}
                      passThreshold={passThreshold}
                      onPassThresholdChange={setPassThreshold}
                      multiChoice={multiChoice}
                      onMultiChoiceChange={setMultiChoice}
                      isJevModel={isJevModel}
                      modelLabel={decisionLabel}
                    />
                  )}

                  {isJevModel && evalType !== "code" && !typed && (
                    <JevOutputConfig
                      outputType={outputType}
                      choiceScores={choiceScores}
                      mapping={jevMapping}
                      onChange={setJevMapping}
                      errors={jevErrors}
                      hasExtraMessages={hasExtraJevMessages(messages)}
                      locked={decisionLocked}
                      modelLabel={decisionLabel}
                    />
                  )}

                  {/* LLM/Agent only — code evals don't produce model traces for
                      the localizer to introspect. */}
                  {errorLocalizerAvailable && evalType !== "code" && !typed && (
                    <Box>
                      <CustomTooltip
                        show={agentEvalLocked}
                        type=""
                        arrow
                        title={ERROR_LOCALIZER_LOCKED_TOOLTIP}
                      >
                        <Box sx={{ display: "inline-flex" }}>
                          <FormControlLabel
                            control={
                              <Checkbox
                                checked={errorLocalizerActive}
                                disabled={agentEvalLocked}
                                onChange={(e) =>
                                  setErrorLocalizerEnabled(e.target.checked)
                                }
                                size="small"
                              />
                            }
                            label={
                              <Typography variant="body2" fontWeight={500}>
                                Error Localization
                              </Typography>
                            }
                            sx={{ ml: 0 }}
                          />
                        </Box>
                      </CustomTooltip>
                      <Typography
                        variant="caption"
                        color="text.secondary"
                        sx={{ display: "block", ml: 3.5, mt: -0.5 }}
                      >
                        Pinpoints which parts of the input caused evaluation
                        failures
                      </Typography>
                    </Box>
                  )}

                  {/* Description */}
                  <Box>
                    <Typography
                      variant="body2"
                      fontWeight={600}
                      sx={{ mb: 0.5 }}
                    >
                      Description
                    </Typography>
                    <TextField
                      fullWidth
                      size="small"
                      multiline
                      minRows={2}
                      placeholder="What does this evaluation check?"
                      value={description}
                      onChange={(e) => setDescription(e.target.value)}
                    />
                  </Box>

                  {/* Its own test and graph go to the right panel. */}
                  {showTyped && (
                    <TypedEvalEditor
                      evalType={evalType}
                      name={name}
                      onSave={handleSaveTyped}
                      saving={typedSaving}
                      draft={typedDraft}
                      onDraftChange={setTypedDraft}
                    />
                  )}

                  {/* Tags — the typed create routes take none */}
                  <Box sx={{ display: typed ? "none" : "block" }}>
                    <Typography
                      variant="body2"
                      fontWeight={600}
                      sx={{ mb: 0.5 }}
                    >
                      Tags
                    </Typography>
                    <Box
                      sx={{
                        display: "flex",
                        flexWrap: "wrap",
                        gap: 0.75,
                      }}
                    >
                      {EVAL_TAGS.map((tag) => {
                        const selected = tags.includes(tag.value);
                        return (
                          <Chip
                            key={tag.value}
                            icon={<Iconify icon={tag.icon} width={13} />}
                            label={tag.label}
                            size="small"
                            variant={selected ? "filled" : "outlined"}
                            color={selected ? "primary" : "default"}
                            onClick={() =>
                              setTags((prev) =>
                                selected
                                  ? prev.filter((t) => t !== tag.value)
                                  : [...prev, tag.value],
                              )
                            }
                            sx={{ cursor: "pointer" }}
                          />
                        );
                      })}
                      {tags
                        .filter(
                          (tag) =>
                            !EVAL_TAGS.some(
                              (predefinedTag) => predefinedTag.value === tag,
                            ),
                        )
                        .map((tag) => (
                          <Chip
                            key={tag}
                            icon={
                              <Iconify icon="solar:tag-linear" width={13} />
                            }
                            label={tag}
                            size="small"
                            color="primary"
                            onDelete={() =>
                              setTags((prev) =>
                                prev.filter((item) => item !== tag),
                              )
                            }
                          />
                        ))}
                    </Box>
                    <CustomTagInput
                      value={customTagInput}
                      onChange={setCustomTagInput}
                      onAdd={(newTag) =>
                        setTags((prev) =>
                          prev.includes(newTag) ? prev : [...prev, newTag],
                        )
                      }
                    />
                  </Box>
                </>
              ) : (
                /* =================== COMPOSITE EVAL FORM =================== */
                <CompositeDetailPanel
                  editable
                  name={compositeName}
                  description={compositeDescription}
                  aggregationEnabled={aggregationEnabled}
                  aggregationFunction={aggregationFunction}
                  compositeChildAxis={compositeChildAxis}
                  childWeights={childWeights}
                  children={selectedChildren}
                  onNameChange={setCompositeName}
                  onDescriptionChange={setCompositeDescription}
                  onAggregationEnabledChange={setAggregationEnabled}
                  onAggregationFunctionChange={setAggregationFunction}
                  onCompositeChildAxisChange={setCompositeChildAxis}
                  onChildrenChange={setSelectedChildren}
                  onChildWeightsChange={setChildWeights}
                />
              )}
            </Box>
          }
          rightPanel={
            <Box
              sx={{
                pl: 2,
                height: "100%",
                display: "flex",
                flexDirection: "column",
              }}
            >
              {/* Composite mode reuses the same TestPlayground as single
                  evals — the playground's own tabs let users test against
                  a dataset / tracing / simulation source. The required
                  keys are the deduplicated union of all child variables,
                  which is what the composite itself will need mapped at
                  bind time. A typed eval tests itself in the aside; the
                  playground stays mounted so its picks are kept. */}
              {showTyped && (
                <Box
                  id="typed-eval-aside"
                  sx={{ flex: 1, overflow: "auto", minHeight: 0 }}
                />
              )}
              <Box
                sx={{
                  display: showTyped ? "none" : "block",
                  flex: 1,
                  overflow: "auto",
                  minHeight: 0,
                }}
              >
                <TestPlayground
                  key={mode}
                  ref={testPlaygroundRef}
                  templateId={draftId}
                  model={evalType === "code" ? "" : model}
                  evalName={name || ""}
                  instructions={
                    mode === "composite" || evalType === "code"
                      ? ""
                      : evalType === "llm"
                        ? messages.map((m) => m.content || "").join("\n")
                        : instructions
                  }
                  evalType={mode === "composite" ? "llm" : evalType}
                  code={code}
                  codeLanguage={codeLanguage}
                  requiredKeys={
                    mode === "composite" ? compositeUnionKeys : undefined
                  }
                  isComposite={mode === "composite"}
                  compositeAdhocConfig={
                    mode === "composite"
                      ? {
                          child_template_ids: selectedChildren.map(
                            (c) => c.child_id,
                          ),
                          child_configs:
                            buildCompositeChildConfigs(selectedChildren),
                          aggregation_enabled: aggregationEnabled,
                          aggregation_function: aggregationFunction,
                          composite_child_axis: compositeChildAxis || "",
                          child_weights:
                            Object.keys(childWeights || {}).length > 0
                              ? childWeights
                              : null,
                          pass_threshold: passThreshold ?? 0.5,
                        }
                      : null
                  }
                  showVersions={false}
                  onTestResult={handleTestResult}
                  onColumnsLoaded={handleColumnsLoaded}
                  onReadyChange={handlePlaygroundReadyChange}
                  errorLocalizerEnabled={
                    mode === "composite" ? false : errorLocalizerActive
                  }
                  templateFormat={templateFormat}
                  useWorkingCopy={mode !== "composite"}
                />
              </Box>

              {/* Action buttons — pinned to bottom */}
              <Box
                data-testid="eval-create-footer-actions"
                sx={{
                  display: showTyped ? "none" : "flex",
                  justifyContent: "flex-end",
                  alignItems: "center",
                  gap: 1,
                  pt: 1.5,
                  mt: "auto",
                  borderTop: "1px solid",
                  borderColor: "divider",
                  flexShrink: 0,
                  pb: 0.5,
                  pr: { xs: 0, sm: 9 },
                }}
              >
                {/* Test status indicator */}
                {testError && (
                  <Typography
                    variant="caption"
                    color="status.danger.fg"
                    sx={{ mr: "auto", fontSize: "11px", maxWidth: 300 }}
                    noWrap
                  >
                    {testError}
                  </Typography>
                )}
                {testPassed && !testError && (
                  <Box
                    sx={{
                      display: "flex",
                      alignItems: "center",
                      gap: 0.5,
                      mr: "auto",
                    }}
                  >
                    <Iconify
                      icon="solar:check-circle-bold"
                      width={14}
                      sx={{ color: "status.success.fg" }}
                    />
                    <Typography
                      variant="caption"
                      color="status.success.fg"
                      sx={{ fontSize: "11px" }}
                    >
                      Test completed
                    </Typography>
                  </Box>
                )}

                {(() => {
                  const hasCompositeChildren = selectedChildren.length > 0;
                  const hasCode = !!code.trim();
                  // For LLM evals, prompt content and its variables can live
                  // in any turn (System / User / Assistant), not just the
                  // instructions field (which mirrors the System turn).
                  const hasAnyPromptContent =
                    evalType === "llm"
                      ? !!instructions.trim() ||
                        (Array.isArray(messages) &&
                          messages.some((m) => (m?.content || "").trim()))
                      : !!instructions.trim();
                  const hasInstructions = hasAnyPromptContent;
                  const instructionVariables =
                    evalType === "llm"
                      ? extractVariablesFromMessages(
                          instructions,
                          messages,
                          templateFormat,
                        )
                      : hasInstructions
                        ? extractVariables(instructions, templateFormat)
                        : [];
                  const hasInstructionVariables =
                    instructionVariables.length > 0;
                  const instructionsReady =
                    hasInstructions && hasInstructionVariables;
                  const hasTestInput =
                    mode === "composite"
                      ? hasCompositeChildren
                      : evalType === "code"
                        ? hasCode
                        : instructionsReady;
                  const testDisabled =
                    isTesting ||
                    !hasTestInput ||
                    !playgroundReady ||
                    (mode !== "composite" &&
                      (!!jevBlockedReason || !!choiceError));

                  let testDisabledReason = "";
                  if (mode !== "composite" && jevBlockedReason) {
                    testDisabledReason = jevBlockedReason;
                  } else if (mode !== "composite" && choiceError) {
                    testDisabledReason = choiceError;
                  } else if (isTesting) {
                    testDisabledReason = "Test is already running.";
                  } else if (!playgroundReady) {
                    testDisabledReason =
                      "Fix invalid JSON or select required test input before running a test.";
                  } else if (mode === "composite" && !hasCompositeChildren) {
                    testDisabledReason =
                      "Add at least one child evaluation to run a test.";
                  } else if (
                    mode !== "composite" &&
                    evalType === "code" &&
                    !hasCode
                  ) {
                    testDisabledReason =
                      "Write some code before running a test.";
                  } else if (
                    mode !== "composite" &&
                    evalType !== "code" &&
                    !hasInstructions
                  ) {
                    testDisabledReason =
                      "Add instructions before running a test.";
                  } else if (
                    mode !== "composite" &&
                    evalType !== "code" &&
                    !hasInstructionVariables
                  ) {
                    testDisabledReason =
                      templateFormat === "jinja"
                        ? "Your Jinja template has no variables. Reference an input with a {{ variable }} expression or a {% ... %} block (e.g. {{ input }}) so test input can be passed in."
                        : "Your Mustache template has no variables. Add a {{variable}} placeholder (e.g. {{input}}) so test input can be passed in.";
                  }

                  return (
                    <CustomTooltip
                      show={testDisabled && !!testDisabledReason}
                      type=""
                      title={testDisabledReason}
                      arrow
                    >
                      <span>
                        <Button
                          variant="outlined"
                          size="small"
                          onClick={handleTestEvaluation}
                          disabled={testDisabled}
                          startIcon={
                            isTesting ? (
                              <CircularProgress size={14} />
                            ) : (
                              <Iconify
                                icon="solar:play-circle-linear"
                                width={14}
                              />
                            )
                          }
                        >
                          {isTesting ? "Testing..." : "Test Evaluation"}
                        </Button>
                      </span>
                    </CustomTooltip>
                  );
                })()}
                {(() => {
                  const saveDisabled = isLoading || !canSave;
                  let saveDisabledReason = "";
                  if (isLoading) {
                    saveDisabledReason = "Save is already in progress.";
                  } else if (mode === "composite") {
                    if (!compositeName.trim()) {
                      saveDisabledReason =
                        "Give this composite a name before saving.";
                    } else if (selectedChildren.length === 0) {
                      saveDisabledReason =
                        "Add at least one child evaluation before saving.";
                    }
                  } else if (jevBlockedReason) {
                    saveDisabledReason = jevBlockedReason;
                  } else if (choiceError) {
                    saveDisabledReason = choiceError;
                  } else if (nameError) {
                    saveDisabledReason = nameError;
                  } else if (!name.trim()) {
                    saveDisabledReason =
                      "Give this evaluation a name before saving.";
                  } else if (evalType === "code" && !code.trim()) {
                    saveDisabledReason = "Write some code before saving.";
                  } else if (
                    evalType !== "code" &&
                    !instructions.trim() &&
                    !(
                      evalType === "llm" &&
                      Array.isArray(messages) &&
                      messages.some((m) => (m?.content || "").trim())
                    )
                  ) {
                    saveDisabledReason = "Add instructions before saving.";
                  } else if (
                    evalType !== "code" &&
                    !singleHasInstructionVariables
                  ) {
                    saveDisabledReason =
                      templateFormat === "jinja"
                        ? "Your Jinja template has no variables. Reference an input with a {{ variable }} expression or a {% ... %} block (e.g. {{ input }}) before saving."
                        : "Your Mustache template has no variables. Add a {{variable}} placeholder (e.g. {{input}}) before saving.";
                  }

                  return (
                    <CustomTooltip
                      show={saveDisabled && !!saveDisabledReason}
                      type=""
                      title={saveDisabledReason}
                      arrow
                    >
                      <span>
                        <Button
                          variant="contained"
                          size="small"
                          onClick={
                            mode === "single"
                              ? handleSaveSingle
                              : handleSaveComposite
                          }
                          disabled={saveDisabled}
                          startIcon={
                            <Iconify icon="solar:diskette-linear" width={14} />
                          }
                        >
                          {isLoading ? "Saving..." : "Save Evaluation"}
                        </Button>
                      </span>
                    </CustomTooltip>
                  );
                })()}
              </Box>
            </Box>
          }
        />
      </Box>
      <UnsavedChangesDialog
        open={confirmLeave}
        onClose={() => setConfirmLeave(false)}
        onConfirm={() => {
          setConfirmLeave(false);
          navigate("/dashboard/evaluations");
        }}
        title={`Leave without the ${isNativeJevModel(model) ? "Jev" : "decision model"} settings?`}
        message={`The ${isNativeJevModel(model) ? "Jev" : "decision model"} settings can't be saved yet: ${jevNotSavedReason}. If you leave now, they are lost.`}
        confirmLabel="Leave"
      />
      <UnsavedChangesDialog
        open={pendingMode !== null}
        onClose={handleCancelModeSwitch}
        onConfirm={handleConfirmModeSwitch}
        title="Discard test results?"
        message={`Switching to ${pendingMode === "single" ? "Single" : "Composite"} will clear your current test results. Continue?`}
        confirmLabel="Confirm"
      />
    </Box>
  );
}

export default EvalCreatePage;
