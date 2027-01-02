import {
  Box,
  Checkbox,
  Chip,
  CircularProgress,
  IconButton,
  ListItemText,
  Menu,
  MenuItem,
  Select,
  Tab,
  Tooltip,
  Typography,
  Button,
  ButtonBase,
} from "@mui/material";
import { SegmentedTabs } from "src/components/tabs/tabs";
import PropTypes from "prop-types";
import React, {
  useCallback,
  useEffect,
  useImperativeHandle,
  useRef,
  useState,
} from "react";
import { useSnackbar } from "notistack";
import { useSearchParams } from "react-router-dom";
import { CreditExhaustionBanner } from "src/components/CreditExhaustionBanner";
import Iconify from "src/components/iconify";
import SvgColor from "src/components/svg-color";
import { useCreditExhaustion } from "src/hooks/use-credit-exhaustion";
import axios, { endpoints } from "src/utils/axios";
import { extractCodeEvaluateParams } from "src/utils/codeEvalParams";
import { extractJinjaVariables } from "src/utils/jinjaVariables";
import logger from "src/utils/logger";
import { canonicalEntries } from "src/utils/utils";
import { camelCaseToTitleCase } from "src/utils/utils";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import CodeEditor from "./CodeEditor";
import DatasetTestMode from "./DatasetTestMode";
import TracingTestMode from "./TracingTestMode";
import SimulationTestMode from "./SimulationTestMode";
import {
  useEvalVersions,
  useSetDefaultVersion,
} from "../hooks/useEvalVersions";
import useErrorLocalizerPoll from "../hooks/useErrorLocalizerPoll";
import EvalResultDisplay from "./EvalResultDisplay";
import {
  clearDatasetPreviewSnapshot,
  loadDatasetPreviewSnapshot,
  PREVIEW_DATASET_ID_PARAM,
  PREVIEW_DATASET_NAME_PARAM,
  PREVIEW_SOURCE_PARAM,
  readDatasetPreviewParams,
  saveDatasetPreviewSnapshot,
} from "./datasetPreviewHistory";
import { buildCompositeRuntimeConfig } from "../Helpers/compositeRuntimeConfig";
import VersionBadge from "./VersionBadge";
import {
  buildTestMappingPayload,
  reconcileMappingToVariables,
} from "../utils/evalTestMapping";
import { parseParamOptions } from "../utils/parseParamOptions";
import { unsavedDefinitionConfig } from "../utils/unsavedDefinition";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import {
  useExecuteCompositeEval,
  useExecuteCompositeEvalAdhoc,
} from "../hooks/useCompositeEval";

const SOURCE_TABS = ["Dataset", "Tracing", "Simulation", "Custom"];

// Stable default so an omitted `requiredKeys` doesn't remint an array each render.
const NO_REQUIRED_KEYS = [];

const camelizeKey = (key = "") =>
  key.replace(/_([a-z])/g, (_, char) => char.toUpperCase());

// A composite answers with success also when every child was refused or failed.
const compositeWithoutResult = (result) => {
  const composite = result?.compositeResult;
  if (!composite?.total_children || composite.completed_children !== 0) {
    return null;
  }
  return (
    composite.children?.find((child) => child.reason)?.reason ||
    "No evaluation of this composite completed."
  );
};

const formatParamLabel = (key) => camelCaseToTitleCase(camelizeKey(key));

// ── Custom JSON Input with AI bar ──
const CustomJsonInput = ({
  variables,
  inputValues,
  onInputChange,
  instructions,
  evalName,
  onColumnsLoaded,
  onJsonErrorChange,
  onJsonValidChange,
}) => {
  const [jsonText, setJsonText] = useState("");
  const [jsonError, setJsonError] = useState(null);
  useEffect(() => {
    onJsonErrorChange?.(jsonError);
  }, [jsonError, onJsonErrorChange]);
  const followUpRef = useRef(null);
  const { enqueueSnackbar } = useSnackbar();

  // AI bar state
  const [aiOpen, setAiOpen] = useState(false);
  const [aiPrompt, setAiPrompt] = useState("");
  const [aiLoading, setAiLoading] = useState(false);
  const [hasResult, setHasResult] = useState(false);
  const [originalJson, setOriginalJson] = useState(null);

  // Extract keys from current JSON - include nested dot-notation paths
  const jsonKeys = React.useMemo(() => {
    try {
      const parsed = JSON.parse(jsonText);
      if (typeof parsed !== "object" || Array.isArray(parsed)) return [];
      const keys = [];
      const walk = (obj, prefix) => {
        for (const [k, v] of Object.entries(obj)) {
          const path = prefix ? `${prefix}.${k}` : k;
          keys.push(path);
          if (v && typeof v === "object" && !Array.isArray(v)) {
            walk(v, path);
          }
        }
      };
      walk(parsed, "");
      return keys;
    } catch {
      return [];
    }
  }, [jsonText]);

  // Variable → JSON key mapping state
  const [varMapping, setVarMapping] = useState({});

  // Notify parent of available keys for autocomplete
  useEffect(() => {
    if (!onColumnsLoaded) return;
    const cols = jsonKeys.map((k) => ({
      id: k,
      name: k,
      dataType: k.includes(".") ? "json_path" : "text",
    }));
    onColumnsLoaded(cols, {});
  }, [jsonKeys.join(",")]); // eslint-disable-line react-hooks/exhaustive-deps

  // Auto-map variables to JSON keys when names match
  useEffect(() => {
    if (!jsonKeys.length || !variables.length) return;
    setVarMapping((prev) => {
      const next = { ...prev };
      let changed = false;
      variables.forEach((v) => {
        if (next[v]) return;
        const exact = jsonKeys.find((k) => k === v);
        const ci =
          !exact && jsonKeys.find((k) => k.toLowerCase() === v.toLowerCase());
        // Also check if variable matches a nested path's last segment
        const suffix =
          !exact &&
          !ci &&
          jsonKeys.find((k) => {
            const last = k.split(".").pop();
            return last === v || last?.toLowerCase() === v.toLowerCase();
          });
        const match = exact || ci || suffix;
        if (match) {
          next[v] = match;
          changed = true;
        }
      });
      return changed ? next : prev;
    });
  }, [variables, jsonKeys]);

  // Sync the scaffold with the variables without clobbering what the user is typing.
  const prevVarsRef = useRef(null);
  useEffect(() => {
    const prev = prevVarsRef.current;
    const varsChanged =
      prev === null ||
      prev.length !== variables.length ||
      !prev.every((v, i) => v === variables[i]);

    // Only reconcile when the variable set changes. On any other re-render
    // (every keystroke, since jsonText is a dep) leave the user's text alone.
    if (!varsChanged) return;

    let current;
    try {
      current = JSON.parse(jsonText || "{}");
    } catch {
      return; // invalid / mid-edit — leave the user's text alone
    }
    if (
      typeof current !== "object" ||
      current === null ||
      Array.isArray(current)
    ) {
      return;
    }

    const varSet = new Set(variables);
    const prevSet = new Set(prev || []);
    const updated = { ...current };
    let changed = false;

    // Drop a removed variable's empty field only — never a user's key.
    for (const k of Object.keys(updated)) {
      if (
        !varSet.has(k) &&
        prevSet.has(k) &&
        (updated[k] === "" || updated[k] === null || updated[k] === undefined)
      ) {
        delete updated[k];
        changed = true;
      }
    }

    // Add any missing variable field.
    variables.forEach((v) => {
      if (!(v in updated)) {
        updated[v] = inputValues[v] || "";
        changed = true;
      }
    });

    prevVarsRef.current = variables;

    if (changed) {
      setJsonText(
        Object.keys(updated).length > 0
          ? JSON.stringify(updated, null, 2)
          : "{\n}",
      );
      setJsonError(null);
    }
  }, [variables, jsonText]); // eslint-disable-line react-hooks/exhaustive-deps

  // Report JSON validity to parent whenever jsonError changes.
  useEffect(() => {
    onJsonValidChange?.(!jsonError);
  }, [jsonError, onJsonValidChange]);

  // Parse JSON and update individual input values
  const handleJsonChange = useCallback(
    (text) => {
      setJsonText(text);
      try {
        const parsed = JSON.parse(text);
        if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
          setJsonError("JSON must be an object");
          return;
        }
        setJsonError(null);
        Object.entries(parsed).forEach(([k, v]) => {
          const val =
            typeof v === "object" ? JSON.stringify(v) : String(v ?? "");
          onInputChange(k, val);
        });
        // Resolve each variable from its source — a direct key, or the
        // key it's bound to in the mapping panel. Clear only when it has
        // no source, so a deleted key's stale value isn't silently
        // submitted while a mapped binding is left intact.
        variables.forEach((v) => {
          if (v in parsed) return;
          const mapped = varMapping[v];
          const val = mapped
            ? mapped.split(".").reduce((obj, k) => obj?.[k], parsed)
            : undefined;
          onInputChange(
            v,
            val === undefined
              ? ""
              : typeof val === "object"
                ? JSON.stringify(val)
                : String(val ?? ""),
          );
        });
      } catch {
        setJsonError("Invalid JSON");
      }
    },
    [onInputChange, variables, varMapping],
  );

  // Call AI
  const callAI = useCallback(
    async (userPrompt) => {
      const varList = variables.join(", ");
      const currentData =
        jsonText && jsonText.trim() !== "{}" ? jsonText : null;

      // Context so the model knows the test data is for THIS evaluation.
      const evalContext = [
        "The test data you generate will be used to run the following evaluation.",
        evalName ? `Evaluation name: ${evalName}` : "",
        instructions
          ? `Evaluation instruction:\n${instructions.slice(0, 4000)}`
          : "",
      ]
        .filter(Boolean)
        .join("\n\n");

      const task = currentData
        ? `Current test data JSON:\n${currentData}\n\nUser wants to: ${userPrompt}\n\nGenerate updated JSON with keys: ${varList}.`
        : `User request: ${userPrompt}\n\nGenerate JSON with keys: ${varList}.`;

      const description = `${evalContext}\n\n${task}`;

      const { data } = await axios.post(endpoints.develop.eval.aiEvalWriter, {
        description,
        output_format: "test_data",
      });
      // Backend parses + validates the test_data object for us now.
      const testData = data?.result?.test_data;
      return testData && typeof testData === "object" ? testData : null;
    },
    [variables, jsonText, instructions, evalName],
  );

  // Submit prompt
  const handleSubmit = useCallback(
    async (prompt) => {
      if (!prompt?.trim()) return;
      setAiLoading(true);
      if (originalJson === null) setOriginalJson(jsonText);

      try {
        const result = await callAI(prompt.trim());
        if (result) {
          const formatted = JSON.stringify(result, null, 2);
          handleJsonChange(formatted);
          setHasResult(true);
          setAiPrompt(prompt.trim());
          setTimeout(() => followUpRef.current?.focus(), 100);
        }
      } catch (err) {
        logger.error("Test data generation failed", err);
        enqueueSnackbar("Couldn't generate test data. Please try again.", {
          variant: "error",
        });
      } finally {
        setAiLoading(false);
      }
    },
    [jsonText, originalJson, callAI, handleJsonChange, enqueueSnackbar],
  );

  const handleAccept = useCallback(() => {
    setAiOpen(false);
    setHasResult(false);
    setOriginalJson(null);
    setAiPrompt("");
  }, []);

  const handleReject = useCallback(() => {
    if (originalJson !== null) handleJsonChange(originalJson);
    setHasResult(false);
    setOriginalJson(null);
    setAiPrompt("");
  }, [originalJson, handleJsonChange]);

  const handleClose = useCallback(() => {
    if (hasResult && originalJson !== null) handleJsonChange(originalJson);
    setAiOpen(false);
    setHasResult(false);
    setOriginalJson(null);
    setAiPrompt("");
  }, [hasResult, originalJson, handleJsonChange]);

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
      <Typography variant="body2" fontWeight={600}>
        Test Data
      </Typography>

      <Box sx={{ position: "relative" }}>
        {/* ── AI bar (same as InstructionEditor) ── */}
        {aiOpen && (
          <Box
            sx={{
              position: "absolute",
              top: 0,
              left: 0,
              right: 0,
              zIndex: 10,
              borderBottom: "1px solid",
              borderColor: "divider",
              backgroundColor: "background.aiSurface",
              borderRadius: "8px 8px 0 0",
            }}
          >
            <Box sx={{ display: "flex", alignItems: "center", px: 1.5, pt: 1 }}>
              {aiLoading ? (
                <Box
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    gap: 1,
                    flex: 1,
                  }}
                >
                  <CircularProgress size={14} />
                  <Typography
                    variant="body2"
                    color="text.secondary"
                    sx={{ fontSize: "11px" }}
                  >
                    Generating...
                  </Typography>
                </Box>
              ) : !hasResult ? (
                <Box
                  component="input"
                  autoFocus
                  placeholder="Describe the test data you need - e.g. 'generate a failing case'"
                  value={aiPrompt}
                  onChange={(e) => setAiPrompt(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") {
                      e.preventDefault();
                      handleSubmit(aiPrompt);
                    }
                    if (e.key === "Escape") handleClose();
                  }}
                  sx={{
                    flex: 1,
                    border: "none",
                    outline: "none",
                    fontSize: "11px",
                    backgroundColor: "transparent",
                    color: "text.primary",
                    "&::placeholder": { color: "text.disabled" },
                  }}
                />
              ) : (
                <Typography
                  variant="body2"
                  sx={{
                    flex: 1,
                    fontSize: "11px",
                    color: "text.secondary",
                    fontStyle: "italic",
                  }}
                >
                  {aiPrompt}
                </Typography>
              )}
              <Box
                sx={{
                  display: "flex",
                  alignItems: "center",
                  gap: 0.5,
                  ml: 1,
                  flexShrink: 0,
                }}
              >
                {hasResult && (
                  <>
                    <Button
                      size="small"
                      onClick={handleReject}
                      sx={{ color: "text.secondary" }}
                    >
                      Reject
                    </Button>
                    <Button
                      size="small"
                      variant="outlined"
                      onClick={handleAccept}
                    >
                      Accept
                    </Button>
                  </>
                )}
                {!hasResult && !aiLoading && (
                  <IconButton
                    size="small"
                    onClick={() => handleSubmit(aiPrompt)}
                    disabled={!aiPrompt.trim()}
                  >
                    <SvgColor
                      src="/assets/icons/navbar/ic_falcon_ai.svg"
                      sx={{
                        width: 14,
                        height: 14,
                        color: aiPrompt.trim()
                          ? "primary.main"
                          : "text.disabled",
                      }}
                    />
                  </IconButton>
                )}
                <IconButton size="small" onClick={handleClose}>
                  <Box
                    sx={{
                      fontSize: "11px",
                      color: "text.disabled",
                      lineHeight: 1,
                    }}
                  >
                    ✕
                  </Box>
                </IconButton>
              </Box>
            </Box>
            {hasResult && (
              <Box sx={{ px: 1.5, pb: 1, pt: 0.5 }}>
                <Box
                  component="input"
                  ref={followUpRef}
                  placeholder="Add a follow-up..."
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && e.target.value.trim()) {
                      e.preventDefault();
                      handleSubmit(e.target.value);
                      e.target.value = "";
                    }
                    if (e.key === "Escape") handleClose();
                  }}
                  sx={{
                    width: "100%",
                    border: "none",
                    outline: "none",
                    fontSize: "11px",
                    backgroundColor: "transparent",
                    color: "text.primary",
                    borderTop: "1px solid",
                    borderColor: "divider",
                    pt: 0.75,
                    "&::placeholder": { color: "text.disabled" },
                  }}
                />
              </Box>
            )}
          </Box>
        )}

        {/* ── Monaco JSON Editor ── */}
        <CodeEditor
          value={jsonText}
          onChange={(val) => handleJsonChange(val || "")}
          language="json"
          height="220px"
          placeholder={`{\n  "${variables[0] || "variable"}": "value"\n}`}
        />

        {/* ── Falcon button overlay (bottom-right) ── */}
        {!aiOpen && (
          <Box sx={{ position: "absolute", bottom: 8, right: 12, zIndex: 5 }}>
            <Tooltip title="Generate test data with AI" arrow>
              <IconButton
                size="small"
                onClick={() => setAiOpen(true)}
                sx={{
                  backgroundColor: "background.paper",
                  border: "1px solid",
                  borderColor: "divider",
                  "&:hover": {
                    backgroundColor: "status.discovery.bg",
                  },
                }}
              >
                <SvgColor
                  src="/assets/icons/navbar/ic_falcon_ai.svg"
                  sx={{ width: 16, height: 16, color: "primary.main" }}
                />
              </IconButton>
            </Tooltip>
          </Box>
        )}
      </Box>

      {jsonError && (
        <Typography
          variant="caption"
          color="status.danger.fg"
          sx={{ fontSize: "11px" }}
        >
          {jsonError}
        </Typography>
      )}

      {/* Variable mapping with dropdowns - same UI as DatasetTestMode */}
      {variables.length > 0 && (
        <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
          {variables.map((variable) => (
            <Box
              key={variable}
              sx={{ display: "flex", alignItems: "center", gap: 1 }}
            >
              <Box
                sx={{
                  display: "flex",
                  alignItems: "center",
                  gap: 0.75,
                  px: 1.5,
                  py: 0.5,
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: "6px",
                  minWidth: 120,
                }}
              >
                <Box
                  sx={{
                    fontSize: "11px",
                    color: "text.secondary",
                    fontFamily: "monospace",
                  }}
                >
                  {"{}"}
                </Box>
                <Typography variant="caption" fontWeight={500}>
                  {variable}
                </Typography>
              </Box>
              <Box sx={{ fontSize: "11px", color: "text.disabled" }}>→</Box>
              <Select
                size="small"
                displayEmpty
                value={varMapping[variable] || ""}
                onChange={(e) => {
                  const selected = e.target.value;
                  setVarMapping((prev) => ({ ...prev, [variable]: selected }));
                  try {
                    const parsed = JSON.parse(jsonText);
                    const val = selected
                      .split(".")
                      .reduce((obj, k) => obj?.[k], parsed);
                    onInputChange(
                      variable,
                      typeof val === "object"
                        ? JSON.stringify(val)
                        : String(val ?? ""),
                    );
                  } catch {
                    /* ignore */
                  }
                }}
                sx={{ flex: 1, fontSize: "11px", height: 30 }}
              >
                <MenuItem value="" disabled>
                  Select column
                </MenuItem>
                {jsonKeys.map((k, i) => (
                  <MenuItem
                    key={`${k}-${i}`}
                    value={k}
                    sx={{
                      fontFamily: "monospace",
                      pl: k.includes(".")
                        ? `${12 + (k.split(".").length - 1) * 12}px`
                        : undefined,
                    }}
                  >
                    {k}
                  </MenuItem>
                ))}
              </Select>
            </Box>
          ))}
        </Box>
      )}
    </Box>
  );
};

CustomJsonInput.propTypes = {
  variables: PropTypes.array.isRequired,
  inputValues: PropTypes.object.isRequired,
  onInputChange: PropTypes.func.isRequired,
  instructions: PropTypes.string,
  evalName: PropTypes.string,
  onColumnsLoaded: PropTypes.func,
  onJsonErrorChange: PropTypes.func,
  onJsonValidChange: PropTypes.func,
};

const TestPlayground = React.forwardRef(
  (
    {
      templateId,
      instructions = "",
      evalName = "",
      evalType,
      // The evaluator the template runs (config.eval_type_id), if known.
      evalTypeId = null,
      model = "turing_large",
      requiredKeys = NO_REQUIRED_KEYS,
      showVersions,
      onTestResult: reportTestResult,
      onColumnsLoaded,
      onVersionSelect,
      onSourceTabChange,
      onClearResult,
      errorLocalizerEnabled = false,
      isComposite = false,
      compositeAdhocConfig = null,
      templateFormat = "mustache",
      functionParamsSchema = null,
      configParamsDesc = null,
      codeParams: controlledCodeParams = null,
      runConfig,
      onCodeParamsChange,
      code = "",
      codeLanguage = "python",
      isSystemEval = false,
      onReadyChange,
      useWorkingCopy = false,
      // The page's form has changes not saved yet: setting a version as
      // default would load it over them.
      unsavedChanges = false,
      unsavedDefinition = null,
      // Saved test inputs of the viewed version ({ key, tracing, dataset }
      // from resolveTestMappingSeed). A new key re-seeds the Tracing and
      // Dataset tabs; the page bumps it only when the user loads a version.
      testMappingSeed = null,
    },
    ref,
  ) => {
    const onTestResult = useCallback(
      (success, testResult) => {
        const refusal = success ? compositeWithoutResult(testResult) : null;
        reportTestResult?.(success && !refusal, refusal || testResult);
      },
      [reportTestResult],
    );
    const [searchParams, setSearchParams] = useSearchParams();
    const initialDatasetPreview = readDatasetPreviewParams(searchParams);
    const [activeMainTab, setActiveMainTab] = useState("test"); // "test" or "versions"
    const [activeTab, setActiveTab] = useState(() =>
      initialDatasetPreview.isDatasetSource ? "Dataset" : "Custom",
    );
    const [urlDatasetId, setUrlDatasetId] = useState(
      () => initialDatasetPreview.datasetId,
    );
    const [urlDatasetName, setUrlDatasetName] = useState(
      () => initialDatasetPreview.datasetName,
    );
    const [restoredDatasetResult, setRestoredDatasetResult] = useState(() =>
      initialDatasetPreview.datasetId
        ? loadDatasetPreviewSnapshot(
            templateId,
            initialDatasetPreview.datasetId,
          )?.result ?? null
        : null,
    );
    const [datasetResultLive, setDatasetResultLive] = useState(false);
    const { data: versionsData } = useEvalVersions(templateId);
    const setDefaultVersion = useSetDefaultVersion(templateId);
    const { enqueueSnackbar } = useSnackbar();
    const [isRunning, setIsRunning] = useState(false);
    const [result, setResult] = useState(null);
    const [error, setError] = useState(null);
    const {
      exhaustionError,
      handleError: handleCreditError,
      handleUpgradeClick,
      handleDismiss: dismissCreditBanner,
    } = useCreditExhaustion({ feature: "eval_playground" });
    const datasetTestRef = useRef(null);
    const tracingTestRef = useRef(null);
    const simulationTestRef = useRef(null);

    // Latest Tracing/Dataset inputs reported by each tab for the current
    // seed. Only one tab is mounted at a time, and Save Version reads these
    // after the tab may have unmounted.
    const testSeedKey = testMappingSeed?.key ?? "live";
    const liveTestMappingRef = useRef({ seedKey: testSeedKey });
    const reportTestMapping = useCallback(
      (tab, state) => {
        if (liveTestMappingRef.current.seedKey !== testSeedKey) {
          liveTestMappingRef.current = { seedKey: testSeedKey };
        }
        liveTestMappingRef.current[tab] = state;
      },
      [testSeedKey],
    );
    const handleTracingMappingChange = useCallback(
      (state) => reportTestMapping("tracing", state),
      [reportTestMapping],
    );
    const handleDatasetMappingChange = useCallback(
      (state) => reportTestMapping("dataset", state),
      [reportTestMapping],
    );
    const { state: errorLocalizerState, start: startErrorLocalizerPoll } =
      useErrorLocalizerPoll();

    const { role } = useAuthContext();
    const canEditEvals = Boolean(
      RolePermission.EVALS[PERMISSIONS.EDIT_CREATE_DELETE_EVALS]?.[role],
    );

    // Version hover menu state
    const [versionMenuAnchor, setVersionMenuAnchor] = useState(null);
    const [hoveredVersionId, setHoveredVersionId] = useState(null);
    const [menuVersion, setMenuVersion] = useState(null);
    const [selectedVersionId, setSelectedVersionId] = useState(null);
    // Sync URL changes (Browser Back / Forward / deep link navigation) into
    // Dataset preview selection and cached result state.
    const previewParamsKey = `${searchParams.get(PREVIEW_SOURCE_PARAM) || ""}|${
      searchParams.get(PREVIEW_DATASET_ID_PARAM) || ""
    }|${searchParams.get(PREVIEW_DATASET_NAME_PARAM) || ""}`;
    useEffect(() => {
      const parsed = readDatasetPreviewParams(searchParams);
      if (parsed.isDatasetSource) {
        setActiveTab("Dataset");
        setUrlDatasetId(parsed.datasetId);
        setUrlDatasetName(parsed.datasetName);
        if (parsed.datasetId) {
          const snap = loadDatasetPreviewSnapshot(templateId, parsed.datasetId);
          setRestoredDatasetResult(snap?.result ?? null);
          if (snap?.datasetName && !parsed.datasetName) {
            setUrlDatasetName(snap.datasetName);
          }
          setDatasetResultLive(false);
        }
      }
    }, [previewParamsKey, templateId]); // eslint-disable-line react-hooks/exhaustive-deps

    const handleDatasetSelect = useCallback(
      (selection) => {
        const nextId = (selection?.id || "").trim();
        const nextName = (selection?.name || "").trim();
        setUrlDatasetId(nextId);
        setUrlDatasetName(nextName);
        if (nextId) {
          const snap = loadDatasetPreviewSnapshot(templateId, nextId);
          setRestoredDatasetResult(snap?.result ?? null);
          if (snap?.datasetName && !nextName) {
            setUrlDatasetName(snap.datasetName);
          }
          setDatasetResultLive(false);
        } else {
          setRestoredDatasetResult(null);
          setDatasetResultLive(false);
        }
        setSearchParams(
          (prev) => {
            const next = new URLSearchParams(prev);
            next.set(PREVIEW_SOURCE_PARAM, "dataset");
            if (nextId) {
              next.set(PREVIEW_DATASET_ID_PARAM, nextId);
              if (nextName) {
                next.set(PREVIEW_DATASET_NAME_PARAM, nextName);
              } else {
                next.delete(PREVIEW_DATASET_NAME_PARAM);
              }
            } else {
              next.delete(PREVIEW_DATASET_ID_PARAM);
              next.delete(PREVIEW_DATASET_NAME_PARAM);
            }
            return next;
          },
          { replace: true },
        );
      },
      [templateId, setSearchParams],
    );

    const handleDatasetTestResult = useCallback(
      (success, nextResult) => {
        if (success && nextResult && typeof nextResult === "object") {
          setDatasetResultLive(true);
          setRestoredDatasetResult(nextResult);
          const activeDatasetId =
            urlDatasetId || datasetTestRef.current?.selectedDatasetId || "";
          const activeDatasetName =
            urlDatasetName || datasetTestRef.current?.selectedDatasetName || "";
          if (activeDatasetId && !compositeWithoutResult(nextResult)) {
            saveDatasetPreviewSnapshot(templateId, activeDatasetId, {
              datasetName: activeDatasetName,
              result: nextResult,
            });
          }
        }
        onTestResult?.(success, nextResult);
      },
      [onTestResult, templateId, urlDatasetId, urlDatasetName],
    );

    const handleResetRestoredDataset = useCallback(() => {
      if (urlDatasetId) {
        clearDatasetPreviewSnapshot(templateId, urlDatasetId);
      }
      setUrlDatasetId("");
      setUrlDatasetName("");
      setRestoredDatasetResult(null);
      setDatasetResultLive(false);
      setSearchParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          next.delete(PREVIEW_DATASET_ID_PARAM);
          next.delete(PREVIEW_DATASET_NAME_PARAM);
          return next;
        },
        { replace: true },
      );
      onClearResult?.();
    }, [templateId, urlDatasetId, setSearchParams, onClearResult]);

    const urlVersionParam = searchParams.get("v");
    useEffect(() => {
      const list = versionsData?.versions || [];
      if (!list.length) return;
      if (urlVersionParam) {
        const match = list.find(
          (ver) => String(ver.version_number) === String(urlVersionParam),
        );
        if (match && match.id !== selectedVersionId) {
          setSelectedVersionId(match.id);
        }
      } else if (selectedVersionId) {
        setSelectedVersionId(null);
      }
    }, [urlVersionParam, versionsData]);
    const handleVersionMenuOpen = useCallback((e, version) => {
      e.stopPropagation();
      setVersionMenuAnchor(e.currentTarget);
      setMenuVersion(version);
    }, []);

    const handleVersionMenuClose = useCallback(() => {
      setVersionMenuAnchor(null);
      setMenuVersion(null);
    }, []);

    // Keep refs to mount/template/dirty/in-flight state for async continuations.
    const mountedRef = useRef(true);
    useEffect(() => {
      mountedRef.current = true;
      return () => {
        mountedRef.current = false;
      };
    }, []);
    const templateIdRef = useRef(templateId);
    templateIdRef.current = templateId;
    const settingDefaultRef = useRef(false);
    const versionActionSeqRef = useRef(0);

    // Set as Default loads the version into the form, so it waits for unsaved
    // changes to be saved or discarded.
    const setDefaultBlocked = unsavedChanges;
    const setDefaultPending = Boolean(setDefaultVersion.isPending);
    // Read again when the answer comes: an edit made meanwhile is kept.
    const unsavedChangesRef = useRef(unsavedChanges);
    unsavedChangesRef.current = unsavedChanges;

    const handleSetDefault = useCallback(async () => {
      const target = menuVersion;
      if (
        !target ||
        setDefaultBlocked ||
        setDefaultPending ||
        settingDefaultRef.current
      ) {
        return;
      }
      const requestTemplateId = templateIdRef.current;
      const actionSeq = ++versionActionSeqRef.current;
      settingDefaultRef.current = true;
      handleVersionMenuClose();
      try {
        await setDefaultVersion.mutateAsync({
          templateId: requestTemplateId,
          versionId: target.id,
        });
        enqueueSnackbar(`V${target.version_number} set as default`, {
          variant: "success",
        });
        if (
          mountedRef.current &&
          templateIdRef.current === requestTemplateId &&
          versionActionSeqRef.current === actionSeq &&
          !unsavedChangesRef.current &&
          onVersionSelect
        ) {
          setSelectedVersionId(target.id);
          onVersionSelect({
            ...target,
            is_default: true,
            isDefault: true,
            activated: true,
          });
        }
      } catch (error) {
        enqueueSnackbar(
          getSafeActionErrorMessage(error, "Failed to set default version"),
          { variant: "error" },
        );
      } finally {
        settingDefaultRef.current = false;
      }
    }, [
      menuVersion,
      setDefaultVersion,
      enqueueSnackbar,
      handleVersionMenuClose,
      setDefaultBlocked,
      setDefaultPending,
      onVersionSelect,
    ]);

    const handleRestore = useCallback(() => {
      if (!menuVersion) return;
      versionActionSeqRef.current += 1;
      setSelectedVersionId(menuVersion.id);
      onVersionSelect?.(menuVersion);
      enqueueSnackbar(
        `Loaded V${menuVersion.version_number} config - edit and save to create a new version`,
        { variant: "info" },
      );
      handleVersionMenuClose();
    }, [menuVersion, onVersionSelect, enqueueSnackbar, handleVersionMenuClose]);

    const handleVersionClick = useCallback(
      (version) => {
        versionActionSeqRef.current += 1;
        const isAlreadySelected = selectedVersionId === version.id;
        if (isAlreadySelected) {
          setSelectedVersionId(null);
          onVersionSelect?.(null); // deselect - go back to current config
        } else {
          setSelectedVersionId(version.id);
          onVersionSelect?.(version);
        }
      },
      [selectedVersionId, onVersionSelect],
    );

    // Extract variables from instructions
    const variables = React.useMemo(() => {
      // Composite templates have no instructions of their own; the
      // parent (EvalDetailPage / EvalPicker) has already unioned the
      // children's required_keys into `requiredKeys`. Use that list
      // directly so each child's variable gets an input field here.
      if (isComposite) {
        return Array.isArray(requiredKeys) ? [...new Set(requiredKeys)] : [];
      }

      // For code evals: system evals always have the canonical signature
      // `evaluate(input, output, expected, context, **kwargs)` and store
      // the real keys in YAML required_keys - use those directly.
      // User-authored code is live-parsed so newly typed kwargs surface
      // as mapping rows. Standard trio is the last-resort fallback.
      let codeStdVars = [];
      if (evalType === "code") {
        if (isSystemEval) {
          codeStdVars =
            Array.isArray(requiredKeys) && requiredKeys.length > 0
              ? requiredKeys
              : ["input", "output", "expected"];
        } else {
          const liveParams = extractCodeEvaluateParams(code, codeLanguage);
          codeStdVars =
            liveParams.length > 0
              ? liveParams
              : ["input", "output", "expected"];
        }
      }

      if (!instructions && evalType !== "code") return [...codeStdVars];

      let vars;
      if (templateFormat === "jinja") {
        vars = extractJinjaVariables(instructions || "");
      } else {
        const matches =
          (instructions || "").match(/\{\{\s*([^{}]+?)\s*\}\}/g) || [];
        vars = matches.map((m) => m.replace(/\{\{|\}\}/g, "").trim());
      }
      return [...new Set([...codeStdVars, ...vars])];
    }, [
      instructions,
      evalType,
      requiredKeys,
      isComposite,
      templateFormat,
      code,
      codeLanguage,
      isSystemEval,
    ]);

    // The viewed version's saved mapping, limited to the variables the
    // editor declares now: the variable set can differ between versions.
    const seededTracingMapping = React.useMemo(
      () =>
        reconcileMappingToVariables(
          testMappingSeed?.tracing?.mapping,
          variables,
        ),
      [testMappingSeed, variables],
    );
    const seededDatasetMapping = React.useMemo(
      () =>
        reconcileMappingToVariables(
          testMappingSeed?.dataset?.mapping,
          variables,
        ),
      [testMappingSeed, variables],
    );

    // Custom input values
    const [inputValues, setInputValues] = useState({});
    const inputValuesRef = useRef(inputValues);
    useEffect(() => {
      inputValuesRef.current = inputValues;
    }, [inputValues]);

    const handleInputChange = useCallback((variable, value) => {
      setInputValues((prev) => ({ ...prev, [variable]: value }));
    }, []);

    // Schema-defined params for code evals (from function_params_schema)
    const [internalCodeParams, setInternalCodeParams] = useState({});
    const codeParams =
      controlledCodeParams && typeof controlledCodeParams === "object"
        ? controlledCodeParams
        : internalCodeParams;
    const codeParamsRef = useRef(codeParams);
    useEffect(() => {
      codeParamsRef.current = codeParams;
    }, [codeParams]);

    const handleCodeParamChange = useCallback(
      (key, value) => {
        const next = { ...codeParamsRef.current, [key]: value };
        setInternalCodeParams(next);
        onCodeParamsChange?.(next);
      },
      [onCodeParamsChange],
    );

    const visibleFunctionParamEntries = React.useMemo(() => {
      if (!functionParamsSchema) return [];
      const variableSet = new Set(Array.isArray(variables) ? variables : []);
      return canonicalEntries(functionParamsSchema).filter(
        ([key]) => !variableSet.has(key),
      );
    }, [functionParamsSchema, variables]);

    // Per-tab readiness - Custom allows running when its JSON input parses
    // cleanly; Dataset/Tracing/Simulation report up via their own onReadyChange
    // callbacks because they require a row / dataset selection.
    const [customJsonError, setCustomJsonError] = useState(null);
    const customJsonErrorRef = useRef(null);
    useEffect(() => {
      customJsonErrorRef.current = customJsonError;
    }, [customJsonError]);

    const [tabReady, setTabReady] = useState({
      Custom: true,
      Dataset: false,
      Tracing: false,
      Simulation: false,
    });

    const handleCustomJsonErrorChange = useCallback((err) => {
      const nextErr = err || null;
      setCustomJsonError(nextErr);
      setTabReady((prev) => {
        const nextReady = !nextErr;
        return prev.Custom === nextReady ? prev : { ...prev, Custom: nextReady };
      });
    }, []);

    const handleDatasetReady = useCallback(
      (isReady, mapping) => {
        setTabReady((prev) =>
          prev.Dataset === !!isReady ? prev : { ...prev, Dataset: !!isReady },
        );
        onReadyChange?.(!!isReady, mapping);
      },
      [onReadyChange],
    );
    const handleTracingReady = useCallback(
      (isReady, mapping) => {
        setTabReady((prev) =>
          prev.Tracing === !!isReady ? prev : { ...prev, Tracing: !!isReady },
        );
        onReadyChange?.(!!isReady, mapping);
      },
      [onReadyChange],
    );
    const handleSimulationReady = useCallback(
      (isReady, mapping) => {
        setTabReady((prev) =>
          prev.Simulation === !!isReady
            ? prev
            : { ...prev, Simulation: !!isReady },
        );
        onReadyChange?.(!!isReady, mapping);
      },
      [onReadyChange],
    );
    useEffect(() => {
      if (!onReadyChange) return;
      onReadyChange(!!tabReady[activeTab]);
    }, [activeTab, tabReady, onReadyChange]);

    const executeComposite = useExecuteCompositeEval();
    const executeCompositeAdhoc = useExecuteCompositeEvalAdhoc();

    const handleRunTest = useCallback(async () => {
      if (activeTab === "Custom" && (customJsonErrorRef.current || !tabReady.Custom)) {
        const invalidMsg =
          "Fix invalid JSON input before running the evaluation.";
        setError(invalidMsg);
        onTestResult?.(false, invalidMsg);
        return;
      }
      const tid = templateIdRef.current;
      // Adhoc composite (eval create page) doesn't need a saved templateId.
      if (!tid && !compositeAdhocConfig) {
        onTestResult?.(false, "No template ID - save the eval first");
        return;
      }

      setIsRunning(true);
      setResult(null);
      setError(null);

      try {
        const mapping = {};
        const currentInputs = inputValuesRef.current;

        // Composite evals use a dedicated execute endpoint that runs every
        // child and optionally aggregates their scores.
        // Composite parent templates have no declared required_keys - child
        // evals each declare their own. Pass every key the user typed in the
        // JSON input so the execute endpoint can route them to children.
        if (isComposite) {
          Object.entries(currentInputs).forEach(([k, v]) => {
            mapping[k] = v == null ? "" : String(v);
          });

          const compositeConfig = buildCompositeRuntimeConfig({
            codeParams: evalType === "code" ? codeParamsRef.current : {},
          });

          const compositeResult = compositeAdhocConfig
            ? await executeCompositeAdhoc.mutateAsync({
                ...compositeAdhocConfig,
                mapping,
                config: compositeConfig,
                error_localizer: errorLocalizerEnabled,
                input_data_types: {},
              })
            : await executeComposite.mutateAsync({
                templateId: tid,
                payload: {
                  mapping,
                  config: compositeConfig,
                  error_localizer: errorLocalizerEnabled,
                  input_data_types: {},
                },
              });
          // Normalize composite response into the shape expected by
          // EvalResultDisplay while preserving the full composite payload.
          const adapted = {
            output:
              compositeResult?.aggregation_enabled &&
              compositeResult?.aggregate_score != null
                ? compositeResult.aggregate_score
                : null,
            reason: compositeResult?.summary || "",
            compositeResult,
          };
          setResult(adapted);
          onTestResult?.(true, adapted);
          return;
        }

        // Single eval: mapping from inputValues (strings)
        variables.forEach((v) => {
          mapping[v] = currentInputs[v] || "";
        });

        const params = evalType === "code" ? { ...codeParamsRef.current } : {};

        const { data } = await axios.post(
          endpoints.develop.eval.evalPlayground,
          {
            template_id: tid,
            ...(evalType !== "code" && model ? { model } : {}),
            ...(useWorkingCopy ? { use_working_copy: true } : {}),
            error_localizer: errorLocalizerEnabled,
            config: {
              ...(runConfig ? { run_config: runConfig } : {}),
              mapping,
              ...(evalType === "code" ? { params } : {}),
              ...unsavedDefinitionConfig(unsavedDefinition),
            },
          },
        );

        if (data?.status) {
          setResult(data.result);
          onTestResult?.(true, data.result);
          // Kick off the async error-localization poll when enabled -
          // the eval playground returns before the localizer task
          // finishes, so we poll `/get-eval-logs` and merge the
          // resulting error_details into `result` via the EvalResultDisplay
          // read path below.
          if (errorLocalizerEnabled && data.result?.log_id) {
            startErrorLocalizerPoll(data.result.log_id);
          }
        } else {
          const errMsg = "Evaluation failed. Please retry.";
          setError(errMsg);
          onTestResult?.(false, errMsg);
        }
      } catch (err) {
        // Route credit/usage-limit errors into the dedicated exhaustion
        // banner so users see an upgrade CTA instead of a generic red
        // "failed" box. Fall back to the friendly `result` field that the
        // axios interceptor flattens (backend `usage_limit_response` sets
        // result=reason). `err.response.data.result` is dead - the
        // interceptor rejects with a flat custom error.
        if (handleCreditError(err)) {
          onTestResult?.(false, err?.result || "Usage limit exceeded");
        } else {
          const errMsg = getSafeActionErrorMessage(
            err,
            "Failed to run evaluation. Please retry.",
          );
          setError(errMsg);
          onTestResult?.(false, errMsg);
        }
      } finally {
        setIsRunning(false);
      }
    }, [
      activeTab,
      tabReady.Custom,
      variables,
      evalType,
      model,
      runConfig,
      onTestResult,
      errorLocalizerEnabled,
      startErrorLocalizerPoll,
      isComposite,
      executeComposite,
      compositeAdhocConfig,
      executeCompositeAdhoc,
      handleCreditError,
      useWorkingCopy,
      unsavedDefinition,
    ]);

    // Expose runTest and switchToVersion to parent via ref
    useImperativeHandle(
      ref,
      () => ({
        runTest: (overrideTemplateId) => {
          if (overrideTemplateId) {
            templateIdRef.current = overrideTemplateId;
          }
          const tid = overrideTemplateId || templateIdRef.current;
          if (activeTab === "Dataset" && datasetTestRef.current?.runTest) {
            datasetTestRef.current.runTest(tid);
          } else if (
            activeTab === "Tracing" &&
            tracingTestRef.current?.runTest
          ) {
            tracingTestRef.current.runTest(tid);
          } else if (
            activeTab === "Simulation" &&
            simulationTestRef.current?.runTest
          ) {
            simulationTestRef.current.runTest(tid);
          } else if (activeTab === "Custom") {
            handleRunTest();
          }
        },
        switchToVersion: (versionId) => {
          setActiveMainTab("versions");
          if (versionId) setSelectedVersionId(versionId);
        },
        // The `test_mapping` field for Save Version, or null.
        getTestMapping: () => {
          const live =
            liveTestMappingRef.current.seedKey === testSeedKey
              ? liveTestMappingRef.current
              : {};
          return buildTestMappingPayload(live, testMappingSeed);
        },
        isRunning,
      }),
      [activeTab, handleRunTest, isRunning, testSeedKey, testMappingSeed],
    );

    return (
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          height: "100%",
        }}
      >
        {/* Header - Test Evaluations + Versions (only if saved) */}
        <Box sx={{ display: "flex", gap: 2, mb: 1.5 }}>
          <ButtonBase
            onClick={() => setActiveMainTab("test")}
            sx={{
              display: "flex",
              alignItems: "center",
              gap: 0.75,
              px: 1,
              py: 0.5,
              cursor: "pointer",
              borderBottom:
                activeMainTab === "test"
                  ? "2px solid"
                  : "2px solid transparent",
              borderColor:
                activeMainTab === "test" ? "primary.main" : "transparent",
            }}
          >
            <Iconify
              icon="solar:play-linear"
              width={13}
              sx={{
                color:
                  activeMainTab === "test" ? "primary.main" : "text.secondary",
              }}
            />
            <Typography
              variant="body2"
              sx={{
                fontSize: "11px",
                fontWeight: activeMainTab === "test" ? 500 : 400,
                color:
                  activeMainTab === "test" ? "primary.main" : "text.secondary",
              }}
            >
              Test Evaluation
            </Typography>
          </ButtonBase>
          {(templateId || showVersions) && (
            <ButtonBase
              onClick={() => setActiveMainTab("versions")}
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 0.75,
                px: 1,
                py: 0.5,
                cursor: "pointer",
                borderBottom:
                  activeMainTab === "versions"
                    ? "2px solid"
                    : "2px solid transparent",
                borderColor:
                  activeMainTab === "versions" ? "primary.main" : "transparent",
              }}
            >
              <Iconify
                icon="solar:history-linear"
                width={13}
                sx={{
                  color:
                    activeMainTab === "versions"
                      ? "primary.main"
                      : "text.secondary",
                }}
              />
              <Typography
                variant="body2"
                sx={{
                  fontSize: "11px",
                  fontWeight: activeMainTab === "versions" ? 500 : 400,
                  color:
                    activeMainTab === "versions"
                      ? "primary.main"
                      : "text.secondary",
                }}
              >
                Versions
              </Typography>
            </ButtonBase>
          )}
        </Box>

        {activeMainTab === "test" ? (
          <>
            {/* Source tabs + Map Variables - same row */}
            <Box sx={{ display: "flex", alignItems: "center", mb: 2 }}>
              <SegmentedTabs
                value={activeTab}
                onChange={(_, val) => {
                  setActiveTab(val);
                  setError(null);
                  setResult(null);
                  setInputValues({});
                  setSearchParams(
                    (prev) => {
                      const next = new URLSearchParams(prev);
                      if (val === "Dataset") {
                        next.set(PREVIEW_SOURCE_PARAM, "dataset");
                      } else {
                        setUrlDatasetId("");
                        setUrlDatasetName("");
                        setRestoredDatasetResult(null);
                        setDatasetResultLive(false);
                        next.delete(PREVIEW_SOURCE_PARAM);
                        next.delete(PREVIEW_DATASET_ID_PARAM);
                        next.delete(PREVIEW_DATASET_NAME_PARAM);
                      }
                      return next;
                    },
                    { replace: true },
                  );
                  onSourceTabChange?.();
                }}
                sx={{ width: "fit-content" }}
              >
                {SOURCE_TABS.map((tab) => (
                  <Tab key={tab} value={tab} label={tab} />
                ))}
              </SegmentedTabs>
            </Box>

            {/* Tab content */}
            <Box sx={{ flex: 1, minHeight: 0, overflow: "auto" }}>
              {activeTab === "Custom" && (
                <>
                  <CustomJsonInput
                    variables={variables}
                    inputValues={inputValues}
                    onInputChange={handleInputChange}
                    instructions={instructions}
                    evalName={evalName}
                    onColumnsLoaded={onColumnsLoaded}
                    onJsonErrorChange={handleCustomJsonErrorChange}
                  />

                  {/* Result display */}
                  {result && (
                    <Box sx={{ mt: 2 }}>
                      <EvalResultDisplay
                        result={{
                          ...result,
                          ...(errorLocalizerState.status
                            ? {
                                error_localizer_status:
                                  errorLocalizerState.status,
                              }
                            : {}),
                          ...(errorLocalizerState.message
                            ? {
                                error_localizer_message:
                                  errorLocalizerState.message,
                              }
                            : {}),
                          ...(errorLocalizerState.details
                            ? {
                                error_details:
                                  errorLocalizerState.details.error_analysis ||
                                  errorLocalizerState.details,
                                selected_input_key:
                                  errorLocalizerState.details
                                    .selected_input_key,
                                input_data:
                                  errorLocalizerState.details.input_data,
                                input_types:
                                  errorLocalizerState.details.input_types,
                              }
                            : {}),
                        }}
                      />
                    </Box>
                  )}

                  {/* Credit-limit / upgrade banner - takes precedence over
                      the generic error box so users see a clear CTA. */}
                  {exhaustionError && (
                    <Box sx={{ mt: 1 }}>
                      <CreditExhaustionBanner
                        error={exhaustionError}
                        onUpgrade={handleUpgradeClick}
                        onDismiss={dismissCreditBanner}
                      />
                    </Box>
                  )}

                  {/* Error */}
                  {error && !exhaustionError && (
                    <Box
                      sx={{
                        mt: 1,
                        p: 1.5,
                        borderRadius: "6px",
                        border: "1px solid",
                        borderColor: "status.danger.border",
                        backgroundColor: "status.danger.bg",
                      }}
                    >
                      <Typography variant="caption" color="status.danger.fg">
                        {typeof error === "string"
                          ? error
                          : JSON.stringify(error)}
                      </Typography>
                    </Box>
                  )}
                </>
              )}
              {activeTab === "CustomOLD" && (
                <Box>
                  {/* placeholder to keep JSX structure - not rendered */}

                  {/* Result display */}
                  {result && (
                    <Box
                      sx={{
                        mt: 1,
                        p: 1.5,
                        borderRadius: 1,
                        border: "1px solid",
                        borderColor: "divider",
                        backgroundColor: "background.default",
                      }}
                    >
                      <Typography
                        variant="caption"
                        fontWeight={600}
                        sx={{ mb: 1, display: "block" }}
                      >
                        Result
                      </Typography>
                      {result.output && (
                        <Box sx={{ display: "flex", gap: 1, mb: 1 }}>
                          <Typography variant="caption" color="text.secondary">
                            Score:
                          </Typography>
                          <Chip
                            label={
                              result.output === "Passed"
                                ? "Pass"
                                : result.output
                            }
                            size="small"
                            color={
                              result.output === "Passed"
                                ? "success"
                                : result.output === "Failed"
                                  ? "error"
                                  : "default"
                            }
                          />
                        </Box>
                      )}
                      {result.reason && (
                        <Box>
                          <Typography variant="caption" color="text.secondary">
                            Explanation:
                          </Typography>
                          <Box
                            component="pre"
                            sx={{
                              mt: 0.5,
                              m: 0,
                              p: 1.5,
                              fontFamily: "monospace",
                              fontSize: "11px",
                              lineHeight: 1.5,
                              whiteSpace: "pre-wrap",
                              overflowWrap: "anywhere",
                              color: "text.primary",
                              borderRadius: "6px",
                              border: "1px solid",
                              borderColor: "divider",
                              backgroundColor: "background.neutral",
                            }}
                          >
                            {typeof result.reason === "string"
                              ? result.reason
                              : JSON.stringify(result.reason, null, 2)}
                          </Box>
                        </Box>
                      )}
                    </Box>
                  )}

                  {error && (
                    <Box
                      sx={{
                        mt: 1,
                        p: 1.5,
                        borderRadius: 1,
                        border: "1px solid",
                        borderColor: "status.danger.border",
                        backgroundColor: "status.danger.bg",
                      }}
                    >
                      <Typography variant="caption" color="status.danger.fg">
                        {typeof error === "string"
                          ? error
                          : JSON.stringify(error)}
                      </Typography>
                    </Box>
                  )}
                </Box>
              )}

              {activeTab === "Dataset" && (
                <Box sx={{ display: "flex", flexDirection: "column", gap: 1.25 }}>
                  {urlDatasetId && (
                    <Box
                      data-testid="dataset-preview-restored-bar"
                      sx={{
                        display: "flex",
                        alignItems: "center",
                        justifyContent: "space-between",
                        gap: 1,
                        px: 1.25,
                        py: 0.75,
                        borderRadius: 1,
                        border: "1px solid",
                        borderColor: "divider",
                        bgcolor: "background.neutral",
                      }}
                    >
                      <Typography variant="caption" color="text.secondary">
                        Dataset:{" "}
                        <Box
                          component="strong"
                          sx={{ color: "text.primary", fontWeight: 600 }}
                        >
                          {urlDatasetName || urlDatasetId}
                        </Box>
                      </Typography>
                      <Button
                        size="small"
                        variant="text"
                        data-testid="dataset-preview-change-dataset"
                        onClick={handleResetRestoredDataset}
                        sx={{ minWidth: 0, py: 0 }}
                      >
                        Change dataset
                      </Button>
                    </Box>
                  )}
                  <DatasetTestMode
                    key={`${urlDatasetId || "picker"}:${testSeedKey}`}
                    ref={datasetTestRef}
                    templateId={templateId}
                    evalType={evalType}
                    initialDatasetId={urlDatasetId || undefined}
                    onDatasetSelect={handleDatasetSelect}
                    model={evalType === "code" ? "" : model}
                    variables={variables}
                    codeParams={codeParams}
                    runConfig={runConfig}
                    onTestResult={handleDatasetTestResult}
                    onColumnsLoaded={onColumnsLoaded}
                    onClearResult={onClearResult}
                    errorLocalizerEnabled={errorLocalizerEnabled}
                    onReadyChange={handleDatasetReady}
                    isComposite={isComposite}
                    isSystemEval={isSystemEval}
                    compositeAdhocConfig={compositeAdhocConfig}
                    useWorkingCopy={useWorkingCopy}
                    unsavedDefinition={unsavedDefinition}
                    preferredMapping={seededDatasetMapping}
                    onTestMappingChange={handleDatasetMappingChange}
                  />
                  {urlDatasetId && !datasetResultLive && restoredDatasetResult && (
                    <Box
                      data-testid="dataset-preview-restored-result"
                      sx={{ display: "flex", flexDirection: "column", gap: 0.75 }}
                    >
                      <Typography variant="caption" color="text.secondary">
                        Restored preview result
                      </Typography>
                      <EvalResultDisplay result={restoredDatasetResult} />
                    </Box>
                  )}
                  {urlDatasetId && !datasetResultLive && !restoredDatasetResult && (
                    <Typography
                      variant="caption"
                      color="text.secondary"
                      data-testid="dataset-preview-recoverable-notice"
                    >
                      Dataset selection restored from URL. Run preview to
                      generate a fresh result.
                    </Typography>
                  )}
                </Box>
              )}

              {activeTab === "Tracing" && (
                <TracingTestMode
                  key={`tracing:${testSeedKey}`}
                  ref={tracingTestRef}
                  templateId={templateId}
                  model={evalType === "code" ? "" : model}
                  variables={variables}
                  codeParams={codeParams}
                  runConfig={runConfig}
                  onTestResult={onTestResult}
                  onColumnsLoaded={onColumnsLoaded}
                  onClearResult={onClearResult}
                  errorLocalizerEnabled={errorLocalizerEnabled}
                  onReadyChange={handleTracingReady}
                  isComposite={isComposite}
                  compositeAdhocConfig={compositeAdhocConfig}
                  useWorkingCopy={useWorkingCopy}
                  unsavedDefinition={unsavedDefinition}
                  evalType={evalType}
                  evalTypeId={evalTypeId}
                  hostsFilter
                  initialMapping={seededTracingMapping}
                  seedProjectId={testMappingSeed?.tracing?.projectId || null}
                  seedRowType={testMappingSeed?.tracing?.rowType || null}
                  onTestMappingChange={handleTracingMappingChange}
                />
              )}

              {activeTab === "Simulation" && (
                <SimulationTestMode
                  ref={simulationTestRef}
                  templateId={templateId}
                  model={evalType === "code" ? "" : model}
                  variables={variables}
                  codeParams={codeParams}
                  runConfig={runConfig}
                  onTestResult={onTestResult}
                  onColumnsLoaded={onColumnsLoaded}
                  onClearResult={onClearResult}
                  errorLocalizerEnabled={errorLocalizerEnabled}
                  onReadyChange={handleSimulationReady}
                  isComposite={isComposite}
                  compositeAdhocConfig={compositeAdhocConfig}
                  useWorkingCopy={useWorkingCopy}
                  unsavedDefinition={unsavedDefinition}
                />
              )}

              {/* Code eval params - visible on all source tabs */}
              {evalType === "code" &&
                visibleFunctionParamEntries.length > 0 && (
                  <Box sx={{ mt: 2 }}>
                    <Typography variant="body2" fontWeight={600} sx={{ mb: 1 }}>
                      Parameters
                    </Typography>
                    {visibleFunctionParamEntries.map(([key, schema]) => {
                      const desc =
                        configParamsDesc?.[key] || schema?.description || "";
                      const { options, helper } = parseParamOptions(desc);

                      // Params that declare a fixed option set (e.g. detect_types)
                      // render as a multi-select checkbox dropdown — all options
                      // selected by default — with the description shown as a
                      // helper line below instead of a hover tooltip.
                      if (options.length > 0) {
                        const raw = codeParams[key];
                        const selected =
                          raw === undefined ||
                          raw === null ||
                          String(raw).trim() === ""
                            ? options
                            : String(raw)
                                .split(",")
                                .map((v) => v.trim())
                                .filter((v) => options.includes(v));
                        return (
                          <Box key={key} sx={{ mb: 1 }}>
                            <Typography
                              variant="caption"
                              sx={{
                                display: "block",
                                mb: 0.5,
                                fontFamily: "monospace",
                                color: "primary.main",
                              }}
                            >
                              {formatParamLabel(key)}
                            </Typography>
                            <Select
                              multiple
                              size="small"
                              fullWidth
                              value={selected}
                              onChange={(e) => {
                                const val = e.target.value;
                                const next = (
                                  typeof val === "string"
                                    ? val.split(",")
                                    : val
                                ).filter(Boolean);
                                handleCodeParamChange(key, next.join(","));
                              }}
                              renderValue={(vals) => vals.join(", ")}
                              sx={{
                                typography: "caption",
                                fontFamily: "monospace",
                                bgcolor: "background.paper",
                                "& .MuiSelect-select": { py: 0.75 },
                              }}
                            >
                              {options.map((opt) => (
                                <MenuItem key={opt} value={opt} dense>
                                  <Checkbox
                                    size="small"
                                    checked={selected.includes(opt)}
                                    sx={{ p: 0.5, mr: 1 }}
                                  />
                                  <ListItemText
                                    primary={opt}
                                    primaryTypographyProps={{
                                      variant: "caption",
                                      fontFamily: "monospace",
                                    }}
                                  />
                                </MenuItem>
                              ))}
                            </Select>
                            {helper && (
                              <Typography
                                variant="caption"
                                color="text.secondary"
                                sx={{ display: "block", mt: 0.5 }}
                              >
                                {helper}
                              </Typography>
                            )}
                          </Box>
                        );
                      }

                      return (
                        <Box
                          key={key}
                          sx={{
                            display: "flex",
                            alignItems: "center",
                            gap: 1,
                            mb: 0.75,
                          }}
                        >
                          <Tooltip title={desc} placement="top">
                            <Typography
                              variant="caption"
                              sx={{
                                minWidth: 90,
                                fontFamily: "monospace",
                                color: "primary.main",
                              }}
                            >
                              {formatParamLabel(key)}
                            </Typography>
                          </Tooltip>
                          <Box
                            component="input"
                            type={
                              schema?.type === "integer" ||
                              schema?.type === "number"
                                ? "number"
                                : "text"
                            }
                            placeholder={
                              schema?.nullable
                                ? "optional"
                                : String(schema?.default ?? "")
                            }
                            value={codeParams[key] ?? ""}
                            onChange={(e) => {
                              // BE's `type: number` schema rejects strings; coerce here.
                              const rawVal = e.target.value;
                              const isNumeric =
                                schema?.type === "integer" ||
                                schema?.type === "number";
                              let next = rawVal;
                              if (isNumeric && rawVal !== "") {
                                const n = Number(rawVal);
                                if (!Number.isNaN(n)) next = n;
                              }
                              handleCodeParamChange(key, next);
                            }}
                            sx={{
                              flex: 1,
                              px: 1,
                              py: 0.5,
                              typography: "caption",
                              fontFamily: "monospace",
                              border: "1px solid",
                              borderColor: "divider",
                              borderRadius: 1,
                              bgcolor: "background.paper",
                              color: "text.primary",
                              outline: "none",
                              "&:focus": { borderColor: "primary.main" },
                            }}
                          />
                        </Box>
                      );
                    })}
                  </Box>
                )}
            </Box>
          </>
        ) : (
          /* =================== VERSIONS TAB =================== */
          <Box sx={{ flex: 1, minHeight: 0, overflow: "auto" }}>
            {!templateId ? (
              <Typography
                variant="body2"
                color="text.secondary"
                sx={{ mt: 4, textAlign: "center" }}
              >
                Save the evaluation first to create versions.
              </Typography>
            ) : !versionsData?.versions?.length ? (
              <Typography
                variant="body2"
                color="text.secondary"
                sx={{ mt: 4, textAlign: "center" }}
              >
                No versions yet. Click &ldquo;Save Version&rdquo; to create one.
              </Typography>
            ) : (
              /* Timeline-style version list */
              <>
                <Box sx={{ pt: 0.5 }}>
                  {versionsData.versions.map((v, idx) => {
                    const isDefault = v.is_default;
                    const isLast = idx === versionsData.versions.length - 1;
                    const vNum =
                      v.version_number || versionsData.versions.length - idx;
                    const dateStr = v.created_at
                      ? new Date(v.created_at).toLocaleString(undefined, {
                          month: "2-digit",
                          day: "2-digit",
                          year: "2-digit",
                          hour: "2-digit",
                          minute: "2-digit",
                          second: "2-digit",
                        })
                      : "";
                    const updatedBy =
                      v.created_by_name || v.created_by_email || "";
                    const isSelected = selectedVersionId === v.id;
                    const isHovered = hoveredVersionId === v.id;

                    return (
                      <Box
                        key={v.id}
                        sx={{
                          display: "flex",
                          alignItems: "flex-start",
                          gap: 1.5,
                          cursor: "pointer",
                          px: 1.5,
                          py: 1,
                          mx: -0.5,
                          borderRadius: "8px",
                          border: "1px solid",
                          borderColor: isSelected
                            ? "primary.main"
                            : "transparent",
                          backgroundColor: isSelected
                            ? "status.discovery.bg"
                            : isHovered
                              ? "action.hover"
                              : "transparent",
                          transition: "all 0.15s",
                          "&:hover": {
                            backgroundColor: isSelected
                              ? "status.discovery.bg"
                              : "action.hover",
                          },
                          mb: isLast ? 0 : 0.25,
                        }}
                        onClick={() => handleVersionClick(v)}
                        onMouseEnter={() => setHoveredVersionId(v.id)}
                        onMouseLeave={() => setHoveredVersionId(null)}
                      >
                        {/* Version badge + connecting line */}
                        <Box
                          sx={{
                            display: "flex",
                            flexDirection: "column",
                            alignItems: "center",
                            width: 28,
                            flexShrink: 0,
                            pt: 0.25,
                          }}
                        >
                          <Box
                            sx={{
                              width: 26,
                              height: 26,
                              borderRadius: "50%",
                              display: "flex",
                              alignItems: "center",
                              justifyContent: "center",
                              backgroundColor: isSelected
                                ? "primary.main"
                                : isDefault
                                  ? "status.info.bg"
                                  : "action.hover",
                              border:
                                isDefault && !isSelected ? "1px solid" : "none",
                              borderColor: "status.info.border",
                              flexShrink: 0,
                            }}
                          >
                            <Typography
                              sx={{
                                fontSize: "11px",
                                fontWeight: 600,
                                fontFamily: "'IBM Plex Sans', sans-serif",
                                color: isSelected
                                  ? "primary.contrastText"
                                  : isDefault
                                    ? "info.main"
                                    : "text.primary",
                              }}
                            >
                              V{vNum}
                            </Typography>
                          </Box>
                          {!isLast && (
                            <Box
                              sx={{
                                width: 1.5,
                                flex: 1,
                                minHeight: 12,
                                backgroundColor: "divider",
                                borderRadius: 1,
                                mt: 0.5,
                              }}
                            />
                          )}
                        </Box>

                        {/* Content */}
                        <Box sx={{ flex: 1, minWidth: 0 }}>
                          <Box
                            sx={{
                              display: "flex",
                              alignItems: "center",
                              gap: 0.75,
                            }}
                          >
                            <Typography
                              sx={{
                                fontSize: "11px",
                                fontWeight: 500,
                                fontFamily: "'IBM Plex Sans', sans-serif",
                                color: "text.primary",
                              }}
                            >
                              {dateStr}
                            </Typography>
                            {isDefault && (
                              <Box
                                sx={{
                                  px: 0.75,
                                  py: 0.125,
                                  borderRadius: "4px",
                                  fontSize: "11px",
                                  fontWeight: 600,
                                  fontFamily: "'IBM Plex Sans', sans-serif",
                                  backgroundColor: "status.success.bg",
                                  color: "status.success.fg",
                                  lineHeight: 1.4,
                                }}
                              >
                                Default
                              </Box>
                            )}
                            {isSelected && !isDefault && (
                              <Box
                                sx={{
                                  px: 0.75,
                                  py: 0.125,
                                  borderRadius: "4px",
                                  fontSize: "11px",
                                  fontWeight: 600,
                                  fontFamily: "'IBM Plex Sans', sans-serif",
                                  backgroundColor: "status.discovery.bg",
                                  color: "status.discovery.fg",
                                  lineHeight: 1.4,
                                }}
                              >
                                Viewing
                              </Box>
                            )}
                          </Box>
                          {updatedBy && (
                            <Box
                              sx={{
                                display: "flex",
                                alignItems: "center",
                                gap: 0.5,
                                mt: 0.5,
                              }}
                            >
                              <Box
                                sx={{
                                  width: 16,
                                  height: 16,
                                  borderRadius: "50%",
                                  backgroundColor: "status.discovery.bg",
                                  display: "flex",
                                  alignItems: "center",
                                  justifyContent: "center",
                                  flexShrink: 0,
                                }}
                              >
                                <Typography
                                  sx={{
                                    fontSize: "11px",
                                    fontWeight: 600,
                                    color: "primary.main",
                                  }}
                                >
                                  {updatedBy.charAt(0).toUpperCase()}
                                </Typography>
                              </Box>
                              <Typography
                                sx={{
                                  fontSize: "11px",
                                  fontWeight: 400,
                                  fontFamily: "'IBM Plex Sans', sans-serif",
                                  color: "text.secondary",
                                }}
                                noWrap
                              >
                                {updatedBy}
                              </Typography>
                            </Box>
                          )}
                        </Box>

                        {/* Three-dot menu - always visible */}
                        <Tooltip title="Actions" arrow placement="left">
                          <IconButton
                            size="small"
                            disabled={!canEditEvals}
                            onClick={(e) => {
                              e.stopPropagation();
                              handleVersionMenuOpen(e, v);
                            }}
                            sx={{
                              flexShrink: 0,
                              mt: 0.25,
                              opacity: isHovered || versionMenuAnchor ? 1 : 0.4,
                              transition: "opacity 0.15s",
                              "&:hover": {
                                backgroundColor: "border.default",
                              },
                            }}
                          >
                            <Iconify
                              icon="solar:menu-dots-bold"
                              width={14}
                              sx={{ color: "text.secondary" }}
                            />
                          </IconButton>
                        </Tooltip>
                      </Box>
                    );
                  })}
                </Box>

                {/* Version actions menu */}
                <Menu
                  anchorEl={versionMenuAnchor}
                  open={Boolean(versionMenuAnchor)}
                  onClose={handleVersionMenuClose}
                  anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
                  transformOrigin={{ vertical: "top", horizontal: "right" }}
                  slotProps={{
                    paper: {
                      sx: {
                        minWidth: 200,
                        borderRadius: "8px",
                        py: 0.5,
                      },
                    },
                  }}
                >
                  {!menuVersion?.is_default && (
                    <MenuItem
                      onClick={handleSetDefault}
                      disabled={setDefaultBlocked || setDefaultPending}
                      sx={{ gap: 1, py: 1 }}
                    >
                      <Iconify
                        icon="solar:star-bold"
                        width={14}
                        sx={{ color: "status.warning.fg" }}
                      />
                      <Box>
                        Set as Default
                        {setDefaultBlocked && (
                          <Typography
                            component="span"
                            sx={{
                              display: "block",
                              typography: "s3",
                              color: "text.secondary",
                            }}
                          >
                            Save or discard your changes first
                          </Typography>
                        )}
                      </Box>
                    </MenuItem>
                  )}
                  <MenuItem onClick={handleRestore} sx={{ gap: 1, py: 1 }}>
                    <Iconify
                      icon="solar:restart-bold"
                      width={14}
                      sx={{ color: "info.main" }}
                    />
                    Restore Version
                  </MenuItem>
                </Menu>
              </>
            )}
          </Box>
        )}
      </Box>
    );
  },
);

TestPlayground.displayName = "TestPlayground";

TestPlayground.propTypes = {
  templateId: PropTypes.string,
  testMappingSeed: PropTypes.shape({
    key: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
    tracing: PropTypes.shape({
      mapping: PropTypes.object,
      projectId: PropTypes.string,
      rowType: PropTypes.string,
    }),
    dataset: PropTypes.shape({ mapping: PropTypes.object }),
  }),
  instructions: PropTypes.string,
  evalName: PropTypes.string,
  evalType: PropTypes.string,
  evalTypeId: PropTypes.string,
  requiredKeys: PropTypes.array,
  showVersions: PropTypes.bool,
  onTestResult: PropTypes.func,
  onColumnsLoaded: PropTypes.func,
  onVersionSelect: PropTypes.func,
  unsavedChanges: PropTypes.bool,
  unsavedDefinition: PropTypes.object,
  errorLocalizerEnabled: PropTypes.bool,
  isComposite: PropTypes.bool,
  compositeAdhocConfig: PropTypes.object,
  templateFormat: PropTypes.string,
  onSourceTabChange: PropTypes.func,
  onClearResult: PropTypes.func,
  model: PropTypes.string,
  functionParamsSchema: PropTypes.object,
  configParamsDesc: PropTypes.object,
  codeParams: PropTypes.object,
  runConfig: PropTypes.object,
  onCodeParamsChange: PropTypes.func,
  code: PropTypes.string,
  codeLanguage: PropTypes.string,
  onReadyChange: PropTypes.func,
  isSystemEval: PropTypes.bool,
  useWorkingCopy: PropTypes.bool,
};

export default TestPlayground;
export { CustomJsonInput };
