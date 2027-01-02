/* eslint-disable react/prop-types */
import {
  Checkbox,
  Box,
  Chip,
  CircularProgress,
  Divider,
  IconButton,
  InputBase,
  Menu,
  MenuItem,
  Popover,
  Skeleton,
  TextField,
  Tooltip,
  Typography,
  ButtonBase,
} from "@mui/material";
import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import PropTypes from "prop-types";
import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import Iconify from "src/components/iconify";
import ProviderLogo from "src/components/provider-logo";
import StatusBadge from "src/components/status-badge";
import {
  ALL_PROVIDER_CHIP,
  DECISION_PROVIDER_CHIP,
  FUTURE_AGI_PROVIDER_CHIP,
  ProviderChipsBar,
  ThinkingLevelPill,
  buildProviderChips,
  getOptionProviderSlug,
  isHiddenInternalModel,
  isTuringCatalogModel,
  resolveModelReasoningCapabilities,
  sanitizeReasoningEffort,
} from "src/components/model-picker";
import KeysDrawer from "src/components/custom-model-dropdown/KeysDrawer";
import NoUsableModelNotice from "src/components/custom-model-dropdown/NoUsableModelNotice";
import { useFutureAgiCreditsRoute } from "src/components/custom-model-dropdown/noUsableModel";
import { getModelEligibility } from "src/sections/develop-detail/Common/modelAccess";

import { useApiKeysStatus } from "src/api/model/api-keys";
import { useDebounce } from "src/hooks/use-debounce";
import {
  useFeatureAllowed,
  useFeatureLocked,
  CAPABILITY,
  useFeatureDenied,
} from "src/hooks/useCapabilities";
import { useNavigate } from "react-router";
import axios, { endpoints } from "src/utils/axios";
import { fetchConnectors } from "src/sections/falcon-ai/hooks/useFalconAPI";
import DecisionModelSection from "./DecisionModelSection";
import { FagiMark, PickerRow, PickerSectionLabel } from "./ModelPickerParts";
import useDecisionModels from "src/api/evaluations/decision-models";
import { useDecisionJudgesEnabled } from "src/sections/common/DecisionJudges/DecisionJudgesContext";
import {
  decisionModelLabel,
  filterDecisionGroups,
  findDecisionGroup,
  isDecisionModel,
  isJevDecisionModel,
  isNativeJevModel,
  legacyDecisionGroups,
} from "../utils/decisionModels";
import {
  evaluatorModelLabel,
  FAGI_MODELS,
  FAGI_MODEL_VALUES,
} from "./evaluatorModels";
import { isPrototypeMode } from "src/utils/prototype";
import { providerDisplayName } from "src/utils/providerDisplayName";
import { paths } from "src/routes/paths";

// A Your Models row the workspace cannot call yet (models_list
// is_available false) names the key it needs; clicking it opens the Keys
// drawer, as the decision-model rows do. A provider is named as its key card
// names it (src/utils/providerDisplayName.js); Google models are Gemini.
const PROVIDER_NAMES = {
  google: "Google Gemini",
  custom: "custom model",
};
const addKeyHint = (provider) => {
  const id = String(provider ?? "").toLowerCase();
  if (id === "custom") return "Add the custom model's base URL";
  const name = PROVIDER_NAMES[id] ?? providerDisplayName(id);
  return name ? `Add your ${name} key` : "Add a provider key";
};

// ---------------------------------------------------------------------------
// Modes — how the evaluator runs
// ---------------------------------------------------------------------------
const MODES = [
  {
    value: "auto",
    label: "Auto",
    description: "Balances quality and speed",
    icon: "solar:stars-minimalistic-linear",
  },
  {
    value: "agent",
    label: "Agent",
    description: "Deep, reasoning-based evaluation",
    icon: "solar:bot-linear",
  },
  {
    value: "quick",
    label: "Quick",
    description: "Runs fast, for quick iteration",
    icon: "solar:bolt-linear",
  },
];

// Search and grouped rows need navigation across their nested layout.
const handleMenuNavigation = (event, onClose) => {
  if (event.key === "Tab") {
    event.preventDefault();
    onClose();
    return;
  }
  const inInput = event.target.matches("input, textarea");
  if (
    !["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key) ||
    (inInput && ["Home", "End"].includes(event.key))
  )
    return;

  const items = Array.from(
    event.currentTarget.querySelectorAll(
      '[role="menuitem"]:not([aria-disabled="true"])',
    ),
  );
  if (!items.length) return;
  event.preventDefault();
  const index = items.indexOf(event.target.closest('[role="menuitem"]'));
  let nextIndex;
  if (event.key === "Home") nextIndex = 0;
  else if (event.key === "End") nextIndex = items.length - 1;
  else if (event.key === "ArrowDown") nextIndex = (index + 1) % items.length;
  else nextIndex = index <= 0 ? items.length - 1 : index - 1;
  items[nextIndex].focus();
};

// Connectors are fetched from the Falcon AI MCP connectors API

// ---------------------------------------------------------------------------
// Context injection options — what data to include when running evals
// ---------------------------------------------------------------------------
const CONTEXT_OPTIONS = [
  {
    value: "variables_only",
    label: "Template variables",
    desc: "Only mapped {{variables}} (default)",
    icon: "solar:code-linear",
    isDefault: true,
  },
  {
    value: "dataset_row",
    label: "Dataset row context",
    desc: "All columns from current row",
    icon: "solar:table-linear",
  },
  {
    value: "call_context",
    label: "Call context",
    desc: "Call transcript, recording, scenario",
    icon: "solar:phone-linear",
  },
  {
    value: "span_context",
    label: "Full span context",
    desc: "Complete span data + metadata",
    icon: "solar:layers-linear",
  },
  {
    value: "trace_context",
    label: "Trace context",
    desc: "Full trace tree with all spans",
    icon: "solar:folder-tree-linear",
  },
  {
    value: "session_context",
    label: "Session context",
    desc: "Full conversation history",
    icon: "solar:chat-round-line-linear",
  },
];

// ---------------------------------------------------------------------------
// Summary modes
// ---------------------------------------------------------------------------
const SUMMARY_OPTIONS = [
  {
    value: "short",
    label: "Short",
    description: "Brief summary with key points only.",
  },
  {
    value: "long",
    label: "Long",
    description: "Detailed summary with full context and explanations.",
  },
  {
    value: "concise",
    label: "Concise",
    description: "Compact summary focusing on essential insights.",
  },
  {
    value: "custom",
    label: "Custom",
    description: "Define your own summary criteria.",
  },
];

// Future AGI's Turing models (a featured section at the top) and Jev: the
// lists and their names live in evaluatorModels.js.
export {
  FAGI_MODEL_VALUES,
  JEV_MODELS,
  JEV_MODEL_VALUES,
} from "./evaluatorModels";

const qualifiedModelId = (m) => {
  const name = String(m?.model_name || "");
  const provider = String(m?.providers || "").trim();
  if (!name || !provider || name.includes("/")) return name;
  return `${provider}/${name}`;
};

const isModelRowSelected = (m, selected) => {
  if (!selected || !m?.model_name) return false;
  const target = String(selected).trim().toLowerCase();
  return (
    m.model_name.toLowerCase() === target ||
    qualifiedModelId(m).toLowerCase() === target
  );
};

const FAGI_MODEL_LOCKED_TOOLTIP =
  "Turing models aren't enabled for this workspace. Select your own model.";

// A decision group that one of the native Jev models connects to.
const isNativeJevGroup = (group) =>
  group.connections?.some((connection) =>
    isNativeJevModel(connection.model_name),
  );

// Turing rows: the Future AGI mark, the name and what the model is for.
const EvaluatorModelRow = ({
  m,
  selected,
  locked,
  lockedTooltip,
  secondaryText,
  onSelect,
}) => (
  <PickerRow
    icon={<FagiMark />}
    label={m.label}
    meta={secondaryText}
    selected={selected}
    disabled={locked}
    tooltip={locked ? lockedTooltip : ""}
    trailing={locked ? "lock" : selected ? "check" : undefined}
    onClick={onSelect}
  />
);
EvaluatorModelRow.propTypes = {
  m: PropTypes.object.isRequired,
  selected: PropTypes.bool.isRequired,
  locked: PropTypes.bool.isRequired,
  lockedTooltip: PropTypes.string.isRequired,
  secondaryText: PropTypes.string.isRequired,
  onSelect: PropTypes.func.isRequired,
};

const CHIP_STYLES = {
  backgroundColor: "status.discovery.bg",
  "&:hover": {
    backgroundColor: "status.discovery.bg",
  },
  color: "status.discovery.fg",
  "& .MuiChip-icon": {
    color: "inherit",
  },
  "& .MuiChip-deleteIcon": {
    color: "status.discovery.fg",
    "&:hover": {
      color: "status.discovery.fg",
    },
  },
};

const DELETE_ICON = <Iconify icon="solar:close-linear" width={11} />;

// ---------------------------------------------------------------------------
// ---------------------------------------------------------------------------
// Summary Chip — resolves name for both presets and custom templates
// ---------------------------------------------------------------------------
function SummaryChip({ activeSummary, onClick, onDelete }) {
  // For custom templates, fetch the name
  const { data: savedTemplates = [] } = useQuery({
    queryKey: ["eval-summary-templates"],
    queryFn: async () => {
      const { data } = await axios.get(endpoints.develop.eval.summaryTemplates);
      return data?.result?.templates || [];
    },
    enabled: activeSummary?.startsWith("custom:"),
  });

  let chipLabel;
  if (activeSummary?.startsWith("custom:")) {
    const templateId = activeSummary.replace("custom:", "");
    const tmpl = savedTemplates.find((t) => t.id === templateId);
    chipLabel = tmpl?.name || "Custom";
  } else {
    chipLabel =
      SUMMARY_OPTIONS.find((s) => s.value === activeSummary)?.label ||
      activeSummary;
  }

  return (
    <Chip
      size="small"
      label={chipLabel}
      onClick={onClick}
      onDelete={onDelete}
      deleteIcon={DELETE_ICON}
      sx={{ ...CHIP_STYLES, cursor: "pointer" }}
    />
  );
}

SummaryChip.propTypes = {
  activeSummary: PropTypes.string,
  onClick: PropTypes.func,
  onDelete: PropTypes.func,
};

// ---------------------------------------------------------------------------
// Summary Submenu — shows presets + saved custom templates with CRUD
// ---------------------------------------------------------------------------
function SummarySubmenu({ activeSummary, onSelect }) {
  const queryClient = useQueryClient();
  const [customMode, setCustomMode] = useState(false); // editing a custom template
  const [editId, setEditId] = useState(null);
  const [editName, setEditName] = useState("");
  const [editCriteria, setEditCriteria] = useState("");

  // Fetch saved custom templates
  const { data: savedTemplates = [] } = useQuery({
    queryKey: ["eval-summary-templates"],
    queryFn: async () => {
      const { data } = await axios.get(endpoints.develop.eval.summaryTemplates);
      return data?.result?.templates || [];
    },
  });

  // Save / update
  const saveMutation = useMutation({
    mutationFn: async (payload) => {
      if (editId) {
        return axios.put(
          endpoints.develop.eval.summaryTemplate(editId),
          payload,
        );
      }
      return axios.post(endpoints.develop.eval.summaryTemplates, payload);
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["eval-summary-templates"] });
      setCustomMode(false);
      setEditId(null);
      setEditName("");
      setEditCriteria("");
    },
  });

  // Delete
  const deleteMutation = useMutation({
    mutationFn: (id) =>
      axios.delete(endpoints.develop.eval.summaryTemplate(id)),
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: ["eval-summary-templates"] }),
  });

  const handleSave = () => {
    if (!editName.trim() || !editCriteria.trim()) return;
    saveMutation.mutate({
      name: editName.trim(),
      criteria: editCriteria.trim(),
    });
  };

  const handleEdit = (tmpl) => {
    setEditId(tmpl.id);
    setEditName(tmpl.name);
    setEditCriteria(tmpl.criteria);
    setCustomMode(true);
  };

  if (customMode) {
    return (
      <Box sx={{ p: 1, minWidth: 250 }}>
        <Typography
          variant="caption"
          sx={{
            fontSize: "11px",
            fontWeight: 600,
            textTransform: "none",
            color: "text.disabled",
            mb: 1,
            display: "block",
          }}
        >
          {editId ? "Edit Template" : "New Custom Template"}
        </Typography>
        <TextField
          size="small"
          fullWidth
          autoFocus
          placeholder="Template name"
          value={editName}
          onChange={(e) => setEditName(e.target.value)}
          sx={{
            mb: 1,
            "& .MuiInputBase-root": { fontSize: "11px", height: 30 },
          }}
        />
        <TextField
          size="small"
          fullWidth
          multiline
          minRows={3}
          placeholder="Summary criteria — e.g. 'Provide a concise 2-3 sentence summary focusing on accuracy issues and suggested fixes'"
          value={editCriteria}
          onChange={(e) => setEditCriteria(e.target.value)}
          sx={{ mb: 1, "& .MuiInputBase-root": { fontSize: "11px" } }}
        />
        <Box sx={{ display: "flex", gap: 0.5, justifyContent: "flex-end" }}>
          <IconButton
            size="small"
            onClick={() => {
              setCustomMode(false);
              setEditId(null);
              setEditName("");
              setEditCriteria("");
            }}
          >
            <Iconify icon="solar:close-linear" width={14} />
          </IconButton>
          <IconButton
            size="small"
            onClick={handleSave}
            disabled={
              !editName.trim() || !editCriteria.trim() || saveMutation.isPending
            }
            sx={{ color: "primary.main" }}
          >
            <Iconify icon="solar:check-linear" width={14} />
          </IconButton>
        </Box>
      </Box>
    );
  }

  return (
    <Box>
      {/* None / Disable option */}
      <MenuItem
        onClick={() => onSelect(null)}
        sx={{ borderRadius: "6px", py: 0.75, gap: 1 }}
      >
        {!activeSummary ? (
          <Iconify
            icon="solar:check-linear"
            width={14}
            sx={{ color: "text.primary", flexShrink: 0 }}
          />
        ) : (
          <Box sx={{ width: 14, flexShrink: 0 }} />
        )}
        <Box>
          <Typography
            variant="body2"
            sx={{ fontSize: "11px", fontWeight: 500 }}
          >
            None
          </Typography>
          <Typography
            variant="caption"
            color="text.secondary"
            sx={{ fontSize: "11px" }}
          >
            No summary — return raw evaluation output
          </Typography>
        </Box>
      </MenuItem>

      <Divider sx={{ my: 0.5 }} />

      {/* Built-in presets */}
      {SUMMARY_OPTIONS.filter((o) => o.value !== "custom").map((opt) => {
        const isSelected = activeSummary === opt.value;
        return (
          <MenuItem
            key={opt.value}
            onClick={() => onSelect(opt.value)}
            selected={isSelected}
            sx={{ borderRadius: "6px", py: 0.75, gap: 1 }}
          >
            {isSelected ? (
              <Iconify
                icon="solar:check-linear"
                width={14}
                sx={{ color: "text.primary", flexShrink: 0 }}
              />
            ) : (
              <Box sx={{ width: 14, flexShrink: 0 }} />
            )}
            <Box>
              <Typography
                variant="body2"
                sx={{ fontSize: "11px", fontWeight: 500 }}
              >
                {opt.label}
              </Typography>
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{ fontSize: "11px" }}
              >
                {opt.description}
              </Typography>
            </Box>
          </MenuItem>
        );
      })}

      {/* Saved custom templates */}
      {savedTemplates.length > 0 && (
        <>
          <Divider sx={{ my: 0.5 }} />
          <Typography
            variant="caption"
            sx={{
              px: 1.5,
              py: 0.5,
              display: "block",
              fontSize: "11px",
              fontWeight: 600,
              textTransform: "none",
              letterSpacing: "0.5px",
              color: "text.disabled",
            }}
          >
            Saved Templates
          </Typography>
          {savedTemplates.map((tmpl) => {
            const isSelected = activeSummary === `custom:${tmpl.id}`;
            return (
              <MenuItem
                key={tmpl.id}
                onClick={() => onSelect(`custom:${tmpl.id}`)}
                selected={isSelected}
                sx={{ borderRadius: "6px", py: 0.75, gap: 1 }}
              >
                {isSelected ? (
                  <Iconify
                    icon="solar:check-linear"
                    width={14}
                    sx={{ color: "text.primary", flexShrink: 0 }}
                  />
                ) : (
                  <Box sx={{ width: 14, flexShrink: 0 }} />
                )}
                <Box sx={{ flex: 1, minWidth: 0 }}>
                  <Typography
                    variant="body2"
                    noWrap
                    sx={{ fontSize: "11px", fontWeight: 500 }}
                  >
                    {tmpl.name}
                  </Typography>
                  <Typography
                    variant="caption"
                    noWrap
                    color="text.secondary"
                    sx={{ fontSize: "11px" }}
                  >
                    {tmpl.criteria}
                  </Typography>
                </Box>
                <Box sx={{ display: "flex", gap: 0.25, flexShrink: 0 }}>
                  <IconButton
                    size="small"
                    onClick={(e) => {
                      e.stopPropagation();
                      handleEdit(tmpl);
                    }}
                  >
                    <Iconify
                      icon="solar:pen-linear"
                      width={13}
                      sx={{ color: "text.disabled" }}
                    />
                  </IconButton>
                  <IconButton
                    size="small"
                    onClick={(e) => {
                      e.stopPropagation();
                      deleteMutation.mutate(tmpl.id);
                    }}
                  >
                    <Iconify
                      icon="solar:trash-bin-trash-linear"
                      width={13}
                      sx={{ color: "text.disabled" }}
                    />
                  </IconButton>
                </Box>
              </MenuItem>
            );
          })}
        </>
      )}

      {/* Create custom */}
      <Divider sx={{ my: 0.5 }} />
      <MenuItem
        onClick={() => setCustomMode(true)}
        sx={{ borderRadius: "6px", py: 0.75, gap: 1 }}
      >
        <Iconify
          icon="solar:add-linear"
          width={14}
          sx={{ color: "text.secondary" }}
        />
        <Typography
          variant="body2"
          sx={{ fontSize: "11px", color: "text.secondary" }}
        >
          Create custom template
        </Typography>
      </MenuItem>
    </Box>
  );
}

SummarySubmenu.propTypes = {
  activeSummary: PropTypes.string,
  onSelect: PropTypes.func.isRequired,
};

function KBSkeletonRows({ count }) {
  return Array.from({ length: count }).map((_, i) => (
    <Box
      key={`kb-skeleton-${i}`}
      sx={{ display: "flex", alignItems: "center", gap: 1, px: 2, py: 0.75 }}
    >
      <Skeleton variant="rounded" width={18} height={18} />
      <Skeleton
        variant="text"
        sx={{ flex: 1, fontSize: (theme) => theme.typography.s2_1.fontSize }}
      />
    </Box>
  ));
}

// Main Component — [∞ Mode ▾] [model-name ▾] [+]
// ---------------------------------------------------------------------------
const ModelSelector = ({
  model,
  onModelChange,
  disabled = false,
  showMode = true,
  showPlus = true,
  // Optional controlled props — pass these to lift state up into the parent
  // so the picked mode / internet / summary / connectors / KBs can be saved
  // as runtime overrides when the user attaches the eval to a dataset. Falls
  // back to internal state when the parent doesn't pass them (backward compat).
  mode: modeProp,
  onModeChange,
  previousModeRef: previousModeRefProp,
  useInternet: useInternetProp,
  onUseInternetChange,
  activeSummary: activeSummaryProp,
  onActiveSummaryChange,
  activeConnectorIds: activeConnectorIdsProp,
  onActiveConnectorIdsChange,
  selectedKBs: selectedKBsProp,
  onSelectedKBsChange,
  activeContextOptions: activeContextOptionsProp,
  onActiveContextOptionsChange,
  hideDatasetContextToggle = false,
  // Bump this counter to pop the model menu open from the parent — used when
  // an action is blocked because no model is picked, so the snackbar and the
  // menu arrive together. A counter rather than a boolean so repeat attempts
  // re-open it without the parent having to reset the flag.
  openModelMenuSignal = 0,
  outputType,
  choiceCount,
  excludeModels = null,
  reasoningEffort = null,
  onReasoningEffortChange,
  showThinkingLevel,
}) => {
  // For each field, pick "controlled" (parent-driven) or "uncontrolled" (local state).
  const [modeLocal, setModeLocal] = useState("agent");
  const mode = modeProp !== undefined ? modeProp : modeLocal;
  const setMode = useCallback(
    (v) => {
      if (onModeChange) onModeChange(v);
      else setModeLocal(v);
    },
    [onModeChange],
  );
  const isJevModel = isDecisionModel(model);
  const typedModelName = isNativeJevModel(model)
    ? "Jev"
    : "This decision model";
  const previousModeLocalRef = useRef(null);
  const previousModeRef = previousModeRefProp || previousModeLocalRef;

  // Normalize reopened drafts and restore a choice made before a tab switch.
  useEffect(() => {
    if (isJevModel && mode !== "quick") {
      previousModeRef.current ??= mode;
      setMode("quick");
    } else if (!isJevModel && previousModeRef.current !== null) {
      setMode(previousModeRef.current);
      previousModeRef.current = null;
    }
  }, [isJevModel, mode, setMode, previousModeRef]);

  const [modeAnchor, setModeAnchor] = useState(null);
  const [modelAnchor, setModelAnchor] = useState(null);
  const [activeProvider, setActiveProvider] = useState(ALL_PROVIDER_CHIP);
  const modelPillRef = useRef(null);

  useEffect(() => {
    if (!openModelMenuSignal || disabled) return;
    setModelAnchor(modelPillRef.current);
  }, [openModelMenuSignal, disabled]);
  const [modelSearch, setModelSearch] = useState("");
  const debouncedModelSearch = useDebounce(modelSearch.trim(), 400);
  const [plusAnchor, setPlusAnchor] = useState(null);
  const [plusSubmenu, setPlusSubmenu] = useState(null);
  const [connectorSearch, setConnectorSearch] = useState("");
  const closeModelMenu = () => {
    setModelAnchor(null);
    setModelSearch("");
    setActiveProvider(ALL_PROVIDER_CHIP);
  };
  const closePlusMenu = () => {
    setPlusAnchor(null);
    setPlusSubmenu(null);
    setConnectorSearch("");
  };

  const [activeConnectorIdsLocal, setActiveConnectorIdsLocal] = useState([]);
  const activeConnectorIds =
    activeConnectorIdsProp !== undefined
      ? activeConnectorIdsProp
      : activeConnectorIdsLocal;
  const setActiveConnectorIds = (updater) => {
    const next =
      typeof updater === "function" ? updater(activeConnectorIds) : updater;
    if (onActiveConnectorIdsChange) onActiveConnectorIdsChange(next);
    else setActiveConnectorIdsLocal(next);
  };

  const [activeSummaryLocal, setActiveSummaryLocal] = useState("concise");
  const activeSummary =
    activeSummaryProp !== undefined ? activeSummaryProp : activeSummaryLocal;
  const setActiveSummary = (v) => {
    if (onActiveSummaryChange) onActiveSummaryChange(v);
    else setActiveSummaryLocal(v);
  };

  const [selectedKBsLocal, setSelectedKBsLocal] = useState([]);
  const selectedKBs =
    selectedKBsProp !== undefined ? selectedKBsProp : selectedKBsLocal;
  const setSelectedKBs = (updater) => {
    const next = typeof updater === "function" ? updater(selectedKBs) : updater;
    if (onSelectedKBsChange) onSelectedKBsChange(next);
    else setSelectedKBsLocal(next);
  };

  const [useInternetLocal, setUseInternetLocal] = useState(false);
  const useInternet =
    useInternetProp !== undefined ? useInternetProp : useInternetLocal;
  const setUseInternet = (updater) => {
    const next = typeof updater === "function" ? updater(useInternet) : updater;
    if (onUseInternetChange) onUseInternetChange(next);
    else setUseInternetLocal(next);
  };

  const [activeContextOptionsLocal, setActiveContextOptionsLocal] = useState([
    "variables_only",
  ]);
  const activeContextOptions =
    activeContextOptionsProp !== undefined
      ? activeContextOptionsProp
      : activeContextOptionsLocal;
  const setActiveContextOptions = (updater) => {
    const next =
      typeof updater === "function" ? updater(activeContextOptions) : updater;
    if (onActiveContextOptionsChange) onActiveContextOptionsChange(next);
    else setActiveContextOptionsLocal(next);
  };

  const [kbSearch, setKbSearch] = useState("");
  const debouncedKbSearch = useDebounce(kbSearch.trim(), 400);
  const [keysDrawerModel, setKeysDrawerModel] = useState(null);
  const pendingModelRef = useRef(null);
  const openKeysDrawer = (nextModel) => {
    pendingModelRef.current = nextModel;
    setKeysDrawerModel(nextModel);
    setModelAnchor(null);
  };
  const closeKeysDrawer = () => {
    pendingModelRef.current = null;
    setKeysDrawerModel(null);
  };
  const selectModel = (value) => {
    if (isDecisionModel(value)) {
      if (!isJevModel) previousModeRef.current = mode;
      setMode("quick");
    } else if (isJevModel && previousModeRef.current !== null) {
      setMode(previousModeRef.current);
      previousModeRef.current = null;
    }
    onModelChange(value);
    if (onReasoningEffortChange && reasoningEffort) {
      const nextItem = apiModels.find((m) => isModelRowSelected(m, value));
      const nextCaps = resolveModelReasoningCapabilities(nextItem || value);
      if (
        !nextCaps.supportsReasoning ||
        !sanitizeReasoningEffort(reasoningEffort, nextCaps.levels)
      ) {
        onReasoningEffortChange(null);
      }
    }
    setModelAnchor(null);
    setModelSearch("");
    setActiveProvider(ALL_PROVIDER_CHIP);
    setPlusSubmenu(null);
    closeKeysDrawer();
  };
  const navigate = useNavigate();
  // Fail closed while capabilities load: never flash Turing models as
  // selectable during the fetch. `fagiModelsDenied` is the *confirmed* denial
  // (loaded AND not allowed) used only to clear a seeded selection below — we
  // must not wipe a legitimately-preselected Turing model mid-fetch.
  const { locked: fagiModelsLocked, isLoading: capabilitiesLoading } =
    useFeatureLocked(CAPABILITY.TURING_MODELS);
  // A confirmed denial only, as on the eval pages.
  const jevModelsLocked = useFeatureDenied(CAPABILITY.JEV_MODELS);
  // Jev runs on the org's own TypeSafe key (Settings -> AI Providers).
  const { data: providerStatuses } = useApiKeysStatus();
  const decisionCatalog = useDecisionModels(Boolean(modelAnchor) || isJevModel);
  // The native Jev models are listed on every screen. The rest of the
  // decision catalog is listed where the screen enables it (DecisionJudgesContext).
  const decisionJudges = useDecisionJudgesEnabled();
  const decisionCatalogShown = decisionJudges;
  const decisionGroups = useMemo(() => {
    // Catalog readiness uses the backend's exact workspace key resolver.
    // The older provider-status list is only a fallback for legacy Jev rows.
    if (decisionCatalog.data?.length) return decisionCatalog.data;
    return legacyDecisionGroups.map((group) => ({
      ...group,
      connections: group.connections.map((connection) => {
        const status = providerStatuses?.find(
          (item) => item.provider === connection.provider,
        );
        return {
          ...connection,
          is_available: status
            ? status.hasKey
            : connection.is_available === true,
        };
      }),
    }));
  }, [decisionCatalog.data, providerStatuses]);
  const fagiModelsDenied = fagiModelsLocked && !capabilitiesLoading;
  const {
    allowed: falconAllowed,
    isLoading: falconLoading,
    isError: falconError,
  } = useFeatureAllowed(CAPABILITY.FALCON_AI);
  const falconConnectorsAvailable =
    falconAllowed && !falconLoading && !falconError;

  const effectiveMode = isJevModel ? "quick" : mode;
  const currentMode = MODES.find((m) => m.value === effectiveMode) || MODES[1];

  // Load Gateway connectors without a Falcon license gate; only include
  // legacy Falcon connector rows when the Falcon capability is allowed so
  // unlicensed deployments do not trigger 402 responses. Connectors are
  // optional here: an install that still refuses them (no license key) or
  // a failed read leaves the picker without them, with no toast.
  const { data: connectorsData } = useQuery({
    queryKey: ["eval-mcp-connectors", falconConnectorsAvailable],
    queryFn: () =>
      fetchConnectors({
        includeLegacy: falconConnectorsAvailable,
        quietRefusal: true,
      }),
    staleTime: 60000,
    enabled: !isPrototypeMode(),
    placeholderData: (previousData) => previousData,
    meta: { errorHandled: true },
  });

  const connectors = useMemo(() => {
    const results = connectorsData?.results || [];
    return Array.isArray(results) ? results : [];
  }, [connectorsData]);

  const connectorsById = useMemo(() => {
    const map = connectorsData?.byId;
    return map && typeof map === "object" ? map : {};
  }, [connectorsData]);

  const connectorsAvailable =
    !isPrototypeMode() && (falconConnectorsAvailable || connectors.length > 0);

  const {
    data: kbData,
    fetchNextPage: fetchNextKBPage,
    hasNextPage: hasNextKBPage,
    isFetchingNextPage: isFetchingNextKBPage,
    isLoading: kbLoading,
  } = useInfiniteQuery({
    queryKey: ["eval-knowledge-bases", debouncedKbSearch],
    queryFn: ({ pageParam }) =>
      axios.get(endpoints.knowledge.list, {
        params: {
          search: debouncedKbSearch,
          page_number: pageParam,
          page_size: 25,
        },
      }),
    getNextPageParam: (lastPage, allPages) => {
      const loaded = allPages.reduce(
        (n, p) => n + (p?.data?.result?.table_data?.length || 0),
        0,
      );
      const total = lastPage?.data?.result?.total_rows || 0;
      return loaded < total ? allPages.length : undefined;
    },
    initialPageParam: 0,
    staleTime: 60000,
  });

  // API returns {status, result: {table_data: [...], total_rows}} per page.
  const knowledgeBases = useMemo(
    () =>
      (kbData?.pages || []).flatMap((p) => p?.data?.result?.table_data || []),
    [kbData],
  );

  // Fetch BYOK models from API
  const {
    data: modelPages,
    isLoading: modelsLoading,
    fetchNextPage,
    isFetchingNextPage,
  } = useInfiniteQuery({
    queryKey: ["eval-model-list", debouncedModelSearch],
    queryFn: ({ pageParam }) =>
      axios.get(endpoints.develop.modelList, {
        params: {
          page: pageParam,
          search: debouncedModelSearch,
          model_type: "llm",
        },
      }),
    getNextPageParam: (o) => (o.data.next ? o.data.current_page + 1 : null),
    initialPageParam: 1,
    enabled: Boolean(modelAnchor),
  });

  const apiModels = useMemo(() => {
    const all =
      modelPages?.pages.reduce((acc, p) => [...acc, ...p.data.results], []) ||
      [];
    // Filter immediately while the server-side search debounce is pending;
    // stale general models must not crowd the matching decision results.
    const query = modelSearch.trim().toLowerCase();
    return all.filter(
      (m) =>
        !isHiddenInternalModel(m) &&
        !isTuringCatalogModel(m) &&
        !FAGI_MODEL_VALUES.has(m.model_name) &&
        !isDecisionModel(m.model_name) &&
        m.type !== "decision" &&
        (!query ||
          [m.model_name, m.providers, qualifiedModelId(m)].some((value) =>
            value?.toLowerCase().includes(query),
          )),
    );
  }, [modelPages, modelSearch]);

  // Every Your Models row is unusable here (for example Future AGI credits
  // on and no provider key): one line under the header says what works.
  const noApiModelUsable = useMemo(
    () =>
      !modelsLoading &&
      apiModels.length > 0 &&
      apiModels.every(
        (m) => !getModelEligibility(m, m.is_available !== false).selectable,
      ),
    [apiModels, modelsLoading],
  );
  const creditsRoute = useFutureAgiCreditsRoute({
    enabled: Boolean(modelAnchor) && noApiModelUsable,
  });

  // Determine display name for the current model: a decision model by its
  // catalog label (with its connection), any other model by its label
  // (evaluatorModelLabel, which other screens name models by, also resolves
  // a stray bare value such as "small" to its FAGI label).
  const modelDisplayName = useMemo(() => {
    if (!model) return "Select model";
    if (isDecisionModel(model)) {
      const group = findDecisionGroup(decisionGroups, model);
      const connection = group?.connections.find(
        (route) => route.model_name === model,
      );
      const label = decisionModelLabel(model, decisionGroups);
      return isNativeJevModel(model) || !connection
        ? label
        : `${label} · ${connection.label}`;
    }
    return evaluatorModelLabel(model) ?? model;
  }, [model, decisionGroups]);

  const handleToggleConnector = useCallback((id) => {
    setActiveConnectorIds((prev) =>
      prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id],
    );
  }, []);

  const filteredConnectors = useMemo(() => {
    if (!connectorSearch) return connectors;
    return connectors.filter((c) =>
      c.name?.toLowerCase().includes(connectorSearch.toLowerCase()),
    );
  }, [connectors, connectorSearch]);

  const excludedModelSet = useMemo(
    () => new Set(excludeModels || []),
    [excludeModels],
  );

  const filteredFagiModels = useMemo(() => {
    const base = excludedModelSet.size
      ? FAGI_MODELS.filter((m) => !excludedModelSet.has(m.value))
      : FAGI_MODELS;
    if (!modelSearch) return base;
    return base.filter((m) =>
      m.label.toLowerCase().includes(modelSearch.toLowerCase()),
    );
  }, [excludedModelSet, modelSearch]);

  const filteredDecisionModels = useMemo(
    () =>
      filterDecisionGroups(
        decisionCatalogShown
          ? decisionGroups
          : decisionGroups.filter(isNativeJevGroup),
        modelSearch,
      ),
    [decisionCatalogShown, decisionGroups, modelSearch],
  );

  const providerChips = useMemo(
    () =>
      buildProviderChips(apiModels, {
        includeFutureAgi: filteredFagiModels.length > 0,
        futureAgiCount: filteredFagiModels.length,
        includeDecisionModels: filteredDecisionModels.length > 0,
        decisionModelsCount: filteredDecisionModels.length,
      }).map((chip) => {
        if (chip.id === FUTURE_AGI_PROVIDER_CHIP) {
          return { ...chip, label: "Turing" };
        }
        if (chip.id === DECISION_PROVIDER_CHIP) {
          return { ...chip, label: "Decisions" };
        }
        return chip;
      }),
    [apiModels, filteredFagiModels.length, filteredDecisionModels.length],
  );

  const effectiveProvider = useMemo(() => {
    if (activeProvider === ALL_PROVIDER_CHIP) return ALL_PROVIDER_CHIP;
    return providerChips.some((chip) => chip.id === activeProvider)
      ? activeProvider
      : ALL_PROVIDER_CHIP;
  }, [activeProvider, providerChips]);

  const visibleFagiModels = useMemo(() => {
    if (
      effectiveProvider !== ALL_PROVIDER_CHIP &&
      effectiveProvider !== FUTURE_AGI_PROVIDER_CHIP
    ) {
      return [];
    }
    return filteredFagiModels;
  }, [effectiveProvider, filteredFagiModels]);

  const visibleDecisionModels = useMemo(() => {
    if (
      effectiveProvider !== ALL_PROVIDER_CHIP &&
      effectiveProvider !== DECISION_PROVIDER_CHIP
    ) {
      return [];
    }
    return filteredDecisionModels;
  }, [effectiveProvider, filteredDecisionModels]);

  const visibleApiModels = useMemo(() => {
    if (
      effectiveProvider === FUTURE_AGI_PROVIDER_CHIP ||
      effectiveProvider === DECISION_PROVIDER_CHIP
    ) {
      return [];
    }
    if (effectiveProvider === ALL_PROVIDER_CHIP) return apiModels;
    return apiModels.filter(
      (m) => getOptionProviderSlug(m) === effectiveProvider,
    );
  }, [effectiveProvider, apiModels]);

  const selectedApiModel = useMemo(
    () => apiModels.find((m) => isModelRowSelected(m, model)) || null,
    [apiModels, model],
  );

  const reasoningCaps = useMemo(
    () => resolveModelReasoningCapabilities(selectedApiModel || model),
    [selectedApiModel, model],
  );

  const thinkingVisible =
    showThinkingLevel !== undefined
      ? Boolean(showThinkingLevel)
      : Boolean(onReasoningEffortChange);

  // When Turing models aren't enabled, callers still seed `model` with
  // "turing_large". Drop it so the pill reads "Select model" instead of
  // preselecting something the backend would 402 on save. Gate on the
  // *confirmed* denial, not the loading-time lock, or we'd clear a legitimate
  // selection before capabilities resolve.
  useEffect(() => {
    if (fagiModelsDenied && FAGI_MODEL_VALUES.has(model)) onModelChange("");
  }, [fagiModelsDenied, model, onModelChange]);

  return (
    <Box
      sx={{ display: "flex", alignItems: "center", gap: 0.5, flexWrap: "wrap" }}
    >
      {/* ── Mode selector (left pill) — hidden in LLM-As-A-Judge ── */}
      {showMode && (
        <ButtonBase
          disabled={disabled}
          aria-label={`Evaluation mode: ${currentMode.label}`}
          aria-haspopup="menu"
          aria-expanded={Boolean(modeAnchor)}
          onClick={(e) => setModeAnchor(e.currentTarget)}
          sx={{
            minWidth: 0,
            textTransform: "none",
            display: "inline-flex",
            alignItems: "center",
            gap: 0.5,
            pl: 1,
            pr: 0.75,
            py: 0.4,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "6px",
            cursor: disabled ? "default" : "pointer",
            backgroundColor: "action.hover",
            "&:hover": disabled ? {} : { borderColor: "text.secondary" },
            "&:focus-visible": {
              outline: "2px solid",
              outlineColor: "primary.main",
              outlineOffset: 1,
            },
            // Not "all": that grows the focus ring from a dark 0 px outline.
            transition: "border-color 0.15s, background-color 0.15s",
          }}
        >
          <Iconify
            icon={currentMode.icon}
            width={13}
            sx={{ color: "text.secondary" }}
          />
          <Typography
            variant="body2"
            sx={{ fontSize: "11px", fontWeight: 500 }}
          >
            {currentMode.label}
          </Typography>
          <Iconify
            icon="solar:alt-arrow-down-linear"
            width={13}
            sx={{ color: "text.disabled" }}
          />
        </ButtonBase>
      )}

      {/* ── Model selector (right) ── */}
      <ButtonBase
        ref={modelPillRef}
        disabled={disabled}
        aria-label={`Evaluation model: ${modelDisplayName}`}
        aria-haspopup="menu"
        aria-expanded={Boolean(modelAnchor)}
        onClick={(e) => setModelAnchor(e.currentTarget)}
        sx={{
          minWidth: 0,
          textTransform: "none",
          display: "inline-flex",
          alignItems: "center",
          gap: 0.5,
          px: 1,
          py: 0.4,
          cursor: disabled ? "default" : "pointer",
          "&:hover": disabled ? {} : { opacity: 0.7 },
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "primary.main",
            outlineOffset: 1,
          },
          transition: "opacity 0.15s",
        }}
      >
        {model && (
          <ProviderLogo
            model={selectedApiModel || model}
            provider={
              FAGI_MODEL_VALUES.has(model)
                ? "future_agi"
                : selectedApiModel?.providers
            }
            size={14}
          />
        )}
        <Typography
          variant="body2"
          sx={{ fontSize: "11px", color: "text.secondary" }}
        >
          {modelDisplayName}
        </Typography>
        <Iconify
          icon="solar:alt-arrow-down-linear"
          width={13}
          sx={{ color: "text.disabled" }}
        />
      </ButtonBase>

      {/* ── Inline Thinking Level pill (reasoning-capable models only) ── */}
      {thinkingVisible && (
        <ThinkingLevelPill
          value={reasoningEffort}
          onChange={onReasoningEffortChange}
          levels={reasoningCaps.levels}
          supportsReasoning={reasoningCaps.supportsReasoning}
          modelName={modelDisplayName}
          disabled={disabled}
        />
      )}

      {/* ── + button + config chips (hidden when showPlus=false, e.g. LLM tab) ── */}
      {showPlus && (
        <IconButton
          size="small"
          disabled={disabled}
          aria-label="Configure evaluation"
          aria-haspopup="menu"
          aria-expanded={Boolean(plusAnchor)}
          onClick={(e) => setPlusAnchor(e.currentTarget)}
          sx={{
            border: "1px solid",
            borderColor: "divider",
          }}
        >
          <Iconify icon="solar:add-linear" width={13} />
        </IconButton>
      )}

      {/* ── Active config chips (only when + menu is available) ── */}
      {showPlus && useInternet && (
        <Chip
          size="small"
          icon={
            <Iconify icon="solar:global-linear" width={11} sx={{ ml: 0.5 }} />
          }
          label="Internet"
          disabled={isJevModel || disabled}
          onDelete={() => setUseInternet(false)}
          deleteIcon={DELETE_ICON}
          sx={CHIP_STYLES}
        />
      )}
      {showPlus &&
        !isJevModel &&
        activeSummary &&
        activeSummary !== "concise" && (
          <SummaryChip
            activeSummary={activeSummary}
            onClick={(e) => {
              setPlusAnchor(e.currentTarget);
              setPlusSubmenu("summary");
            }}
            onDelete={() => setActiveSummary("concise")}
          />
        )}
      {showPlus && !isJevModel && !activeSummary && (
        <Chip
          size="small"
          label="No summary"
          onClick={(e) => {
            setPlusAnchor(e.currentTarget);
            setPlusSubmenu("summary");
          }}
          onDelete={() => setActiveSummary("concise")}
          variant="outlined"
          sx={{
            cursor: "pointer",
            color: "text.secondary",
          }}
        />
      )}
      {showPlus &&
        activeConnectorIds.map((cId) => {
          const conn =
            connectors.find((c) => c.id === cId) || connectorsById[cId];
          const chipLabel = conn?.name || cId;
          const isVerified = Boolean(conn?.is_verified);
          return (
            <Chip
              key={cId}
              size="small"
              icon={
                <Box
                  sx={{
                    width: 7,
                    // eslint-disable-next-line no-restricted-syntax -- ds: status dot size
                    height: 7,
                    // eslint-disable-next-line no-restricted-syntax -- ds: status dot size
                    borderRadius: "50%",
                    ml: 0.5,
                    backgroundColor: isVerified
                      ? "status.success.solid"
                      : "text.disabled",
                  }}
                />
              }
              label={chipLabel}
              disabled={isJevModel || disabled}
              onDelete={() =>
                setActiveConnectorIds((p) => p.filter((x) => x !== cId))
              }
              deleteIcon={DELETE_ICON}
              sx={CHIP_STYLES}
            />
          );
        })}
      {showPlus && selectedKBs.length > 0 && (
        <Tooltip
          classes={{ tooltip: "ds-hovercard" }}
          arrow
          title={
            <Box sx={{ py: 0.25 }}>
              <Typography sx={{ fontSize: "11px", fontWeight: 600, mb: 0.5 }}>
                Knowledge Bases
              </Typography>
              {selectedKBs.map((kbId) => {
                const kb = knowledgeBases.find((k) => k.id === kbId);
                return (
                  <Typography key={kbId} sx={{ fontSize: "11px" }}>
                    • {kb?.name || "KB"}
                  </Typography>
                );
              })}
            </Box>
          }
        >
          <Chip
            size="small"
            icon={
              <Iconify icon="solar:book-linear" width={11} sx={{ ml: 0.5 }} />
            }
            label={`${selectedKBs.length} KB`}
            disabled={isJevModel || disabled}
            onClick={(e) => {
              setPlusAnchor(e.currentTarget);
              setPlusSubmenu("knowledge");
            }}
            onDelete={() => setSelectedKBs([])}
            deleteIcon={DELETE_ICON}
            sx={{ ...CHIP_STYLES, cursor: "pointer" }}
          />
        </Tooltip>
      )}
      {showPlus &&
        activeContextOptions.filter((o) => o !== "variables_only").length >
          0 && (
          <Tooltip
            classes={{ tooltip: "ds-hovercard" }}
            arrow
            title={
              <Box sx={{ py: 0.25 }}>
                <Typography sx={{ fontSize: "11px", fontWeight: 600, mb: 0.5 }}>
                  Data Injection
                </Typography>
                {activeContextOptions
                  .filter((o) => o !== "variables_only")
                  .map((optVal) => {
                    const opt = CONTEXT_OPTIONS.find((c) => c.value === optVal);
                    return (
                      <Typography key={optVal} sx={{ fontSize: "11px" }}>
                        • {opt?.label || optVal}
                      </Typography>
                    );
                  })}
              </Box>
            }
          >
            <Chip
              size="small"
              icon={
                <Iconify
                  icon="solar:layers-linear"
                  width={11}
                  sx={{ ml: 0.5 }}
                />
              }
              label={`+${activeContextOptions.filter((o) => o !== "variables_only").length} context`}
              disabled={isJevModel || disabled}
              onClick={(e) => {
                setPlusAnchor(e.currentTarget);
                setPlusSubmenu("injection");
              }}
              onDelete={() => setActiveContextOptions(["variables_only"])}
              deleteIcon={DELETE_ICON}
              sx={{ ...CHIP_STYLES, cursor: "pointer" }}
            />
          </Tooltip>
        )}

      {/* ══════ Mode Dropdown ══════ */}
      <Menu
        MenuListProps={{
          "aria-label": "Evaluation modes",
          disablePadding: true,
        }}
        open={Boolean(modeAnchor)}
        anchorEl={modeAnchor}
        onClose={() => setModeAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        transformOrigin={{ vertical: "top", horizontal: "left" }}
        slotProps={{
          paper: { sx: { minWidth: 240, borderRadius: "8px", p: 0.5 } },
        }}
      >
        {MODES.map((m) => (
          <MenuItem
            key={m.value}
            selected={m.value === effectiveMode}
            disabled={isJevModel && m.value !== "quick"}
            onClick={() => {
              setMode(m.value);
              setModeAnchor(null);
            }}
            sx={{ borderRadius: "6px", mx: 0.5, py: 0.75 }}
          >
            <Iconify
              icon={m.icon}
              width={18}
              sx={{
                mr: 1.5,
                color:
                  m.value === effectiveMode ? "primary.main" : "text.secondary",
              }}
            />
            <Box sx={{ flex: 1 }}>
              <Typography
                variant="body2"
                sx={{ fontSize: "11px", fontWeight: 500 }}
              >
                {m.label}
              </Typography>
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{ fontSize: "11px" }}
              >
                {isJevModel && m.value !== "quick"
                  ? `${typedModelName} runs in Quick mode only. Your previous mode is preserved.`
                  : m.description}
              </Typography>
            </Box>
            {m.value === effectiveMode && (
              <Iconify
                icon="solar:check-linear"
                width={14}
                sx={{ color: "primary.main", ml: 1 }}
              />
            )}
          </MenuItem>
        ))}
      </Menu>

      {/* ══════ Model Dropdown — two sections ══════ */}
      <Popover
        open={Boolean(modelAnchor)}
        anchorEl={modelAnchor}
        onClose={closeModelMenu}
        onKeyDown={(event) => handleMenuNavigation(event, closeModelMenu)}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        transformOrigin={{ vertical: "top", horizontal: "left" }}
        slotProps={{
          paper: {
            sx: {
              width: 360,
              maxWidth: "calc(100vw - 32px)",
              // Keep asynchronous results below decision rows from moving the
              // popover under a pointer gesture. MUI's paper maxHeight still
              // constrains this footprint to the viewport's 16px margins.
              height: 528,
              display: "flex",
              flexDirection: "column",
              overflow: "hidden",
              borderRadius: "8px",
              p: 0,
            },
          },
        }}
      >
        {/* Search: an inline field on the menu, not a box inside the box */}
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1,
            px: 1.5,
            height: 36,
            flexShrink: 0,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Iconify
            icon="solar:magnifer-linear"
            width={14}
            sx={{ color: "text.disabled", flexShrink: 0 }}
          />
          <InputBase
            fullWidth
            autoFocus
            placeholder="Search models..."
            inputProps={{ "aria-label": "Search models" }}
            value={modelSearch}
            onChange={(e) => setModelSearch(e.target.value)}
            sx={{ fontSize: 11, "& input": { p: 0 } }}
          />
        </Box>

        {/* Option A: Inline Provider Chips — single scroll container below */}
        <ProviderChipsBar
          chips={providerChips}
          activeId={effectiveProvider}
          onChange={setActiveProvider}
        />

        <Box
          role="menu"
          aria-label="Evaluation models"
          sx={{
            flex: 1,
            minHeight: 0,
            overflowY: "auto",
            scrollbarGutter: "stable",
          }}
          onScroll={(e) => {
            const { scrollTop, scrollHeight, clientHeight } = e.target;
            if (
              scrollHeight - scrollTop - clientHeight < 50 &&
              !isFetchingNextPage
            ) {
              fetchNextPage();
            }
          }}
        >
          {/* Section 1: Future AGI (Turing models only) */}
          {visibleFagiModels.length > 0 && (
            <>
              <PickerSectionLabel>Future AGI</PickerSectionLabel>
              {visibleFagiModels.map((m) => (
                <EvaluatorModelRow
                  key={m.value}
                  m={m}
                  selected={m.value === model}
                  locked={fagiModelsLocked}
                  lockedTooltip={FAGI_MODEL_LOCKED_TOOLTIP}
                  secondaryText={
                    fagiModelsLocked ? "Not enabled" : m.description
                  }
                  onSelect={() => selectModel(m.value)}
                />
              ))}
            </>
          )}

          {/* Section 2: Decision models (Jev + reviewed decision judges) */}
          {(effectiveProvider === ALL_PROVIDER_CHIP ||
            effectiveProvider === DECISION_PROVIDER_CHIP) && (
            <DecisionModelSection
              groups={visibleDecisionModels}
              model={model}
              search={modelSearch}
              outputType={outputType}
              choiceCount={choiceCount}
              jevLocked={jevModelsLocked}
              loading={decisionCatalog.isLoading}
              error={decisionCatalog.isError}
              hasCatalog={Boolean(decisionCatalog.data?.length)}
              onRetry={decisionCatalog.refetch}
              onSelect={selectModel}
              onAddKey={openKeysDrawer}
            />
          )}

          {/* Section 3: Your LLM Models (BYOK & Managed Credits) */}
          {(visibleApiModels.length > 0 ||
            (modelsLoading &&
              effectiveProvider !== FUTURE_AGI_PROVIDER_CHIP &&
              effectiveProvider !== DECISION_PROVIDER_CHIP)) && (
            <>
              <PickerSectionLabel>Your models</PickerSectionLabel>
              {noApiModelUsable && (
                <NoUsableModelNotice
                  creditsRoute={creditsRoute}
                  onLinkClick={() => setModelAnchor(null)}
                  sx={{ px: 1.5, pb: 0.5 }}
                />
              )}
              {visibleApiModels.map((m) => {
                // Rows funded by Future AGI credits need no provider key; BYOK
                // and pre-contract rows keep the is_available !== false gate.
                const {
                  selectable: available,
                  mode: credMode,
                  payerLabel,
                  needsProviderSetup,
                } = getModelEligibility(m, m.is_available !== false);
                const isManaged = available && credMode === "managed";
                const caption = !available
                  ? needsProviderSetup
                    ? addKeyHint(m.providers)
                    : "Model access unavailable. Refresh or choose another model."
                  : isManaged
                    ? m.providers
                    : payerLabel
                      ? [m.providers, payerLabel].filter(Boolean).join(" · ")
                      : m.providers;
                return (
                  <PickerRow
                    key={m.model_name}
                    icon={<ProviderLogo model={m} size={16} />}
                    label={m.model_name}
                    badge={
                      isManaged ? (
                        <StatusBadge
                          size="sm"
                          role="info"
                          dot={false}
                          label={payerLabel || "Future AGI credits"}
                        />
                      ) : null
                    }
                    meta={caption}
                    selected={isModelRowSelected(m, model)}
                    trailing={
                      !available
                        ? "key"
                        : isModelRowSelected(m, model)
                          ? "check"
                          : undefined
                    }
                    onClick={() => {
                      if (!available) {
                        // Open keys drawer for this model; close the picker
                        // so its backdrop doesn't cover the drawer.
                        if (needsProviderSetup) openKeysDrawer(m);
                        return;
                      }
                      selectModel(m.model_name);
                    }}
                  />
                );
              })}
              {(modelsLoading || isFetchingNextPage) && (
                <Box
                  sx={{ display: "flex", justifyContent: "center", py: 1.5 }}
                >
                  <CircularProgress size={18} />
                </Box>
              )}
            </>
          )}

          {/* Empty state */}
          {!modelsLoading &&
            !decisionCatalog.isLoading &&
            !decisionCatalog.isError &&
            visibleFagiModels.length === 0 &&
            visibleDecisionModels.length === 0 &&
            visibleApiModels.length === 0 && (
              <Typography
                sx={{
                  py: 3,
                  textAlign: "center",
                  fontSize: 11,
                  color: "text.disabled",
                }}
              >
                No models found
              </Typography>
            )}
        </Box>
      </Popover>

      {/* ══════ Plus Menu ══════ */}
      <Popover
        open={Boolean(plusAnchor)}
        anchorEl={plusAnchor}
        onClose={closePlusMenu}
        onKeyDown={(event) => handleMenuNavigation(event, closePlusMenu)}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        transformOrigin={{ vertical: "top", horizontal: "left" }}
        slotProps={{
          paper: { sx: { borderRadius: "8px", p: 0.5, display: "flex" } },
        }}
      >
        {/* Main menu */}
        <Box sx={{ minWidth: 220 }}>
          {/* Internet toggle */}
          <MenuItem
            autoFocus={!isJevModel && !disabled}
            disabled={isJevModel || disabled}
            onClick={() => setUseInternet((prev) => !prev)}
            sx={{ borderRadius: "6px", py: 1 }}
          >
            <Iconify
              icon="solar:global-linear"
              width={14}
              sx={{
                mr: 1.5,
                color: useInternet ? "primary.main" : "text.secondary",
              }}
            />
            <Box sx={{ flex: 1 }}>
              <Typography
                variant="body2"
                sx={{ fontSize: "11px", fontWeight: 500 }}
              >
                Use Internet
              </Typography>
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{ fontSize: "11px" }}
              >
                {isJevModel
                  ? `${typedModelName} does not support internet access through this setting. Your selection is preserved.`
                  : "Search the web during evaluation"}
              </Typography>
            </Box>
            <Box
              sx={{
                width: 32,
                height: 16,
                borderRadius: 8,
                position: "relative",
                backgroundColor: useInternet ? "primary.main" : "control.track",
                transition: "all 0.2s",
                flexShrink: 0,
              }}
            >
              <Box
                sx={{
                  width: 12,
                  height: 12,
                  borderRadius: "50%",
                  backgroundColor: useInternet
                    ? "primary.contrastText"
                    : "common.white",
                  position: "absolute",
                  top: 2,
                  left: useInternet ? 18 : 2,
                  transition: "left 0.2s",
                }}
              />
            </Box>
          </MenuItem>

          <Divider sx={{ my: 0.5 }} />

          {[
            // Offer Connectors whenever Gateway connections are available or
            // Falcon AI is allowed (settings management link stays gated on
            // Falcon AI capability below).
            ...(connectorsAvailable
              ? [
                  {
                    key: "connectors",
                    icon: "solar:widget-linear",
                    label: "Connectors",
                    desc: "Connect external tools to enhance evaluations.",
                  },
                ]
              : []),
            {
              key: "knowledge",
              icon: "solar:book-linear",
              label: "Knowledge Base",
              desc: "Add context from your knowledge bases",
            },
            {
              key: "injection",
              icon: "solar:layers-linear",
              label: "Data Injection",
              desc: "Control what data is included when running",
            },
            {
              key: "summary",
              icon: "solar:notes-linear",
              label: "Summary",
              desc: "Control how detailed or brief the evaluation output should be",
            },
          ]
            .filter(
              (item) =>
                (item.key !== "connectors" || connectorsAvailable) &&
                (!isJevModel || item.key !== "summary"),
            )
            .map((item) => (
              <MenuItem
                key={item.key}
                disabled={isJevModel || disabled}
                onClick={() =>
                  setPlusSubmenu(plusSubmenu === item.key ? null : item.key)
                }
                selected={plusSubmenu === item.key}
                sx={{ borderRadius: "6px", py: 1 }}
              >
                <Iconify
                  icon={item.icon}
                  width={18}
                  sx={{ mr: 1.5, color: "text.secondary" }}
                />
                <Box sx={{ flex: 1 }}>
                  <Typography
                    variant="body2"
                    sx={{ fontSize: "11px", fontWeight: 500 }}
                  >
                    {item.label}
                  </Typography>
                  <Typography
                    variant="caption"
                    color="text.secondary"
                    sx={{ fontSize: "11px" }}
                  >
                    {isJevModel
                      ? `${typedModelName} does not support ${item.key === "injection" ? "automatic context" : item.label.toLowerCase()}. Your selection is preserved.`
                      : item.desc}
                  </Typography>
                </Box>
                <Iconify
                  icon="solar:alt-arrow-right-linear"
                  width={14}
                  sx={{ color: "text.disabled" }}
                />
              </MenuItem>
            ))}
        </Box>

        {/* Submenu */}
        {plusSubmenu && !isJevModel && (
          <Box
            sx={{
              minWidth: 220,
              borderLeft: "1px solid",
              borderColor: "divider",
              pl: 0.5,
            }}
          >
            {plusSubmenu === "connectors" && connectorsAvailable && (
              <>
                {connectors.length > 3 && (
                  <Box sx={{ p: 1 }}>
                    <TextField
                      size="small"
                      fullWidth
                      placeholder="Search connectors"
                      value={connectorSearch}
                      onChange={(e) => setConnectorSearch(e.target.value)}
                      InputProps={{
                        startAdornment: (
                          <Iconify
                            icon="solar:magnifier-linear"
                            width={14}
                            sx={{ mr: 0.5, color: "text.disabled" }}
                          />
                        ),
                        sx: { fontSize: "11px", height: 30 },
                      }}
                    />
                  </Box>
                )}
                {filteredConnectors.length > 0 ? (
                  filteredConnectors.map((conn) => (
                    <MenuItem
                      key={conn.id}
                      onClick={() => handleToggleConnector(conn.id)}
                      sx={{
                        borderRadius: "6px",
                        py: 0.75,
                        gap: 1,
                        justifyContent: "space-between",
                      }}
                    >
                      <Box
                        sx={{ display: "flex", alignItems: "center", gap: 1 }}
                      >
                        <Box
                          sx={{
                            width: 8,
                            height: 8,
                            borderRadius: "50%",
                            backgroundColor: conn.is_verified
                              ? "status.success.solid"
                              : "text.disabled",
                          }}
                        />
                        <Typography variant="body2" sx={{ fontSize: "11px" }}>
                          {conn.name}
                        </Typography>
                      </Box>
                      {activeConnectorIds.includes(conn.id) && (
                        <Iconify
                          icon="solar:check-linear"
                          width={14}
                          sx={{ color: "primary.main" }}
                        />
                      )}
                    </MenuItem>
                  ))
                ) : (
                  <MenuItem disabled sx={{ py: 1 }}>
                    <Typography
                      sx={{
                        fontSize: 11,
                        fontStyle: "italic",
                        color: "text.disabled",
                      }}
                    >
                      No connectors configured
                    </Typography>
                  </MenuItem>
                )}
                {falconConnectorsAvailable && (
                  <>
                    <Divider sx={{ my: 0.5 }} />
                    <MenuItem
                      onClick={() => {
                        setPlusAnchor(null);
                        setPlusSubmenu(null);
                        navigate(paths.dashboard.gateway.connectors);
                      }}
                      sx={{ borderRadius: "6px", py: 0.75, gap: 1 }}
                    >
                      <Iconify
                        icon="solar:settings-linear"
                        width={14}
                        sx={{ color: "text.secondary" }}
                      />
                      <Typography variant="body2" sx={{ fontSize: "11px" }}>
                        Manage connectors
                      </Typography>
                    </MenuItem>
                  </>
                )}
              </>
            )}
            {/* ══ Knowledge Base submenu ══ */}
            {plusSubmenu === "knowledge" && (
              <Box
                sx={{ width: 360, maxHeight: 360, overflowY: "auto" }}
                onScroll={(e) => {
                  const { scrollTop, scrollHeight, clientHeight } = e.target;
                  if (
                    scrollHeight - scrollTop - clientHeight < 50 &&
                    hasNextKBPage &&
                    !isFetchingNextKBPage
                  ) {
                    fetchNextKBPage();
                  }
                }}
              >
                <Box
                  sx={{
                    position: "sticky",
                    top: 0,
                    zIndex: 1,
                    backgroundColor: "background.paper",
                    borderBottom: "1px solid",
                    borderColor: "divider",
                  }}
                >
                  <Box sx={{ px: 1, pt: 0.75, pb: 0.75 }}>
                    <TextField
                      size="small"
                      fullWidth
                      autoFocus
                      placeholder="Search knowledge bases..."
                      value={kbSearch}
                      onChange={(e) => setKbSearch(e.target.value)}
                      InputProps={{
                        startAdornment: (
                          <Iconify
                            icon="solar:magnifier-linear"
                            width={13}
                            sx={{ mr: 0.5, color: "text.disabled" }}
                          />
                        ),
                        sx: {
                          fontSize: (theme) => theme.typography.s2.fontSize,
                          height: 30,
                        },
                      }}
                    />
                  </Box>

                  {selectedKBs.length > 0 && (
                    <Box
                      sx={{
                        px: 1.25,
                        pb: 0.75,
                        display: "flex",
                        alignItems: "center",
                        justifyContent: "space-between",
                      }}
                    >
                      <Typography
                        variant="s3"
                        sx={{
                          fontWeight: "fontWeightSemiBold",
                          color: "text.secondary",
                          letterSpacing: "0.02em",
                        }}
                      >
                        {selectedKBs.length} selected
                      </Typography>
                      <ButtonBase
                        onClick={() => setSelectedKBs([])}
                        sx={{
                          typography: "s3",
                          fontWeight: "fontWeightSemiBold",
                          color: "primary.main",
                          "&:hover": { textDecoration: "underline" },
                        }}
                      >
                        Clear all
                      </ButtonBase>
                    </Box>
                  )}
                </Box>

                {knowledgeBases.length > 0 ? (
                  knowledgeBases.map((kb) => {
                    const kbId = kb.id;
                    const kbName = kb.name;
                    const isSelected = selectedKBs.includes(kbId);
                    return (
                      <MenuItem
                        key={kbId}
                        onClick={() =>
                          setSelectedKBs((prev) =>
                            isSelected
                              ? prev.filter((x) => x !== kbId)
                              : [...prev, kbId],
                          )
                        }
                        sx={{
                          borderRadius: "6px",
                          mx: 0.5,
                          py: 0.5,
                          gap: 1,
                          ...(isSelected && {
                            backgroundColor: "status.discovery.bg",
                          }),
                        }}
                      >
                        <Checkbox
                          size="small"
                          checked={isSelected}
                          tabIndex={-1}
                          disableRipple
                          inputProps={{ "aria-hidden": true }}
                          sx={{ p: 0, flexShrink: 0 }}
                        />
                        <Typography
                          variant="s2_1"
                          noWrap
                          sx={{
                            flex: 1,
                            fontWeight: isSelected
                              ? "fontWeightSemiBold"
                              : "fontWeightRegular",
                            color: isSelected
                              ? "text.primary"
                              : "text.secondary",
                          }}
                        >
                          {kbName}
                        </Typography>
                      </MenuItem>
                    );
                  })
                ) : kbLoading ? (
                  <KBSkeletonRows count={6} />
                ) : (
                  <Box sx={{ py: 2, px: 1.5, textAlign: "center" }}>
                    <Typography
                      sx={{ fontSize: 11, color: "text.disabled", mb: 1 }}
                    >
                      {kbSearch ? "No matches" : "No knowledge bases yet"}
                    </Typography>
                    <Chip
                      size="small"
                      icon={
                        <Iconify
                          icon="solar:arrow-right-up-linear"
                          width={11}
                        />
                      }
                      label="Create in Knowledge Base"
                      onClick={() => {
                        setPlusAnchor(null);
                        setPlusSubmenu(null);
                        navigate("/dashboard/knowledge");
                      }}
                      sx={{ cursor: "pointer" }}
                    />
                  </Box>
                )}
                {isFetchingNextKBPage && <KBSkeletonRows count={3} />}
              </Box>
            )}

            {/* ══ Data Injection submenu ══ */}
            {plusSubmenu === "injection" && (
              <Box>
                {CONTEXT_OPTIONS.filter(
                  (opt) =>
                    !(hideDatasetContextToggle && opt.value === "dataset_row"),
                ).map((opt) => {
                  const isActive = activeContextOptions.includes(opt.value);
                  return (
                    <MenuItem
                      key={opt.value}
                      onClick={() => {
                        setActiveContextOptions((prev) => {
                          if (opt.isDefault) {
                            // Clicking "variables_only" clears any active context.
                            return ["variables_only"];
                          }
                          // Single-select: clicking a non-default option replaces
                          // whatever was active. Clicking the already-active one
                          // toggles it off and reverts to variables_only.
                          if (prev.includes(opt.value)) {
                            return ["variables_only"];
                          }
                          return [opt.value];
                        });
                      }}
                      sx={{
                        borderRadius: "6px",
                        py: 0.6,
                        gap: 1,
                      }}
                    >
                      <Iconify
                        icon={opt.icon}
                        width={14}
                        sx={{
                          color: isActive ? "primary.main" : "text.disabled",
                          flexShrink: 0,
                        }}
                      />
                      <Box sx={{ flex: 1, minWidth: 0 }}>
                        <Typography
                          variant="body2"
                          sx={{
                            fontSize: "11px",
                            fontWeight: isActive ? 600 : 400,
                          }}
                        >
                          {opt.label}
                        </Typography>
                        <Typography
                          variant="caption"
                          sx={{
                            fontSize: "11px",
                            color: "text.disabled",
                            lineHeight: 1.2,
                            display: "block",
                          }}
                        >
                          {opt.desc}
                        </Typography>
                      </Box>
                      <Box
                        sx={{
                          width: 32,
                          height: 16,
                          borderRadius: 8,
                          position: "relative",
                          backgroundColor: isActive
                            ? "primary.main"
                            : "control.track",
                          transition: "all 0.2s",
                          flexShrink: 0,
                          cursor: "pointer",
                        }}
                      >
                        <Box
                          sx={{
                            width: 12,
                            height: 12,
                            borderRadius: "50%",
                            backgroundColor: "control.thumb",
                            position: "absolute",
                            top: 2,
                            left: isActive ? 18 : 2,
                            transition: "left 0.2s",
                          }}
                        />
                      </Box>
                    </MenuItem>
                  );
                })}
              </Box>
            )}
            {plusSubmenu === "summary" && (
              <SummarySubmenu
                activeSummary={activeSummary}
                onSelect={(val) => {
                  setActiveSummary(val);
                  setPlusSubmenu(null);
                  setPlusAnchor(null);
                }}
              />
            )}
          </Box>
        )}
      </Popover>
      {/* ══════ Keys Drawer ══════ */}
      <KeysDrawer
        open={Boolean(keysDrawerModel)}
        selectedModel={keysDrawerModel}
        onClose={closeKeysDrawer}
        onKeySaved={(provider) => {
          const pending = pendingModelRef.current;
          if (
            !pending ||
            disabled ||
            provider.toLowerCase() !== pending.providers?.toLowerCase() ||
            (isJevDecisionModel(pending.model_name) && jevModelsLocked)
          )
            return;
          selectModel(pending.selectionId || pending.model_name);
        }}
      />
</Box>
  );
};

ModelSelector.propTypes = {
  model: PropTypes.string.isRequired,
  onModelChange: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
  showMode: PropTypes.bool,
  showPlus: PropTypes.bool,
  mode: PropTypes.string,
  onModeChange: PropTypes.func,
  useInternet: PropTypes.bool,
  onUseInternetChange: PropTypes.func,
  activeSummary: PropTypes.string,
  onActiveSummaryChange: PropTypes.func,
  activeConnectorIds: PropTypes.arrayOf(PropTypes.string),
  onActiveConnectorIdsChange: PropTypes.func,
  selectedKBs: PropTypes.array,
  onSelectedKBsChange: PropTypes.func,
  activeContextOptions: PropTypes.arrayOf(PropTypes.string),
  onActiveContextOptionsChange: PropTypes.func,
  hideDatasetContextToggle: PropTypes.bool,
  openModelMenuSignal: PropTypes.number,
  outputType: PropTypes.string,
  choiceCount: PropTypes.number,
};

export default ModelSelector;
