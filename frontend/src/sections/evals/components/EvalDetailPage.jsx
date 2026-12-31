import {
  Box,
  Breadcrumbs,
  Button,
  Checkbox,
  Chip,
  CircularProgress,
  FormControlLabel,
  IconButton,
  Link,
  Menu,
  MenuItem,
  Slider,
  Tab,
  TextField,
  Tooltip,
  Typography,
  useMediaQuery,
  useTheme,
} from "@mui/material";
import PropTypes from "prop-types";
import { SegmentedTabs } from "src/components/tabs/tabs";
import { LoadingScreen } from "src/components/loading-screen";
import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useNavigate, useParams } from "react-router";
import { useEvalDrawerDirty } from "src/pages/dashboard/evals/evalDrawerContext";
import { useSearchParams } from "react-router-dom";
import { useSnackbar } from "notistack";
import {
  useFeatureLocked,
  CAPABILITY,
  useFeatureDenied,
} from "src/hooks/useCapabilities";
import { useErrorLocalizationAvailable } from "src/hooks/useErrorLocalization";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import axios, { endpoints } from "src/utils/axios";
import {
  VIEWER_CANT_CREATE_ALERTS,
  useCanCreateAlerts,
} from "src/sections/projects/runPermission";

import {
  useEvalDetail,
  useUpdateEval,
  useDuplicateEval,
} from "../hooks/useEvalDetail";
import {
  useCreateEvalVersion,
  useEvalVersions,
} from "../hooks/useEvalVersions";
import {
  useCompositeDetail,
  useUpdateCompositeEval,
} from "../hooks/useCompositeEval";
import { useCompositeChildrenUnionKeys } from "../hooks/useCompositeChildrenKeys";
import InstructionEditor from "./InstructionEditor";
import { extractJinjaVariables } from "src/utils/jinjaVariables";
import LLMPromptEditor from "./LLMPromptEditor";
import { deriveLlmInstructions } from "../utils/llmMessageInstructions";
import OutputTypeConfig from "./OutputTypeConfig";
import FewShotExamples from "./FewShotExamples";
import FewShotExamplesEditor, {
  fewShotExamplesError,
  partitionFewShotItems,
  serializeFewShotExamples,
} from "./FewShotExamplesEditor";
import CodeEvalEditor from "./CodeEvalEditor";
import { isEvalTemplateReadOnly } from "src/sections/common/EvalPicker/evalReadOnly";
import ResizablePanels from "src/components/resizablePanels/ResizablePanels";
import TestPlayground from "./TestPlayground";
import {
  loadDatasetPreviewSnapshot,
  readDatasetPreviewParams,
} from "./datasetPreviewHistory";
import CompositeDetailPanel from "./CompositeDetailPanel";
import {
  buildCompositeUpdatePayload,
  compositeChildrenOfSnapshot,
} from "../Helpers/compositeRuntimeConfig";
import EvalFeedbackTab from "./EvalFeedbackTab";
import EvalGroundTruthTab from "./EvalGroundTruthTab";
import EvalAlertsTab, { buildEvalAlertCreateUrl } from "./EvalAlertsTab";
import EvalUsageTab from "./EvalUsageTab";
import VersionBadge from "./VersionBadge";
import {
  isTypedEvalType,
  typedEvalLabel,
} from "src/sections/common/EvalTypes/typedEvalTypes";
import NotInReleaseChip from "src/components/NotInRelease/NotInReleaseChip";
import TypedEvalDetail from "../types/TypedEvalDetail";
import { hasTypedDetail } from "../types/typedViews";
import AgreementTab from "../alignment/AgreementTab";
import BulkDeleteDialog from "./BulkDeleteDialog";
import { EVAL_TAGS } from "../constant";
import CustomTagInput from "./CustomTagInput";
import { withPendingTag } from "./tagUtils";
import JevOutputConfig from "./JevOutputConfig";
import {
  buildJevMapping,
  getJevValidationErrors,
  hasExtraJevMessages,
} from "../utils/jevMapping";
import {
  buildEvalUpdatePayload,
  buildToolsPayload,
  deriveEvalFormStateFromRow,
  deriveEvalFormStateFromVersion,
  diffEvalUpdatePayload,
  reconcileContextOptionsOnRowRefresh,
  resolveVersionEvalType,
} from "../utils/evalUpdatePayload";
import { resolveTestMappingSeed } from "../utils/evalTestMapping";
import { compactDefinition } from "../utils/unsavedDefinition";
import { FAGI_MODEL_VALUES } from "./ModelSelector";
import { getEvalTags } from "./evalTags";
import useDecisionModels from "src/api/evaluations/decision-models";
import {
  findDecisionGroup,
  isDecisionModel,
  isJevDecisionModel,
  isNativeJevModel,
} from "../utils/decisionModels";
import { buildDataInjection } from "src/sections/common/EvalPicker/evalPickerConfigUtils";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import AllowNaSwitch from "src/sections/common/EvalPicker/AllowNaSwitch";
import { allowNaApplies } from "src/sections/common/EvalPicker/allowNaModel";
import { isDecisionModel as isDecisionJudgeModel } from "src/sections/common/DecisionJudges/decisionModels";

// A test whose result never arrives stops showing as running after this.
const TEST_RESULT_TIMEOUT_MS = 60000;

const ERROR_LOCALIZER_LOCKED_TOOLTIP =
  "Error Localization isn't enabled for this workspace.";

const NO_MEDIA_MATCH = {
  matches: false,
  addListener: () => {},
  removeListener: () => {},
  addEventListener: () => {},
  removeEventListener: () => {},
  dispatchEvent: () => false,
};
const matchMediaOrWide = (query) =>
  (typeof window !== "undefined" && window.matchMedia?.(query)) ||
  NO_MEDIA_MATCH;

// On a phone the eval form and the Test pane stack in one column, each at the
// full page width (the page scrolls); from sm up they sit side by side in the
// resizable split.
const DetailsSplit = ({ stacked, leftPanel, rightPanel, ...splitProps }) =>
  stacked ? (
    <Box
      data-layout="phone-stack"
      sx={{ display: "flex", flexDirection: "column", gap: 3, pb: 2 }}
    >
      {leftPanel}
      {rightPanel}
    </Box>
  ) : (
    <ResizablePanels
      {...splitProps}
      leftPanel={leftPanel}
      rightPanel={rightPanel}
    />
  );

DetailsSplit.propTypes = {
  stacked: PropTypes.bool.isRequired,
  leftPanel: PropTypes.node.isRequired,
  rightPanel: PropTypes.node.isRequired,
};

const EvalDetailPage = () => {
  const theme = useTheme();
  const isPhone = useMediaQuery(theme.breakpoints.down("sm"), {
    defaultMatches: false,
    matchMedia: matchMediaOrWide,
  });
  const { evalId } = useParams();
  const navigate = useNavigate();
  const { role } = useAuthContext();
  const canEditEvals =
    RolePermission.EVALS[PERMISSIONS.EDIT_CREATE_DELETE_EVALS][role];
  const canCreateAlerts = useCanCreateAlerts();
  const [searchParams, setSearchParams] = useSearchParams();
  const { enqueueSnackbar } = useSnackbar();
  // Fail closed while capabilities load (both flags true) so gated controls
  // never flash as available before the fetch resolves.
  const { locked: fagiLocked, isLoading: capsLoading } = useFeatureLocked(
    CAPABILITY.TURING_MODELS,
  );
  const { locked: agentEvalLocked } = useFeatureLocked(CAPABILITY.AGENTIC_EVAL);
  // Only a confirmed denial locks Jev: not while capabilities load, and not
  // when their fetch fails (self-hosted always allows Jev; the server checks).
  const jevLocked = useFeatureDenied(CAPABILITY.JEV_MODELS);
  const errorLocalizerAvailable = useErrorLocalizationAvailable();
  // Confirmed denial (loaded AND not allowed). Seed the default model raw and
  // only strip it on confirmed denial, so entitled users don't lose the
  // "turing_large" default while capabilities are still loading.
  const fagiModelsDenied = fagiLocked && !capsLoading;

  const {
    data: evalData,
    isLoading,
    error: fetchError,
  } = useEvalDetail(evalId);
  const updateEval = useUpdateEval(evalId, { isDraft: true });
  const duplicateEval = useDuplicateEval(evalId);
  const createVersion = useCreateEvalVersion(evalId);
  const { data: versionsData } = useEvalVersions(evalId);
  const testPlaygroundRef = useRef(null);

  // Editable fields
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
  const [jevMapping, setJevMapping] = useState({});
  const [outputType, setOutputType] = useState("pass_fail");
  const [passThreshold, setPassThreshold] = useState(0.5);
  const [allowNa, setAllowNa] = useState(false);
  const [choiceScores, setChoiceScores] = useState({});
  // Why the choices on screen cannot be saved (OutputTypeConfig).
  const [choiceError, setChoiceError] = useState("");
  const [multiChoice, setMultiChoice] = useState(false);
  const [description, setDescription] = useState("");
  const [checkInternet, setCheckInternet] = useState(false);
  const [agentMode, setAgentMode] = useState("agent");
  const [summaryType, setSummaryType] = useState("concise");
  const [connectorIds, setConnectorIds] = useState([]);
  const [knowledgeBaseIds, setKnowledgeBaseIds] = useState([]);
  const [contextOptions, setContextOptions] = useState(["variables_only"]);
  const [tags, setTags] = useState([]);
  const [customTagInput, setCustomTagInput] = useState("");
  const [messages, setMessages] = useState([{ role: "system", content: "" }]);
  const [fewShotExamples, setFewShotExamples] = useState([]);
  const {
    datasets: plainFewShotExamples,
    inlineExamples: judgedFewShotExamples,
  } = useMemo(() => partitionFewShotItems(fewShotExamples), [fewShotExamples]);
  const [templateFormat, setTemplateFormat] = useState(
    () =>
      evalData?.template_format ||
      (evalData?.config || {}).template_format ||
      "mustache",
  );
  const [errorLocalizerEnabled, setErrorLocalizerEnabled] = useState(false);
  const errorLocalizerActive =
    errorLocalizerEnabled && !agentEvalLocked && errorLocalizerAvailable;

  // Dataset columns for autocomplete
  const [datasetColumns, setDatasetColumns] = useState([]);
  const [datasetJsonSchemas, setDatasetJsonSchemas] = useState({});
  const handleColumnsLoaded = useCallback((cols, jsonSchemas) => {
    setDatasetColumns(cols || []);
    setDatasetJsonSchemas(jsonSchemas || {});
  }, []);

  // Test state
  const [testPassed, setTestPassed] = useState(() => {
    const preview = readDatasetPreviewParams(searchParams);
    if (!preview.datasetId) return false;
    return Boolean(loadDatasetPreviewSnapshot(evalId, preview.datasetId)?.result);
  });
  const [testError, setTestError] = useState(null);
  const [isTesting, setIsTesting] = useState(false);
  const [testRanWorkingCopy, setTestRanWorkingCopy] = useState(false);
  const [isPlaygroundReady, setIsPlaygroundReady] = useState(false);
  // Variable→column mapping from the active test-panel tab. Used by the
  // InstructionEditor / LLMPromptEditor to highlight mapped variables in
  // green instead of leaving them red after the user binds them.
  const [playgroundMapping, setPlaygroundMapping] = useState({});
  const handlePlaygroundReadyChange = useCallback((ready, mapping) => {
    setIsPlaygroundReady(!!ready);
    if (mapping && typeof mapping === "object") {
      setPlaygroundMapping(mapping);
    }
  }, []);

  // Auto-dismiss test error after 6 seconds
  useEffect(() => {
    if (!testError) return;
    const timer = setTimeout(() => setTestError(null), 6000);
    return () => clearTimeout(timer);
  }, [testError]);

  // Fallback for a test whose result never arrives: Save Version swaps the
  // test panel to the Versions view, which unmounts the running tab and its
  // onTestResult callback. Cancelled by every result so a stale timer never
  // ends a later test.
  const testTimeoutRef = useRef(null);
  const clearTestTimeout = useCallback(() => {
    if (testTimeoutRef.current) {
      clearTimeout(testTimeoutRef.current);
      testTimeoutRef.current = null;
    }
  }, []);
  useEffect(() => clearTestTimeout, [clearTestTimeout]);

  const handleTestResult = useCallback((success, result) => {
    clearTimeout(testTimeoutRef.current);
    testTimeoutRef.current = null;
    setTestPassed(Boolean(success));
    setTestRanWorkingCopy(Boolean(success && result?.ran_working_copy));
    setTestError(
      success
        ? null
        : typeof result === "string"
          ? result
          : JSON.stringify(result),
    );
    setIsTesting(false);
  }, []);

  // Top-level tab — sync with URL ?tab= param
  const [activeTab, setActiveTab] = useState(
    () => searchParams.get("tab") || "details",
  );
  // Tracks leaving Eval Details so an in-flight Set as Default whose
  // TestPlayground unmounted still updates the page when versionsData flips.
  const tabLeftDetailsRef = useRef(false);

  const handleTabChange = useCallback(
    (_, val) => {
      if (val !== "details") {
        tabLeftDetailsRef.current = true;
      }
      setActiveTab(val);
      setTestError(null);
      setTestPassed(false);
      setTestRanWorkingCopy(false);
      setSearchParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          if (val === "details") next.delete("tab");
          else next.set("tab", val);
          return next;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );

  // Track dirty state
  const [isDirty, setIsDirty] = useState(false);
  useEvalDrawerDirty(isDirty);
  const isDirtyRef = useRef(isDirty);
  isDirtyRef.current = isDirty;
  // When true, suppress auto-dirty marking because we're programmatically
  // populating form state from the fetched eval. Controlled editors like
  // Quill can emit spurious onChange events when their value prop changes,
  // which would otherwise flip `isDirty` to true on every fresh load.
  const isPopulatingRef = useRef(false);
  const markDirty = useCallback(() => {
    if (!isPopulatingRef.current) {
      setIsDirty(true);
      setTestError(null);
      setTestPassed(false);
      setTestRanWorkingCopy(false);
    }
  }, []);

  // Derived flags — must be above handleVersionSelect which uses isComposite
  const isComposite = evalData?.template_type === "composite";

  // Version viewing state
  const [viewingVersion, setViewingVersion] = useState(null);
  const viewingVersionRef = useRef(null);
  viewingVersionRef.current = viewingVersion;
  // Saved Tracing/Dataset test inputs the test panel starts from. Replaced
  // (with a new key, which re-seeds those tabs) only when a version is
  // loaded or saved, never by the Test button's auto-save, so a mapping the
  // user is working on is not reset under them.
  const [testMappingSeed, setTestMappingSeed] = useState(null);
  const testMappingSeedCountRef = useRef(0);
  const seedTestPanelFrom = useCallback((version) => {
    testMappingSeedCountRef.current += 1;
    setTestMappingSeed({
      key: testMappingSeedCountRef.current,
      ...resolveTestMappingSeed(version),
    });
  }, []);
  // The composite's live detail (children, weights).
  const { data: compositeDetail } = useCompositeDetail(evalId, isComposite);
  // Every input its children read, a Code child's signature included.
  const compositeUnionKeys = useCompositeChildrenUnionKeys(
    (isComposite && compositeDetail?.children) || undefined,
  );
  // After a save the saved form is the default version: stop viewing the
  // one it was loaded from.
  const stopViewingVersion = useCallback(() => {
    if (!viewingVersionRef.current) return;
    viewingVersionRef.current = null;
    setViewingVersion(null);
    setSearchParams(
      (prev) => {
        if (!prev.has("v")) return prev;
        const next = new URLSearchParams(prev);
        next.delete("v");
        return next;
      },
      { replace: true },
    );
  }, [setSearchParams]);
  const isViewingNonDefaultVersion = Boolean(
    viewingVersion && !(viewingVersion.is_default ?? viewingVersion.isDefault),
  );

  // Reset per-eval refs and transient UI state before baseline sync runs.
  const initialLoadDone = useRef(false);
  const baselineFormStateRef = useRef(null);
  // Pre-activation evalData ref skipped until GET /detail/ returns a fresh row.
  const staleEvalDataBeforeActivationRef = useRef(null);
  const prevEvalIdRef = useRef(evalId);
  const [navResetTick, setNavResetTick] = useState(0);
  useEffect(() => {
    if (prevEvalIdRef.current === evalId) return;
    prevEvalIdRef.current = evalId;
    initialLoadDone.current = false;
    baselineFormStateRef.current = null;
    staleEvalDataBeforeActivationRef.current = null;
    tabLeftDetailsRef.current = false;
    viewingVersionRef.current = null;
    setViewingVersion(null);
    setIsDirty(false);
    const restoredPreview = readDatasetPreviewParams(searchParams);
    const hasRestoredResult =
      Boolean(restoredPreview.datasetId) &&
      Boolean(
        loadDatasetPreviewSnapshot(evalId, restoredPreview.datasetId)?.result,
      );
    setTestPassed(hasRestoredResult);
    setTestError(null);
    setTestRanWorkingCopy(false);
    setIsTesting(false);
    clearTestTimeout();
    setTestMappingSeed(null);
    setCustomTagInput("");
    setNavResetTick((n) => n + 1);
  }, [evalId]);

  // Baseline form state of the server row (never a viewed version).
  useEffect(() => {
    if (evalData && !isComposite) {
      const prevBaseline = baselineFormStateRef.current;
      const nextBaseline = deriveEvalFormStateFromRow(evalData);
      baselineFormStateRef.current = nextBaseline;
      if (
        prevBaseline &&
        nextBaseline.evalType === "agent" &&
        !viewingVersionRef.current
      ) {
        setContextOptions((current) =>
          reconcileContextOptionsOnRowRefresh(
            current,
            prevBaseline.contextOptions,
            nextBaseline.contextOptions,
          ),
        );
      }
    }
  }, [evalData, isComposite]);

  const applyFormState = useCallback((nextForm) => {
    // Set template format BEFORE instructions so InstructionEditor mounts
    // with the correct key and doesn't lose content on remount.
    setTemplateFormat(nextForm.templateFormat);
    setInstructions(nextForm.instructions);
    setCode(nextForm.code);
    setCodeLanguage(nextForm.codeLanguage);
    setModel(nextForm.model);
    setJevMapping(nextForm.jevMapping);
    setOutputType(nextForm.outputType);
    setPassThreshold(nextForm.passThreshold);
    setChoiceScores(nextForm.choiceScores);
    setMultiChoice(nextForm.multiChoice);
    setCheckInternet(nextForm.checkInternet);
    setAgentMode(nextForm.agentMode);
    setSummaryType(nextForm.summaryType);
    setConnectorIds(nextForm.connectorIds);
    setKnowledgeBaseIds(nextForm.knowledgeBaseIds);
    setContextOptions(nextForm.contextOptions);
    setErrorLocalizerEnabled(nextForm.errorLocalizerEnabled);
    setMessages(nextForm.messages);
    // One list as stored: the selector shows the datasets and plain examples,
    // the editor those with a verdict. An untouched one is saved unchanged.
    setFewShotExamples(nextForm.fewShotExamples || []);
    setAllowNa(Boolean(nextForm.allowNa));
  }, []);

  useEffect(() => {
    if (!viewingVersion || !versionsData?.versions) return;
    const fresh = versionsData.versions.find((v) => v.id === viewingVersion.id);
    if (!fresh) return;
    const freshFlag = fresh.is_default ?? fresh.isDefault ?? false;
    const localFlag =
      viewingVersion.is_default ?? viewingVersion.isDefault ?? false;
    if (freshFlag !== localFlag) {
      setViewingVersion((prev) =>
        prev ? { ...prev, is_default: freshFlag, isDefault: freshFlag } : prev,
      );
    }
  }, [versionsData, viewingVersion]);

  const defaultVersion = useMemo(() => {
    const list = versionsData?.versions || [];
    if (!list.length) return null;
    const byFlag = list.find((v) => v.is_default || v.isDefault);
    if (byFlag) return byFlag;
    // matches backend get_default: highest version_number when none flagged
    return [...list].sort(
      (a, b) =>
        (b.version_number ?? b.versionNumber ?? Number.MIN_SAFE_INTEGER) -
        (a.version_number ?? a.versionNumber ?? Number.MIN_SAFE_INTEGER),
    )[0];
  }, [versionsData]);

  const handleVersionSelect = useCallback(
    (version) => {
      tabLeftDetailsRef.current = false;
      const versionToLoad = version || defaultVersion;
      // Warn if switching versions with unsaved changes
      if (isDirty && version !== null) {
        if (
          !window.confirm(
            "You have unsaved changes. Discard and switch version?",
          )
        )
          return;
      }
      seedTestPanelFrom(versionToLoad);

      if (!versionToLoad) {
        // Deselect — restore to current eval data
        isPopulatingRef.current = true;
        viewingVersionRef.current = null;
        setViewingVersion(null);
        setSearchParams(
          (prev) => {
            const next = new URLSearchParams(prev);
            next.delete("v");
            return next;
          },
          { replace: true },
        );
        if (evalData) {
          applyFormState(deriveEvalFormStateFromRow(evalData));
          setDescription(evalData.description || "");
          setTags(getEvalTags(evalData));
        }
        setIsDirty(false);
        setTimeout(() => {
          isPopulatingRef.current = false;
        }, 0);
        return;
      }

      // Load version config into the form
      isPopulatingRef.current = true;
      viewingVersionRef.current = versionToLoad;
      setViewingVersion(versionToLoad);
      // Description and tags belong to the eval, not to a version snapshot.
      setTags(getEvalTags(evalData));
      setDescription(evalData?.description || "");
      setCustomTagInput("");
      setSearchParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          next.set(
            "v",
            String(versionToLoad.version_number ?? versionToLoad.versionNumber),
          );
          return next;
        },
        { replace: true },
      );
      const config =
        versionToLoad.config_snapshot || versionToLoad.configSnapshot || {};

      // Composite versions: load aggregation + children from snapshot
      if (isComposite) {
        if (config.aggregation_enabled != null) {
          setCompositeAggEnabled(config.aggregation_enabled);
        }
        if (config.aggregation_function) {
          setCompositeAggFunction(config.aggregation_function);
        }
        if (config.composite_child_axis != null) {
          setCompositeChildAxis(config.composite_child_axis);
        }
        if (config.children) {
          setCompositeChildren(
            compositeChildrenOfSnapshot(
              config.children,
              compositeDetail?.children,
            ),
          );
          const weights = {};
          config.children.forEach((c) => {
            weights[c.child_id] = c.weight ?? 1.0;
          });
          setCompositeChildWeights(weights);
        }
        if (versionToLoad.criteria != null) {
          setCompositeDescription(versionToLoad.criteria);
        }
        setIsDirty(false);
        setTimeout(() => {
          isPopulatingRef.current = false;
        }, 0);
        return;
      }

      const nextForm = deriveEvalFormStateFromVersion(versionToLoad, evalData);
      Object.assign(nextForm, {
        allowNa: Boolean(config.allow_na ?? evalData?.config?.allow_na),
      });
      applyFormState(nextForm);
      if (version?.activated) {
        baselineFormStateRef.current = nextForm;
        staleEvalDataBeforeActivationRef.current = evalData;
      }
      setIsDirty(false);
      setTimeout(() => {
        isPopulatingRef.current = false;
      }, 0);
    },
    [
      applyFormState,
      compositeDetail,
      defaultVersion,
      evalData,
      isDirty,
      isComposite,
      seedTestPanelFrom,
      setSearchParams,
    ],
  );

  // An eval that opens on unsaved changes never loads a version; seed the
  // test panel from the default version once the list arrives.
  useEffect(() => {
    if (!testMappingSeed && defaultVersion) seedTestPanelFrom(defaultVersion);
  }, [testMappingSeed, defaultVersion, seedTestPanelFrom]);

  const prevDefaultRef = useRef({ evalId: null, id: null });
  useEffect(() => {
    const nextDefaultId = defaultVersion?.id || null;
    const prev = prevDefaultRef.current;
    if (prev.evalId !== evalId) {
      prevDefaultRef.current = { evalId, id: nextDefaultId };
      tabLeftDetailsRef.current = false;
      staleEvalDataBeforeActivationRef.current = null;
      return;
    }
    prevDefaultRef.current = { evalId, id: nextDefaultId };
    if (
      prev.id &&
      nextDefaultId &&
      prev.id !== nextDefaultId &&
      (activeTab !== "details" || tabLeftDetailsRef.current) &&
      !isDirtyRef.current &&
      viewingVersionRef.current?.id !== nextDefaultId
    ) {
      handleVersionSelect({
        ...defaultVersion,
        is_default: true,
        isDefault: true,
        activated: true,
      });
    }
  }, [evalId, defaultVersion, activeTab, handleVersionSelect]);

  // Three-dot menu
  const [menuAnchor, setMenuAnchor] = useState(null);
  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);
  const [deleteLoading, setDeleteLoading] = useState(false);

  // Warn on page leave with unsaved changes
  useEffect(() => {
    const handler = (e) => {
      if (isDirty) {
        e.preventDefault();
        e.returnValue = "";
      }
    };
    window.addEventListener("beforeunload", handler);
    return () => window.removeEventListener("beforeunload", handler);
  }, [isDirty]);

  // Populate form from API data — skip when viewing a specific version
  useEffect(() => {
    if (evalData && evalData !== staleEvalDataBeforeActivationRef.current) {
      staleEvalDataBeforeActivationRef.current = null;
    }
    if (evalData && !viewingVersion) {
      if (evalData === staleEvalDataBeforeActivationRef.current) {
        return;
      }
      const isCustom = evalData.owner !== "system";
      // During an in-place navigation to another eval under React Router v7
      // BrowserRouter (which updates location in a transition), searchParams
      // can briefly hold the outgoing eval's ?v= while window.location has
      // already moved to the new eval's URL.
      const windowHasCurrentEval =
        typeof window !== "undefined" &&
        evalId &&
        window.location.pathname.endsWith(`/${evalId}`);
      const urlVersion = windowHasCurrentEval
        ? new URLSearchParams(window.location.search).get("v")
        : searchParams.get("v");
      if (urlVersion && !initialLoadDone.current) {
        if (!versionsData) return;
        const match = (versionsData?.versions || []).find(
          (ver) => String(ver.version_number) === String(urlVersion),
        );
        if (match) {
          initialLoadDone.current = true;
          handleVersionSelect(match);
          return;
        }
      }
      if (
        isCustom &&
        !urlVersion &&
        !evalData.has_unsaved_changes &&
        !initialLoadDone.current
      ) {
        if (!versionsData) return;
        if (defaultVersion) {
          initialLoadDone.current = true;
          handleVersionSelect(defaultVersion);
          return;
        }
      }
      // On initial load, always populate. On subsequent refetches, only populate
      // if the user hasn't made edits (isDirty).
      if (!initialLoadDone.current || !isDirty) {
        // Guard against spurious onChange events from controlled editors:
        // set the populating flag BEFORE any setter, so any onChange that
        // fires while React flushes these updates is ignored by markDirty.
        isPopulatingRef.current = true;
        applyFormState(deriveEvalFormStateFromRow(evalData));
        setDescription(evalData.description || "");
        setTags(getEvalTags(evalData));
        setIsDirty(false);
        initialLoadDone.current = true;
        // Release the populating guard after React flushes this batch so
        // any trailing onChange events from the controlled editors land in
        // the next microtask and get suppressed by markDirty().
        // A composite renders none of those editors: don't miss an edit made
        // just after a re-read.
        setTimeout(
          () => {
            isPopulatingRef.current = false;
          },
          isComposite ? 0 : 100,
        );
      }
    }
  }, [evalId, navResetTick, evalData, versionsData, defaultVersion]); // eslint-disable-line react-hooks/exhaustive-deps

  const evalType = viewingVersion
    ? resolveVersionEvalType(viewingVersion, evalData)
    : evalData?.eval_type || "llm";
  const showTypedDetail = isTypedEvalType(evalType) && hasTypedDetail(evalType);
  const typedNotOffered = isTypedEvalType(evalType) && !showTypedDetail;
  const agreementTabs = AgreementTab.ready ? ["agreement"] : [];
  const isSystemEval = evalData?.owner === "system";
  const allowNaShown = allowNaApplies({
    evalType,
    isSystemEval,
    decisionModel: isDecisionJudgeModel(model) ? model : null,
    supportsNa: evalData?.supports_na,
  });

  const hasDataInjection =
    evalType === "agent" &&
    Array.isArray(contextOptions) &&
    contextOptions.some((o) => o && o !== "variables_only");

  const hasTemplateVariable =
    templateFormat === "jinja"
      ? extractJinjaVariables(instructions).length > 0
      : /\{\{\s*[^{}]+?\s*\}\}/.test(instructions);

  const needsTemplateVariable =
    evalType !== "code" &&
    !hasDataInjection &&
    !isComposite &&
    !hasTemplateVariable;

  // A code eval has no Instructions field: its hint is about the code.
  const variableTooltip =
    evalType === "code"
      ? !code?.trim()
        ? "Code is required"
        : ""
      : !instructions?.trim()
        ? "Instructions are required"
        : needsTemplateVariable
          ? `Instructions must contain at least one ${templateFormat === "jinja" ? "Jinja" : "Mustache"} variable (e.g. {{input}})`
          : "";

  const updateComposite = useUpdateCompositeEval(evalId);

  // Composite edit state — populated from compositeDetail / evalData
  const [compositeName, setCompositeName] = useState("");
  const [compositeDescription, setCompositeDescription] = useState("");
  const [compositeAggEnabled, setCompositeAggEnabled] = useState(true);
  const [compositeAggFunction, setCompositeAggFunction] =
    useState("weighted_avg");
  const [compositeChildAxis, setCompositeChildAxis] = useState("");
  const [compositeChildren, setCompositeChildren] = useState([]);
  const [compositeChildWeights, setCompositeChildWeights] = useState({});

  // Sync composite edit state from fetched data. Guard with isPopulatingRef
  // so onChange handlers don't flip dirty during the initial populate. An
  // unsaved edit outlives a re-read of the composite the form already holds.
  const formCompositeIdRef = useRef(null);
  useEffect(() => {
    if (!isComposite || !compositeDetail) return;
    if (isDirtyRef.current && formCompositeIdRef.current === evalId) return;
    formCompositeIdRef.current = evalId;
    isPopulatingRef.current = true;
    setCompositeName(compositeDetail.name || "");
    setCompositeDescription(compositeDetail.description || "");
    setCompositeAggEnabled(compositeDetail.aggregation_enabled !== false);
    setCompositeAggFunction(
      compositeDetail.aggregation_function || "weighted_avg",
    );
    setCompositeChildAxis(compositeDetail.composite_child_axis || "");
    setCompositeChildren(compositeDetail.children || []);
    // Seed weights map from children
    const weights = {};
    (compositeDetail.children || []).forEach((c) => {
      if (c.weight != null) weights[c.child_id] = c.weight;
    });
    setCompositeChildWeights(weights);
    // Release populating flag after React flushes these updates
    setTimeout(() => {
      isPopulatingRef.current = false;
    }, 0);
  }, [isComposite, compositeDetail, evalId]);

  const isSaving =
    updateEval.isLoading ||
    createVersion.isLoading ||
    updateComposite.isPending;

  // Extract variables for the test panel
  const variables = useMemo(() => {
    // Composite templates have no declared required_keys of their own —
    // the authoritative list is the union of each child's inputs.
    // Without this path the TestPlayground would show no inputs to map
    // and Run Composite would fire with an empty mapping, causing every
    // child to fail at runtime.
    if (isComposite) return compositeUnionKeys;
    const requiredKeys =
      evalData?.config?.required_keys || evalData?.required_keys || [];
    // For code evals the instructions field is reused by the backend to
    // carry the criteria/description text (there is no Jinja prompt), so
    // skip the {{var}} regex scan — it would otherwise match things like
    // Python f-strings or dict braces inside code and pollute the mapping
    // UI with fake variables.
    if (evalType === "code") {
      return [...new Set(requiredKeys)];
    }
    let templateVars;
    if (templateFormat === "jinja") {
      templateVars = extractJinjaVariables(instructions || "");
    } else {
      const matches =
        (instructions || "").match(/\{\{\s*([^{}]+?)\s*\}\}/g) || [];
      templateVars = matches.map((m) => m.replace(/\{\{|\}\}/g, "").trim());
    }
    return [...new Set([...requiredKeys, ...templateVars])];
  }, [
    instructions,
    templateFormat,
    evalData,
    evalType,
    isComposite,
    compositeUnionKeys,
  ]);

  // The existing mapping/editor props retain their legacy names on the wire.
  const isJevModel = isDecisionModel(model);
  const decisionCatalog = useDecisionModels(isJevModel);
  const decisionGroup = findDecisionGroup(decisionCatalog.data || [], model);
  const decisionLabel = isNativeJevModel(model)
    ? "Jev"
    : decisionGroup?.label || "This decision model";
  const decisionLocked = isJevDecisionModel(model) && jevLocked;
  const effectiveConfig = useMemo(
    () =>
      viewingVersion
        ? viewingVersion.config_snapshot || viewingVersion.configSnapshot || {}
        : evalData?.config || {},
    [viewingVersion, evalData],
  );
  const jevPayload = useMemo(
    () =>
      isJevModel
        ? { jev_mapping: buildJevMapping(outputType, choiceScores, jevMapping) }
        : {},
    [isJevModel, outputType, choiceScores, jevMapping],
  );
  const jevMessages =
    evalType === "llm" ? messages : effectiveConfig.messages || [];
  const jevErrors = isJevModel
    ? getJevValidationErrors({
        modelLabel: decisionLabel,
        modelGroup: decisionGroup,
        mapping: jevPayload.jev_mapping,
        config: {
          ...effectiveConfig,
          // Only agent evals use agent_mode; an LLM judge drafted on the
          // Agents tab keeps a stale "agent" value that the backend ignores.
          agent_mode: undefined,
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
        inputDataTypes: evalData?.input_data_types,
        messages: jevMessages,
      })
    : [];
  const jevError = jevErrors[0];
  const jevTestBlocked = Boolean(jevError || decisionLocked);

  // What Test runs: the unsaved definition on screen, carried in the
  // playground request's config.unsaved_definition so unsaved edits are
  // scored directly without waiting on a saved version.
  const unsavedDefinition = useMemo(() => {
    if (!evalData || isSystemEval || isComposite || isViewingNonDefaultVersion)
      return null;
    const payload = buildEvalUpdatePayload(
      {
        evalType,
        templateFormat,
        instructions,
        code,
        codeLanguage,
        model: evalType === "code" ? undefined : model,
        jevMapping,
        outputType,
        passThreshold,
        choiceScores,
        multiChoice,
        checkInternet,
        agentMode,
        summaryType,
        connectorIds,
        knowledgeBaseIds,
        contextOptions,
        errorLocalizerEnabled,
        messages,
        fewShotExamples,
      },
      { errorLocalizerAvailable, agentEvalLocked },
    );
    if (allowNaShown) {
      payload.allow_na = allowNa;
    }
    return compactDefinition(payload);
  }, [
    evalData,
    isSystemEval,
    isComposite,
    isViewingNonDefaultVersion,
    evalType,
    templateFormat,
    instructions,
    code,
    codeLanguage,
    model,
    jevMapping,
    outputType,
    passThreshold,
    choiceScores,
    multiChoice,
    checkInternet,
    agentMode,
    summaryType,
    connectorIds,
    knowledgeBaseIds,
    contextOptions,
    errorLocalizerEnabled,
    errorLocalizerAvailable,
    agentEvalLocked,
    messages,
    fewShotExamples,
    allowNaShown,
    allowNa,
  ]);

  // Save version
  const handleSaveVersion = useCallback(async () => {
    if (jevError) {
      enqueueSnackbar(jevError, { variant: "error" });
      return;
    }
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
    if (fagiLocked && evalType !== "code" && !model && !isComposite) {
      enqueueSnackbar("Please select a model.", { variant: "error" });
      setOpenModelMenuSignal((n) => n + 1);
      return;
    }
    const exampleError = fewShotExamplesError(fewShotExamples);
    if (exampleError) {
      enqueueSnackbar(exampleError, { variant: "error" });
      return;
    }
    try {
      const dataInjection = buildDataInjection(contextOptions);
      const summary =
        summaryType === "custom"
          ? { type: "custom", custom: "" }
          : { type: summaryType };
      const tools = buildToolsPayload(connectorIds);
      const tagsToSave = withPendingTag(tags, customTagInput);
      const currentFormState = {
        evalType,
        templateFormat,
        instructions,
        code,
        codeLanguage,
        model,
        jevMapping,
        outputType,
        passThreshold,
        choiceScores,
        multiChoice,
        checkInternet,
        agentMode,
        summaryType,
        connectorIds,
        knowledgeBaseIds,
        contextOptions,
        errorLocalizerEnabled,
        messages,
        fewShotExamples,
      };
      // Update the template first
      const payload = {
        ...buildEvalUpdatePayload(currentFormState, {
          errorLocalizerAvailable,
          agentEvalLocked,
        }),
        allow_na: allowNaShown ? allowNa : undefined,
        description: description || null,
        tags: tagsToSave,
      };
      await updateEval.mutateAsync(payload);
      baselineFormStateRef.current = currentFormState;
      setTags(tagsToSave);
      setCustomTagInput("");

      // Build a config snapshot for the version so it captures the full state
      const configSnapshot = {
        ...(isJevModel ? effectiveConfig : evalData?.config || {}),
        ...jevPayload,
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
        check_internet: checkInternet,
        agent_mode: evalType === "agent" ? agentMode : undefined,
        tools: evalType === "agent" ? tools : undefined,
        knowledge_bases: evalType === "agent" ? knowledgeBaseIds : undefined,
        data_injection: evalType === "agent" ? dataInjection : undefined,
        summary: evalType === "agent" ? summary : undefined,
        error_localizer_enabled: errorLocalizerActive,
        template_format: templateFormat,
        messages: evalType === "llm" ? messages : undefined,
        few_shot_examples: ["llm", "agent"].includes(evalType)
          ? serializeFewShotExamples(fewShotExamples)
          : undefined,
        allow_na: allowNaShown ? allowNa : undefined,
      };
      const testMapping = testPlaygroundRef.current?.getTestMapping?.() ?? null;
      const newVersion = await createVersion.mutateAsync({
        config_snapshot: configSnapshot,
        criteria: evalType === "code" ? code : instructions,
        model,
        ...(testMapping ? { test_mapping: testMapping } : {}),
      });
      enqueueSnackbar(`Version V${newVersion?.version_number ?? ""} saved`, {
        variant: "success",
      });
      setIsDirty(false);
      // Switch to viewing the newly created version
      if (newVersion?.version_number) {
        // The response carries the saved test inputs (merged with the tabs
        // this save did not send), so the panel reopens with them.
        const savedVersion = {
          ...newVersion,
          config_snapshot: configSnapshot,
          test_mapping: newVersion.test_mapping ?? null,
        };
        seedTestPanelFrom(savedVersion);
        setViewingVersion(savedVersion);
        setSearchParams(
          (prev) => {
            const next = new URLSearchParams(prev);
            next.set("v", String(newVersion.version_number));
            return next;
          },
          { replace: true },
        );
        // Switch to versions tab and highlight the new version
        testPlaygroundRef.current?.switchToVersion?.(newVersion.id);
      } else {
        setViewingVersion(null);
      }
    } catch (err) {
      enqueueSnackbar(
        getSafeActionErrorMessage(err, "Failed to save version"),
        { variant: "error" },
      );
    }
  }, [
    jevError,
    jevPayload,
    isJevModel,
    effectiveConfig,
    templateFormat,
    isComposite,
    evalType,
    agentEvalLocked,
    fagiLocked,
    evalData,
    instructions,
    code,
    codeLanguage,
    model,
    outputType,
    passThreshold,
    choiceScores,
    multiChoice,
    description,
    tags,
    customTagInput,
    checkInternet,
    agentMode,
    summaryType,
    connectorIds,
    knowledgeBaseIds,
    contextOptions,
    errorLocalizerEnabled,
    errorLocalizerAvailable,
    errorLocalizerActive,
    jevMapping,
    messages,
    fewShotExamples,
    allowNa,
    allowNaShown,
    updateEval,
    createVersion,
    enqueueSnackbar,
    seedTestPanelFrom,
    setSearchParams,
  ]);

  // Save composite eval changes via PATCH — also creates a new version.
  const handleSaveComposite = useCallback(async () => {
    try {
      const result = await updateComposite.mutateAsync(
        buildCompositeUpdatePayload({
          name: compositeName,
          description: compositeDescription,
          aggregationEnabled: compositeAggEnabled,
          aggregationFunction: compositeAggFunction,
          childAxis: compositeChildAxis,
          children: compositeChildren,
          weights: compositeChildWeights,
        }),
      );
      const vNum = result?.version_number;
      enqueueSnackbar(
        vNum
          ? `Composite evaluation saved — V${vNum}`
          : "Composite evaluation saved",
        { variant: "success" },
      );
      setIsDirty(false);
      stopViewingVersion();
    } catch (err) {
      enqueueSnackbar(
        getSafeActionErrorMessage(err, "Failed to save composite"),
        { variant: "error" },
      );
    }
  }, [
    compositeName,
    compositeDescription,
    compositeAggEnabled,
    compositeAggFunction,
    compositeChildAxis,
    compositeChildren,
    compositeChildWeights,
    updateComposite,
    enqueueSnackbar,
    stopViewingVersion,
  ]);

  // Test evaluation — auto-saves current config before running
  const handleTestEvaluation = useCallback(async () => {
    if (isViewingNonDefaultVersion) {
      return;
    }
    if (jevTestBlocked) {
      enqueueSnackbar(jevError || "Not included in your plan", {
        variant: "error",
      });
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
    setTestRanWorkingCopy(false);
    try {
      // Persist only fields that differ from the server row so a no-edit Test
      // leaves older rows untouched.
      if (!isSystemEval && !isComposite) {
        const currentFormState = {
          evalType,
          templateFormat,
          instructions,
          code,
          codeLanguage,
          model,
          jevMapping,
          outputType,
          passThreshold,
          choiceScores,
          multiChoice,
          checkInternet,
          agentMode,
          summaryType,
          connectorIds,
          knowledgeBaseIds,
          contextOptions,
          errorLocalizerEnabled,
          messages,
          fewShotExamples,
        };
        const baselineFormState =
          baselineFormStateRef.current || deriveEvalFormStateFromRow(evalData);
        const buildFlags = { errorLocalizerAvailable, agentEvalLocked };
        const diffPayload = diffEvalUpdatePayload(
          buildEvalUpdatePayload(baselineFormState, buildFlags),
          buildEvalUpdatePayload(currentFormState, buildFlags),
          evalType,
        );
        const savedCfg = evalData?.config || {};
        if (allowNaShown && allowNa !== Boolean(savedCfg.allow_na)) {
          diffPayload.allow_na = allowNa;
        }
        await updateEval.mutateAsync(diffPayload);
        baselineFormStateRef.current = currentFormState;
        stopViewingVersion();
      }
      // Save only an edited composite: each save makes a new default version.
      if (isComposite && !isSystemEval && isDirty) {
        await updateComposite.mutateAsync(
          buildCompositeUpdatePayload({
            name: compositeName,
            description: compositeDescription,
            aggregationEnabled: compositeAggEnabled,
            aggregationFunction: compositeAggFunction,
            childAxis: compositeChildAxis,
            children: compositeChildren,
            weights: compositeChildWeights,
          }),
        );
        setIsDirty(false);
        stopViewingVersion();
      }
      testPlaygroundRef.current?.runTest?.(evalId);
      clearTestTimeout();
      testTimeoutRef.current = setTimeout(() => {
        testTimeoutRef.current = null;
        setIsTesting(false);
      }, TEST_RESULT_TIMEOUT_MS);
    } catch (error) {
      const message = getSafeActionErrorMessage(error, "Failed to run test");
      // The line beside the button is cut to a few words; a refused composite
      // save says what to change, so show all of it.
      if (isComposite) enqueueSnackbar(message, { variant: "error" });
      handleTestResult(false, message);
      setIsTesting(false);
    }
  }, [
    jevError,
    jevTestBlocked,
    jevMapping,
    templateFormat,
    enqueueSnackbar,
    evalData,
    evalId,
    evalType,
    agentEvalLocked,
    errorLocalizerAvailable,
    errorLocalizerEnabled,
    fagiLocked,
    isSystemEval,
    isComposite,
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
    connectorIds,
    knowledgeBaseIds,
    contextOptions,
    messages,
    fewShotExamples,
    allowNa,
    allowNaShown,
    updateEval,
    updateComposite,
    handleTestResult,
    clearTestTimeout,
    compositeName,
    compositeDescription,
    compositeAggEnabled,
    compositeAggFunction,
    compositeChildAxis,
    compositeChildren,
    compositeChildWeights,
    isDirty,
    isViewingNonDefaultVersion,
    stopViewingVersion,
  ]);

  // Delete
  const handleDeleteClick = useCallback(() => {
    setMenuAnchor(null);
    setDeleteDialogOpen(true);
  }, []);

  const handleDeleteCancel = useCallback(() => {
    if (!deleteLoading) {
      setDeleteDialogOpen(false);
    }
  }, [deleteLoading]);

  const handleDeleteConfirm = useCallback(async () => {
    setDeleteLoading(true);
    try {
      await axios.post(endpoints.develop.eval.deleteEvalsTemplate, {
        eval_template_id: evalId,
      });
      enqueueSnackbar("Evaluation deleted", { variant: "success" });
      navigate("/dashboard/evaluations");
    } catch {
      enqueueSnackbar("Failed to delete evaluation", { variant: "error" });
      setDeleteLoading(false);
    }
  }, [evalId, enqueueSnackbar, navigate]);

  if (isLoading) {
    return <LoadingScreen sx={{ height: "100%", minHeight: "60vh" }} />;
  }

  if (fetchError || !evalData) {
    return (
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          alignItems: "center",
          py: 8,
          gap: 2,
        }}
      >
        <Typography color="error">Failed to load evaluation</Typography>
        <Button
          variant="outlined"
          onClick={() => navigate("/dashboard/evaluations")}
        >
          Back to list
        </Button>
      </Box>
    );
  }

  const hasServerUnsavedChanges = Boolean(
    !isSystemEval && !isComposite && evalData?.has_unsaved_changes,
  );
  const hasUnsavedChanges =
    isDirty || (!viewingVersion && hasServerUnsavedChanges);

  const typeRole = isComposite
    ? "info"
    : evalType === "code"
      ? "warning"
      : evalType === "agent"
        ? "success"
        : "discovery";

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        minHeight: 0,
      }}
    >
      {/* Header — breadcrumb + version + menu */}
      <Box
        sx={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          mb: 1.5,
          flexShrink: 0,
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1.5,
            ...(isPhone && { minWidth: 0, flexWrap: "wrap", rowGap: 0.5 }),
          }}
        >
          <Breadcrumbs sx={isPhone ? { minWidth: 0 } : undefined}>
            <Link
              underline="hover"
              color="text.secondary"
              sx={{ cursor: "pointer" }}
              onClick={() => navigate("/dashboard/evaluations")}
            >
              Evals List
            </Link>
            <Typography
              color="text.primary"
              fontWeight={600}
              sx={isPhone ? { overflowWrap: "anywhere" } : undefined}
            >
              {evalData.name}
            </Typography>
          </Breadcrumbs>
          <VersionBadge
            version={
              viewingVersion
                ? `V${viewingVersion.version_number}`
                : evalData.current_version || "V1"
            }
          />
          {hasUnsavedChanges && !isSystemEval && (
            <Box
              data-testid="unsaved-changes-badge"
              sx={{
                px: 1,
                py: 0.25,
                borderRadius: "4px",
                fontSize: "11px",
                fontWeight: 600,
                backgroundColor: "status.warning.bg",
                color: "status.warning.fg",
              }}
            >
              Unsaved changes
            </Box>
          )}
          <Box
            sx={{
              px: 1,
              py: 0.25,
              borderRadius: "4px",
              fontSize: "11px",
              fontWeight: 600,
              backgroundColor: `status.${typeRole}.bg`,
              color: `status.${typeRole}.fg`,
            }}
          >
            {(() => {
              if (!isComposite) {
                return evalType === "code"
                  ? "Code"
                  : evalType === "agent"
                    ? "Agent"
                    : typedEvalLabel(evalType) ?? "LLM";
              }
              const typeLabels = { code: "Code", agent: "Agent", llm: "LLM" };
              const kids =
                compositeChildren?.length > 0
                  ? compositeChildren
                  : compositeDetail?.children || [];
              const childTypes = [
                ...new Set(
                  kids.map(
                    (c) => typeLabels[c.eval_type] || c.eval_type || "LLM",
                  ),
                ),
              ];
              return childTypes.length > 0
                ? childTypes.join(", ")
                : "Composite";
            })()}
          </Box>
        </Box>
        <Box sx={{ display: "flex", gap: 1, alignItems: "center" }}>
          {evalData?.name && (
            <Tooltip title={canCreateAlerts ? "" : VIEWER_CANT_CREATE_ALERTS}>
              <span>
                <Button
                  variant="outlined"
                  color="inherit"
                  size="small"
                  disabled={!canCreateAlerts}
                  startIcon={
                    <Iconify icon="solar:bell-bing-linear" width={16} />
                  }
                  onClick={() => navigate(buildEvalAlertCreateUrl(evalId))}
                >
                  Create alert
                </Button>
              </span>
            </Tooltip>
          )}
          {isSystemEval ? (
            <Typography variant="caption" color="text.disabled">
              Read-only (system eval)
            </Typography>
          ) : (
            <>
              <IconButton
                size="small"
                aria-label="More actions"
                onClick={(e) => setMenuAnchor(e.currentTarget)}
              >
                <Iconify icon="solar:menu-dots-bold" width={18} />
              </IconButton>
              <Menu
                anchorEl={menuAnchor}
                open={Boolean(menuAnchor)}
                onClose={() => setMenuAnchor(null)}
              >
                <CustomTooltip
                  show
                  type="black"
                  size="small"
                  title="Create an editable copy of this eval"
                  placement="left"
                  arrow
                >
                  <MenuItem
                    disabled={!canEditEvals}
                    onClick={() => {
                      setMenuAnchor(null);
                      duplicateEval.mutate(evalData?.name, {
                        onSuccess: (result) => {
                          enqueueSnackbar("Evaluation duplicated", {
                            variant: "success",
                          });
                          if (result?.eval_template_id)
                            navigate(
                              `/dashboard/evaluations/${result.eval_template_id}`,
                            );
                        },
                        onError: (error) =>
                          enqueueSnackbar(
                            getSafeActionErrorMessage(
                              error,
                              "Failed to duplicate evaluation",
                            ),
                            { variant: "error" },
                          ),
                      });
                    }}
                  >
                    <Iconify icon="solar:copy-bold" width={14} sx={{ mr: 1 }} />{" "}
                    Duplicate
                  </MenuItem>
                </CustomTooltip>
                <CustomTooltip
                  show
                  type="black"
                  size="small"
                  title="Permanently delete this eval"
                  placement="left"
                  arrow
                >
                  <MenuItem
                    disabled={!canEditEvals}
                    onClick={handleDeleteClick}
                  >
                    <Iconify
                      icon="solar:trash-bin-trash-bold"
                      width={14}
                      sx={{ mr: 1 }}
                    />{" "}
                    Delete
                  </MenuItem>
                </CustomTooltip>
              </Menu>
            </>
          )}
        </Box>
      </Box>

      <BulkDeleteDialog
        open={deleteDialogOpen}
        count={1}
        onConfirm={handleDeleteConfirm}
        onCancel={handleDeleteCancel}
        isLoading={deleteLoading}
      />

      {/* Top Tabs */}
      <SegmentedTabs
        value={activeTab}
        onChange={handleTabChange}
        sx={{ mb: 1.5, flexShrink: 0, width: "fit-content" }}
      >
        {(evalType === "code" || isComposite || isTypedEvalType(evalType)
          ? ["details", "usage", "alerts", ...agreementTabs]
          : [
              "details",
              "usage",
              "alerts",
              "feedback",
              "ground_truth",
              ...agreementTabs,
            ]
        ).map((tab) => {
          const labels = {
            details: "Eval Details",
            usage: "Usage",
            alerts: "Alerts",
            feedback: "Feedback",
            ground_truth: "Ground Truth",
            agreement: "Agreement",
          };
          return <Tab key={tab} value={tab} label={labels[tab]} />;
        })}
      </SegmentedTabs>

      {/* ═══ W7: a typed eval's own Details ═══ */}
      {activeTab === "details" && showTypedDetail && (
        <Box sx={{ flex: 1, minHeight: 0, overflow: "auto" }}>
          <TypedEvalDetail
            evalType={evalType}
            templateId={evalId}
            evalData={evalData}
          />
        </Box>
      )}

      {/* A typed eval this release does not offer: never the judge editor, whose
          Save would write a judge over its definition. */}
      {activeTab === "details" && typedNotOffered && (
        <Box>
          <NotInReleaseChip />
        </Box>
      )}

      {/* ═══ Eval Details Tab — playground layout ═══ */}
      {activeTab === "details" && !showTypedDetail && !typedNotOffered && (
        <Box
          sx={{ flex: 1, minHeight: 0, ...(isPhone && { overflowY: "auto" }) }}
        >
          <DetailsSplit
            stacked={isPhone}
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
                  pr: isPhone ? 0.5 : 2,
                  py: 0.5,
                  height: "100%",
                  // System evals: show not-allowed cursor on all disabled MUI inputs
                  ...(isSystemEval && {
                    "& .Mui-disabled": { cursor: "not-allowed !important" },
                    "& .Mui-disabled input, & .Mui-disabled textarea, & .Mui-disabled .MuiSelect-select":
                      { cursor: "not-allowed !important" },
                    "& .Mui-disabled .MuiSlider-thumb, & .Mui-disabled .MuiSlider-track, & .Mui-disabled .MuiSlider-rail":
                      { cursor: "not-allowed" },
                  }),
                }}
              >
                {/* Version viewing banner — only when viewing a non-default older version */}
                {viewingVersion &&
                  !(viewingVersion.is_default ?? viewingVersion.isDefault) && (
                    <Box
                      sx={{
                        display: "flex",
                        alignItems: "center",
                        gap: 1,
                        px: 1.5,
                        py: 1,
                        borderRadius: "8px",
                        border: "1px solid",
                        borderColor: "primary.main",
                        backgroundColor: "status.discovery.bg",
                      }}
                    >
                      <Iconify
                        icon="solar:eye-bold"
                        width={14}
                        sx={{ color: "primary.main", flexShrink: 0 }}
                      />
                      <Typography
                        variant="caption"
                        sx={{ flex: 1, fontSize: "11px" }}
                      >
                        Viewing{" "}
                        <strong>V{viewingVersion.version_number}</strong>{" "}
                        config. Edit and save to create a new version.
                      </Typography>
                      <Button
                        size="small"
                        variant="text"
                        onClick={() => {
                          if (
                            isDirty &&
                            !window.confirm(
                              "You have unsaved changes. Discard and go back to default?",
                            )
                          )
                            return;
                          handleVersionSelect(null);
                        }}
                        sx={{
                          minWidth: 0,
                        }}
                      >
                        Back to default
                      </Button>
                    </Box>
                  )}

                {/* ═══ Composite-specific config ═══ */}
                {isComposite && (
                  <CompositeDetailPanel
                    name={compositeName}
                    description={compositeDescription}
                    aggregationEnabled={compositeAggEnabled}
                    aggregationFunction={compositeAggFunction}
                    compositeChildAxis={compositeChildAxis}
                    children={compositeChildren}
                    childWeights={compositeChildWeights}
                    editable={!isSystemEval}
                    disabled={isSaving}
                    templateId={evalId}
                    onNameChange={(v) => {
                      setCompositeName(v);
                      markDirty();
                    }}
                    onDescriptionChange={(v) => {
                      setCompositeDescription(v);
                      markDirty();
                    }}
                    onAggregationEnabledChange={(v) => {
                      setCompositeAggEnabled(v);
                      markDirty();
                    }}
                    onAggregationFunctionChange={(v) => {
                      setCompositeAggFunction(v);
                      markDirty();
                    }}
                    onCompositeChildAxisChange={(v) => {
                      setCompositeChildAxis(v);
                      markDirty();
                    }}
                    onChildrenChange={(v) => {
                      setCompositeChildren(v);
                      markDirty();
                    }}
                    onChildWeightsChange={(v) => {
                      setCompositeChildWeights(v);
                      markDirty();
                    }}
                  />
                )}

                {/* ═══ Eval-type-specific config ═══ */}

                {/*
                System-eval lock-down policy (per product spec):
                  READ-ONLY: instructions, output type, description, tags
                  EDITABLE:  model, agent_mode (pill), + button runtime settings
                             (internet / connectors / KB / summary / data injection),
                             scoring settings WITHIN the chosen output type
                             (choice labels/scores, pass threshold slider)
                User evals: everything editable except the output_type category
                            switch (can edit settings within the type, not switch type).
              */}
                {/* Agent type — InstructionEditor with model bar */}
                {!isComposite && evalType === "agent" && (
                  <InstructionEditor
                    openModelMenuSignal={openModelMenuSignal}
                    outputType={outputType}
                    choiceCount={Object.keys(choiceScores || {}).length}
                    value={instructions}
                    onChange={(v) => {
                      setInstructions(v);
                      markDirty();
                    }}
                    model={model}
                    onModelChange={(v) => {
                      setModel(v);
                      markDirty();
                    }}
                    templateFormat={templateFormat}
                    onTemplateFormatChange={setTemplateFormat}
                    datasetColumns={datasetColumns}
                    datasetJsonSchemas={datasetJsonSchemas}
                    mappedVariables={playgroundMapping}
                    disabled={isSystemEval}
                    modelSelectorDisabled={false}
                    mode={agentMode}
                    onModeChange={(v) => {
                      setAgentMode(v);
                      markDirty();
                    }}
                    useInternet={checkInternet}
                    onUseInternetChange={(v) => {
                      setCheckInternet(v);
                      markDirty();
                    }}
                    activeSummary={summaryType}
                    onActiveSummaryChange={(v) => {
                      setSummaryType(v);
                      markDirty();
                    }}
                    activeConnectorIds={connectorIds}
                    onActiveConnectorIdsChange={(v) => {
                      setConnectorIds(v);
                      markDirty();
                    }}
                    selectedKBs={knowledgeBaseIds}
                    onSelectedKBsChange={(v) => {
                      setKnowledgeBaseIds(v);
                      markDirty();
                    }}
                    activeContextOptions={contextOptions}
                    onActiveContextOptionsChange={(v) => {
                      setContextOptions(v);
                      markDirty();
                    }}
                  />
                )}

                {/* LLM type — message editor (model + template format in
                    its top bar) and few-shot. */}
                {!isComposite && evalType === "llm" && (
                  <>
                    <LLMPromptEditor
                      openModelMenuSignal={openModelMenuSignal}
                      outputType={outputType}
                      choiceCount={Object.keys(choiceScores || {}).length}
                      messages={messages}
                      onMessagesChange={(msgs) => {
                        setMessages(msgs);
                        setInstructions(deriveLlmInstructions(msgs));
                        markDirty();
                      }}
                      templateFormat={templateFormat}
                      onTemplateFormatChange={setTemplateFormat}
                      model={model}
                      onModelChange={(v) => {
                        setModel(v);
                        markDirty();
                      }}
                      datasetColumns={datasetColumns}
                      datasetJsonSchemas={datasetJsonSchemas}
                      disabled={isSystemEval}
                      modelSelectorDisabled={false}
                    />
                  </>
                )}

                {!isComposite && ["llm", "agent"].includes(evalType) && (
                  <>
                    <FewShotExamples
                      isJevModel={isJevModel}
                      modelLabel={decisionLabel}
                      selectedDatasets={plainFewShotExamples}
                      onChange={(v) => {
                        setFewShotExamples([...v, ...judgedFewShotExamples]);
                        markDirty();
                      }}
                      disabled={isSystemEval}
                    />
                    {!isJevModel && (
                      <FewShotExamplesEditor
                        examples={judgedFewShotExamples}
                        outputType={outputType}
                        disabled={isSystemEval}
                        onChange={(v) => {
                          setFewShotExamples([...plainFewShotExamples, ...v]);
                          markDirty();
                        }}
                      />
                    )}
                  </>
                )}

                {/* Code type — Monaco editor with Falcon AI */}
                {!isComposite && evalType === "code" && (
                  <CodeEvalEditor
                    code={code}
                    setCode={(v) => {
                      setCode(v);
                      markDirty();
                    }}
                    codeLanguage={codeLanguage}
                    setCodeLanguage={(v) => {
                      setCodeLanguage(v);
                      markDirty();
                    }}
                    datasetColumns={datasetColumns}
                    disabled={isEvalTemplateReadOnly(evalData)}
                  />
                )}

                {isJevModel && !isComposite && evalType !== "code" && (
                  <JevOutputConfig
                    outputType={outputType}
                    choiceScores={choiceScores}
                    mapping={jevMapping}
                    onChange={(next) => {
                      setJevMapping(next);
                      markDirty();
                    }}
                    errors={jevErrors}
                    hasExtraMessages={hasExtraJevMessages(jevMessages)}
                    disabled={isSystemEval}
                    locked={decisionLocked}
                    modelLabel={decisionLabel}
                  />
                )}

                {/* Output Type — category locked for both system and user;
                  scoring settings (labels/scores/threshold) editable for both. */}
                {!isComposite &&
                  (evalType === "code" ? (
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
                        sx={{ mb: 1, display: "block" }}
                      >
                        Code evaluator returns a score between 0 and 1.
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
                            markDirty();
                          }}
                          min={0}
                          max={100}
                          size="small"
                          valueLabelDisplay="auto"
                          valueLabelFormat={(v) => `${Math.round(v)}%`}
                          disabled={isSystemEval}
                        />
                        <Typography variant="caption">100%</Typography>
                      </Box>
                    </Box>
                  ) : (
                    <OutputTypeConfig
                      isJevModel={isJevModel}
                      modelLabel={decisionLabel}
                      outputType={outputType}
                      onOutputTypeChange={(v) => {
                        setOutputType(v);
                        markDirty();
                      }}
                      choiceScores={choiceScores}
                      onChoiceScoresChange={(v) => {
                        setChoiceScores(v);
                        markDirty();
                      }}
                      onChoiceErrorChange={setChoiceError}
                      onChoiceDraftChange={markDirty}
                      passThreshold={passThreshold}
                      onPassThresholdChange={(v) => {
                        setPassThreshold(v);
                        markDirty();
                      }}
                      multiChoice={multiChoice}
                      onMultiChoiceChange={(v) => {
                        setMultiChoice(v);
                        markDirty();
                      }}
                      disabled={isSystemEval}
                      categoryLocked={true}
                    />
                  ))}

                {allowNaShown && !isComposite && (
                  <AllowNaSwitch
                    checked={allowNa}
                    onChange={(v) => {
                      setAllowNa(v);
                      markDirty();
                    }}
                  />
                )}

                {errorLocalizerAvailable &&
                  !isComposite &&
                  evalType !== "code" && (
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
                                onChange={(e) => {
                                  setErrorLocalizerEnabled(e.target.checked);
                                  markDirty();
                                }}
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
                {!isComposite && (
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
                      placeholder="Enter a description here"
                      value={description}
                      onChange={(e) => {
                        setDescription(e.target.value);
                        markDirty();
                      }}
                      disabled={isSystemEval}
                    />
                  </Box>
                )}

                {/* Tags */}
                {!isComposite && (
                  <Box>
                    <Typography
                      variant="body2"
                      fontWeight={600}
                      sx={{ mb: 0.5 }}
                    >
                      Tags
                    </Typography>
                    <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.75 }}>
                      {/* Selected tags (from backend) + unselected curated tags.
                      All chips share the same UI (icon + outlined/filled).
                      Selected = filled + primary. Unselected = outlined + default. */}
                      {(() => {
                        const curatedValues = new Set(
                          EVAL_TAGS.map((t) => t.value),
                        );

                        // Icon mapping for backend semantic tags. Unknown tags
                        // get a generic bookmark/tag icon.
                        const BACKEND_TAG_ICONS = {
                          SAFETY: "solar:shield-warning-linear",
                          RAG: "solar:database-linear",
                          HALLUCINATION: "solar:danger-circle-linear",
                          CONVERSATION: "solar:chat-round-line-linear",
                          CHAT: "solar:bot-linear",
                          AUDIO: "solar:volume-loud-linear",
                          TEXT: "solar:notes-linear",
                          IMAGE: "solar:gallery-linear",
                          VIDEO: "solar:videocamera-linear",
                          PDF: "mdi:file-pdf-box",
                          FUNCTION: "solar:programming-linear",
                          LLMS: "solar:brain-linear",
                          FUTURE_EVALS: "solar:stars-minimalistic-linear",
                          CUSTOM: "solar:pen-linear",
                        };
                        const humanize = (s) =>
                          String(s)
                            .toLowerCase()
                            .replace(/_/g, " ")
                            .replace(/\b\w/g, (m) => m.toUpperCase());

                        // Extra (backend-only) tags not in the curated list
                        const extraTags = tags.filter(
                          (t) => !curatedValues.has(t),
                        );

                        const renderChip = ({
                          key,
                          icon,
                          label,
                          selected,
                          onClick,
                          onDelete,
                        }) => (
                          <Chip
                            key={key}
                            icon={<Iconify icon={icon} width={13} />}
                            label={label}
                            size="small"
                            variant={selected ? "filled" : "outlined"}
                            color={selected ? "primary" : "default"}
                            onClick={isSystemEval ? undefined : onClick}
                            onDelete={
                              isSystemEval || !onDelete ? undefined : onDelete
                            }
                            sx={{
                              cursor: isSystemEval ? "default" : "pointer",
                            }}
                          />
                        );

                        return (
                          <>
                            {/* Selected backend-only tags first (always "selected") */}
                            {extraTags.map((t) =>
                              renderChip({
                                key: `extra-${t}`,
                                icon:
                                  BACKEND_TAG_ICONS[t] || "solar:tag-linear",
                                label: humanize(t),
                                selected: true,
                                onDelete: () => {
                                  setTags((prev) =>
                                    prev.filter((x) => x !== t),
                                  );
                                  markDirty();
                                },
                              }),
                            )}
                            {/* Curated tags (selected or not) */}
                            {EVAL_TAGS.map((tag) => {
                              const selected = tags.includes(tag.value);
                              return renderChip({
                                key: tag.value,
                                icon: tag.icon,
                                label: tag.label,
                                selected,
                                onClick: () => {
                                  setTags((prev) =>
                                    selected
                                      ? prev.filter((t) => t !== tag.value)
                                      : [...prev, tag.value],
                                  );
                                  markDirty();
                                },
                              });
                            })}
                          </>
                        );
                      })()}
                    </Box>
                    {!isSystemEval && (
                      <CustomTagInput
                        value={customTagInput}
                        onChange={(next) => {
                          setCustomTagInput(next);
                          // Save is gated on isDirty, so typing has to count or
                          // an uncommitted tag could never be saved.
                          markDirty();
                        }}
                        onAdd={(newTag) => {
                          setTags((prev) =>
                            prev.includes(newTag) ? prev : [...prev, newTag],
                          );
                          markDirty();
                        }}
                      />
                    )}
                  </Box>
                )}
              </Box>
            }
            rightPanel={
              <Box
                sx={{
                  pl: isPhone ? 0 : 2,
                  height: isPhone ? "auto" : "100%",
                  display: "flex",
                  flexDirection: "column",
                }}
              >
                <Box sx={{ flex: 1, overflow: "auto", minHeight: 0 }}>
                  <TestPlayground
                    key={evalId}
                    ref={testPlaygroundRef}
                    templateId={evalId}
                    testMappingSeed={testMappingSeed}
                    model={model}
                    instructions={
                      evalType === "code"
                        ? ""
                        : evalType === "llm"
                          ? messages.map((m) => m.content || "").join("\n")
                          : instructions
                    }
                    evalType={evalType}
                    evalTypeId={evalData?.config?.eval_type_id || null}
                    code={code}
                    codeLanguage={codeLanguage}
                    isSystemEval={isSystemEval}
                    requiredKeys={variables}
                    multiChoice={multiChoice}
                    showVersions={!(isSystemEval && evalType === "code")}
                    errorLocalizerEnabled={errorLocalizerActive}
                    onTestResult={handleTestResult}
                    onColumnsLoaded={handleColumnsLoaded}
                    onVersionSelect={handleVersionSelect}
                    unsavedChanges={isDirty}
                    unsavedDefinition={unsavedDefinition}
                    isComposite={isComposite}
                    templateFormat={templateFormat}
                    functionParamsSchema={
                      evalData?.config?.function_params_schema ||
                      evalData?.config?.functionParamsSchema ||
                      null
                    }
                    configParamsDesc={
                      evalData?.config?.config_params_desc ||
                      evalData?.config?.configParamsDesc ||
                      null
                    }
                    onSourceTabChange={() => {
                      setTestError(null);
                      setTestPassed(false);
                      setTestRanWorkingCopy(false);
                    }}
                    onClearResult={() => {
                      setTestError(null);
                      setTestPassed(false);
                      setTestRanWorkingCopy(false);
                    }}
                    onReadyChange={handlePlaygroundReadyChange}
                    useWorkingCopy={!isSystemEval && !isComposite}
                  />
                </Box>

                {/* Bottom action bar */}
                <Box
                  sx={{
                    display: "flex",
                    justifyContent: "flex-end",
                    alignItems: "center",
                    gap: 1,
                    pt: 1.5,
                    mt: "auto",
                    borderTop: "1px solid",
                    borderColor: "divider",
                    flexShrink: 0,
                    pb: 0.5,
                  }}
                >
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
                        {testRanWorkingCopy
                          ? "Test completed (working copy)"
                          : "Test completed"}
                      </Typography>
                    </Box>
                  )}

                  <Tooltip
                    title={
                      isViewingNonDefaultVersion
                        ? "Open the working copy or restore this version to run a test."
                        : variableTooltip ||
                          (!isPlaygroundReady && !isTesting
                            ? "Map all required keys before running"
                            : "")
                    }
                    placement="top"
                  >
                    <span>
                      <Button
                        variant="outlined"
                        size="small"
                        onClick={handleTestEvaluation}
                        disabled={
                          isViewingNonDefaultVersion ||
                          jevTestBlocked ||
                          isTesting ||
                          !isPlaygroundReady ||
                          needsTemplateVariable ||
                          !canEditEvals
                        }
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
                        {isTesting
                          ? "Running..."
                          : isComposite
                            ? "Run Composite"
                            : "Test Evaluation"}
                      </Button>
                    </span>
                  </Tooltip>
                  {!isSystemEval && !isComposite && (
                    <CustomTooltip
                      show={!!(variableTooltip || choiceError)}
                      title={variableTooltip || choiceError}
                      arrow
                      size="small"
                      type="black"
                      placement="top"
                    >
                      <span>
                        <Button
                          variant="contained"
                          size="small"
                          onClick={handleSaveVersion}
                          disabled={
                            Boolean(jevError) ||
                            Boolean(choiceError) ||
                            isSaving ||
                            !hasUnsavedChanges ||
                            needsTemplateVariable ||
                            !canEditEvals
                          }
                          startIcon={
                            isSaving ? (
                              <CircularProgress size={14} />
                            ) : (
                              <Iconify
                                icon="solar:diskette-linear"
                                width={14}
                              />
                            )
                          }
                        >
                          {isSaving ? "Saving..." : "Save Version"}
                        </Button>
                      </span>
                    </CustomTooltip>
                  )}
                  {!isSystemEval && isComposite && (
                    <CustomTooltip
                      show={compositeChildren.length === 0}
                      title="Select at least one child evaluation"
                      arrow
                      size="small"
                      type="black"
                      placement="top"
                    >
                      <span>
                        <Button
                          variant="contained"
                          size="small"
                          onClick={handleSaveComposite}
                          disabled={
                            isSaving ||
                            !isDirty ||
                            compositeChildren.length === 0 ||
                            !canEditEvals
                          }
                          startIcon={
                            isSaving ? (
                              <CircularProgress size={14} />
                            ) : (
                              <Iconify
                                icon="solar:diskette-linear"
                                width={14}
                              />
                            )
                          }
                        >
                          {isSaving ? "Saving..." : "Save Changes"}
                        </Button>
                      </span>
                    </CustomTooltip>
                  )}
                </Box>
              </Box>
            }
          />
        </Box>
      )}

      {/* ═══ Usage Tab ═══ */}
      {activeTab === "usage" && (
        <Box sx={{ flex: 1, minHeight: 0 }}>
          <EvalUsageTab
            templateId={evalId}
            outputType={outputType}
            evalType={evalType}
          />
        </Box>
      )}

      {/* ═══ Alerts Tab ═══ */}
      {activeTab === "alerts" && (
        <Box sx={{ flex: 1, minHeight: 0 }}>
          <EvalAlertsTab
            evalId={evalId || ""}
            evalName={evalData?.name || ""}
          />
        </Box>
      )}

      {/* ═══ Feedback Tab ═══ */}
      {activeTab === "feedback" && (
        <Box sx={{ flex: 1, minHeight: 0 }}>
          <EvalFeedbackTab templateId={evalId} />
        </Box>
      )}

      {/* ═══ W7: Agreement Tab ═══ */}
      {activeTab === "agreement" && (
        <Box sx={{ flex: 1, minHeight: 0 }}>
          <AgreementTab templateId={evalId} evalData={evalData} />
        </Box>
      )}

      {/* ═══ Ground Truth Tab ═══ */}
      {activeTab === "ground_truth" && (
        <Box sx={{ flex: 1, minHeight: 0 }}>
          <EvalGroundTruthTab
            templateId={evalId}
            onSwitchToDetails={() => setActiveTab("details")}
          />
        </Box>
      )}
    </Box>
  );
};

export default EvalDetailPage;
