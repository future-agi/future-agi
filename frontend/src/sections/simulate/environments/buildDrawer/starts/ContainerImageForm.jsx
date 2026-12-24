import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Collapse,
  FormControlLabel,
  MenuItem,
  Radio,
  RadioGroup,
  Select,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { paths } from "src/routes/paths";
import { myEnvironmentsListKey } from "src/api/simulate-environments/environments";
import {
  ACTIVE_IMAGE_WORLD_STORAGE_KEY,
  CONTAINER_IMAGE_PURPOSES,
  CONTAINER_IMAGE_RUNTIMES,
  PII_ACTION_OPTIONS,
  buildImageWorld,
  getImageWorld,
  inspectImageWorld,
  reviewImageWorld,
} from "src/api/simulate-environments/containerImageWorlds";
import { MODALITY } from "../../agentTypes";
import { BTN_SX, OUTLINED_BTN_SX, T12 } from "../drawerStyles";
import { Field, MONO } from "../forms/formBits";
import { QuietTag, StartCard, StartFooter } from "./startBits";
import {
  InspectionRefusalPanel,
  InspectionStepper,
  LooksRightToggle,
  PublishedWorldBanner,
  WhatWeDidntReadCard,
} from "./containerImageBits";
import {
  hasTagOnly,
  listOf,
  normalizeInspectionStages,
  parseInspectionFailure,
} from "./containerImageUtils";

const DIGEST_PINNED_RE = /^[^\s@]+@sha256:[0-9a-f]{64}$/;
const UPPERCASE_DIGEST_RE = /^[^\s@]+@sha256:[0-9a-fA-F]{64}$/;
const TAGGED_IMAGE_RE =
  /^(?:[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?(?::[0-9]{1,5})?\/)?[a-z0-9]+(?:[._-][a-z0-9]+)*(?:\/[a-z0-9]+(?:[._-][a-z0-9]+)*)*:[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$/;
const WORLD_SLUG_RE = /^[a-z][a-z0-9_]*$/;

const RUNTIME_LABEL_ID = "container-image-runtime-label";
const INPUT_MODALITY_LABEL_ID = "container-image-input-modality-label";

const AGENT_INPUT_MODALITY_OPTIONS = [
  { id: "auto", label: "Auto (detected)" },
  { id: "text", label: "Text / Chat" },
  { id: "ocr_document", label: MODALITY.ocr_document.label },
  { id: "speech_asr", label: MODALITY.speech_asr.label },
  { id: "multimodal_vqa", label: MODALITY.multimodal_vqa.label },
  { id: "procedural_sim", label: MODALITY.procedural_sim.label },
];

const AGENT_INPUT_MODALITY_IDS = new Set(
  AGENT_INPUT_MODALITY_OPTIONS.map((opt) => opt.id),
);

const SUPPORTED_AGENT_CONTRACT_PROTOCOLS = new Set([
  "http_alk_invoke",
  "http_multipart",
  "http_json",
]);

function isSupportedAgentContract(candidate) {
  return Boolean(
    candidate &&
      typeof candidate === "object" &&
      SUPPORTED_AGENT_CONTRACT_PROTOCOLS.has(candidate.protocol),
  );
}

function pickTopCandidateIndex(candidates) {
  if (!Array.isArray(candidates) || candidates.length === 0) return -1;
  let bestIdx = -1;
  let bestConf = -Infinity;
  for (let i = 0; i < candidates.length; i += 1) {
    if (!isSupportedAgentContract(candidates[i])) continue;
    const conf = Number(candidates[i]?.confidence ?? -1);
    if (bestIdx === -1 || conf > bestConf) {
      bestConf = conf;
      bestIdx = i;
    }
  }
  return bestIdx;
}

function formatContractHeadline(candidate) {
  if (!candidate || typeof candidate !== "object") return "Detected contract";
  if (
    candidate.protocol === "cli_subprocess" ||
    candidate.protocol === "subprocess"
  ) {
    if (Array.isArray(candidate.command) && candidate.command.length > 0) {
      return candidate.command.join(" ");
    }
    return "CLI entrypoint";
  }
  const method = candidate.method || "POST";
  const portPart = candidate.port ? `:${candidate.port}` : "";
  const pathPart = candidate.path || "/";
  return `${method} ${portPart}${pathPart}`;
}

function formatModalityLabel(modalityId) {
  if (!modalityId) return null;
  if (modalityId === "text") return "Text / Chat";
  return MODALITY[modalityId]?.label || modalityId;
}

const REVIEW_SECTION_META = [
  { key: "tables", label: "Tables" },
  { key: "tools", label: "Tools" },
  { key: "personal_data", label: "Personal data" },
  { key: "relationships", label: "Relationships" },
];

function resolvePiiAction(col) {
  const candidate = col.action || PII_ACTION_OPTIONS[0].id;
  return PII_ACTION_OPTIONS.some((opt) => opt.id === candidate)
    ? candidate
    : PII_ACTION_OPTIONS[0].id;
}

function readActiveWorldId() {
  try {
    return window.sessionStorage.getItem(ACTIVE_IMAGE_WORLD_STORAGE_KEY);
  } catch {
    return null;
  }
}

function writeActiveWorldId(id) {
  try {
    if (id) {
      window.sessionStorage.setItem(ACTIVE_IMAGE_WORLD_STORAGE_KEY, String(id));
    }
  } catch {
    // Ignore storage quota / privacy mode errors.
  }
}

function clearActiveWorldId() {
  try {
    window.sessionStorage.removeItem(ACTIVE_IMAGE_WORLD_STORAGE_KEY);
  } catch {
    // Ignore storage errors.
  }
}

function resolveInitialRuntime(candidate) {
  if (candidate && CONTAINER_IMAGE_RUNTIMES.some((rt) => rt.id === candidate)) {
    return candidate;
  }
  return CONTAINER_IMAGE_RUNTIMES[0].id;
}

/**
 * Flow for building a hosted environment from a digest-pinned container image:
 * 1. Inspect the image in an isolated sandbox (staged progress + refusal states)
 * 2-5. Review Tables, Tools, Personal data (with per-column PII action),
 *      Relationships, and "What we didn't read"
 * 6. Build environment -> opens the live EnvironmentWorkspace (proves, seals, and
 *    authors starter scenarios in E2B).
 */
export default function ContainerImageForm({
  item,
  onBusyChange,
  initialWorldName,
  initialRuntime,
}) {
  const presetName = initialWorldName ?? item?.initialWorldName ?? "";
  const presetRuntime = resolveInitialRuntime(
    initialRuntime ?? item?.initialRuntime,
  );
  const skipResume = Boolean(presetName);

  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const publishedBannerRef = useRef(null);
  const [imageRef, setImageRef] = useState("");
  const [purpose, setPurpose] = useState("world");
  const [inputModality, setInputModality] = useState("auto");
  const [selectedCandidateIndex, setSelectedCandidateIndex] = useState(-1);
  const [runtime, setRuntime] = useState(presetRuntime);
  const [worldName, setWorldName] = useState(presetName);
  const [showCredentials, setShowCredentials] = useState(false);
  const [registryUsername, setRegistryUsername] = useState("");
  const [registryToken, setRegistryToken] = useState("");
  const [showSuppliedArtifacts, setShowSuppliedArtifacts] = useState(false);
  const [suppliedOpenapi, setSuppliedOpenapi] = useState("");
  const [suppliedSchemaSql, setSuppliedSchemaSql] = useState("");
  const [suppliedMcpTools, setSuppliedMcpTools] = useState("");
  const [world, setWorld] = useState(null);
  const [resuming, setResuming] = useState(
    () => !skipResume && Boolean(readActiveWorldId()),
  );
  const [inspecting, setInspecting] = useState(false);
  const [inspectFailure, setInspectFailure] = useState(null);
  const [reviewingSection, setReviewingSection] = useState(null);
  const [reviewError, setReviewError] = useState(null);
  const [building, setBuilding] = useState(false);
  const [buildError, setBuildError] = useState(null);

  const busy = Boolean(resuming || inspecting || reviewingSection || building);

  useEffect(() => {
    onBusyChange?.(busy);
  }, [busy, onBusyChange]);

  useEffect(() => () => onBusyChange?.(false), [onBusyChange]);

  useEffect(() => {
    if (skipResume) return undefined;
    const activeId = readActiveWorldId();
    if (!activeId) return undefined;
    let cancelled = false;
    getImageWorld(activeId)
      .then((data) => {
        if (cancelled) return;
        setWorld(data);
        setImageRef(data.image_ref || "");
        setRuntime(resolveInitialRuntime(data.runtime));
        setWorldName(data.name || "");
        const resumedPurpose = data.purpose === "agent" ? "agent" : "world";
        setPurpose(resumedPurpose);
        if (resumedPurpose === "agent") {
          const candidates = Array.isArray(data.agent_contract_candidates)
            ? data.agent_contract_candidates
            : [];
          const topIdx = pickTopCandidateIndex(candidates);
          setSelectedCandidateIndex(topIdx);
          const detected =
            topIdx >= 0 ? candidates[topIdx]?.detected_input_modality : null;
          if (
            data.input_modality &&
            AGENT_INPUT_MODALITY_IDS.has(data.input_modality)
          ) {
            setInputModality(data.input_modality);
          } else if (detected && AGENT_INPUT_MODALITY_IDS.has(detected)) {
            setInputModality(detected);
          } else {
            setInputModality("auto");
          }
        }
        if (data.status === "published") {
          clearActiveWorldId();
        }
      })
      .catch(() => {
        if (!cancelled) clearActiveWorldId();
      })
      .finally(() => {
        if (!cancelled) setResuming(false);
      });
    return () => {
      cancelled = true;
    };
  }, [skipResume]);

  const isPublished = world?.status === "published";
  const isBuilding = world?.status === "building";
  const isLocked = isPublished || (isBuilding && Boolean(world?.design_job_id));

  useEffect(() => {
    if (!isPublished) return;
    publishedBannerRef.current?.scrollIntoView?.({ block: "nearest" });
    publishedBannerRef.current?.focus?.({ preventScroll: true });
  }, [isPublished]);

  const clearInspectedWorld = () => {
    if (world) {
      setWorld(null);
      clearActiveWorldId();
    }
    setSelectedCandidateIndex(-1);
    setInspectFailure(null);
    setReviewError(null);
    setBuildError(null);
  };

  const trimmedImage = imageRef.trim();
  const tagOnlyImage =
    Boolean(trimmedImage) &&
    hasTagOnly(trimmedImage) &&
    TAGGED_IMAGE_RE.test(trimmedImage);
  const imageInvalid =
    Boolean(trimmedImage) &&
    !DIGEST_PINNED_RE.test(trimmedImage) &&
    !tagOnlyImage;
  const uppercaseDigest =
    imageInvalid && UPPERCASE_DIGEST_RE.test(trimmedImage);
  const imageErrorMessage = !imageInvalid
    ? null
    : uppercaseDigest
      ? "Digest must use lowercase hex characters (sha256:…)"
      : "Enter a digest-pinned image reference (ghcr.io/acme/returns-desk@sha256:…) or a tagged reference (ghcr.io/acme/returns-desk:v1.2).";

  const trimmedName = worldName.trim();
  const nameInvalid = Boolean(trimmedName) && !WORLD_SLUG_RE.test(trimmedName);
  const canInspect =
    Boolean(trimmedImage) && !imageInvalid && !nameInvalid && !busy;

  const isAgentMode = purpose === "agent";
  const agentCandidates = Array.isArray(world?.agent_contract_candidates)
    ? world.agent_contract_candidates
    : [];
  const rawSelectedAgentContract =
    isAgentMode &&
    selectedCandidateIndex >= 0 &&
    selectedCandidateIndex < agentCandidates.length
      ? agentCandidates[selectedCandidateIndex]
      : null;
  const selectedAgentContract = isSupportedAgentContract(
    rawSelectedAgentContract,
  )
    ? rawSelectedAgentContract
    : null;

  const missingReviewLabels = world
    ? REVIEW_SECTION_META.filter((s) => !world.reviews?.[s.key]).map(
        (s) => s.label,
      )
    : [];
  const reviewedCount = world
    ? REVIEW_SECTION_META.length - missingReviewLabels.length
    : 0;
  const allReviewed = Boolean(world) && missingReviewLabels.length === 0;
  const remainingReviewLine = missingReviewLabels.length
    ? `Tick Looks right on ${listOf(missingReviewLabels)} first (${reviewedCount} of ${REVIEW_SECTION_META.length} reviewed).`
    : "";

  const inspectionStages = normalizeInspectionStages({
    stages: world?.stages || inspectFailure?.stages || null,
    failedStage: inspectFailure?.failedStage || null,
    inspecting,
    inspected: Boolean(world),
  });

  const handleInspect = async () => {
    if (!canInspect) return;
    const token = registryToken.trim();
    const auth = token
      ? { username: registryUsername.trim(), token }
      : undefined;

    setInspecting(true);
    setInspectFailure(null);
    setReviewError(null);
    setBuildError(null);
    try {
      const requestPayload = {
        image_ref: trimmedImage,
        runtime,
        name: trimmedName || undefined,
      };
      if (isAgentMode) {
        requestPayload.purpose = "agent";
        if (inputModality !== "auto") {
          requestPayload.input_modality = inputModality;
        }
      }
      if (auth) {
        requestPayload.registry_auth = auth;
      }
      if (suppliedOpenapi.trim()) {
        requestPayload.openapi_spec = suppliedOpenapi;
      }
      if (suppliedSchemaSql.trim()) {
        requestPayload.schema_sql = suppliedSchemaSql;
      }
      if (suppliedMcpTools.trim()) {
        requestPayload.mcp_tools = suppliedMcpTools;
      }
      const response = await inspectImageWorld(requestPayload);
      setWorld(response);
      if (response?.image_ref) {
        setImageRef(response.image_ref);
      }
      if (isAgentMode || response?.purpose === "agent") {
        const candidates = Array.isArray(response?.agent_contract_candidates)
          ? response.agent_contract_candidates
          : [];
        const topIdx = pickTopCandidateIndex(candidates);
        setSelectedCandidateIndex(topIdx);
        if (inputModality === "auto" && topIdx >= 0) {
          const detected = candidates[topIdx]?.detected_input_modality;
          if (detected && AGENT_INPUT_MODALITY_IDS.has(detected)) {
            setInputModality(detected);
          }
        }
      }
      writeActiveWorldId(response.id);
      setShowCredentials(false);
    } catch (err) {
      setWorld(null);
      clearActiveWorldId();
      setInspectFailure(parseInspectionFailure(err));
    } finally {
      // Clear ephemeral credentials immediately after inspect succeeds or fails.
      setRegistryUsername("");
      setRegistryToken("");
      setInspecting(false);
    }
  };

  const handleReviewToggle = async (section, approved) => {
    if (!world?.id || busy) return;
    setReviewingSection(section);
    setReviewError(null);
    try {
      const updated = await reviewImageWorld(world.id, { section, approved });
      setWorld(updated);
    } catch (err) {
      setReviewError(errorMessage(err));
    } finally {
      setReviewingSection(null);
    }
  };

  const handlePersonalDataActionChange = async (colKey, nextAction) => {
    if (!world?.id || busy || isLocked) return;
    const nextActions = Object.fromEntries(
      (world.personal_data || []).map((col) => {
        const key = `${col.table}.${col.column}`;
        return [key, key === colKey ? nextAction : resolvePiiAction(col)];
      }),
    );
    setReviewingSection("personal_data");
    setReviewError(null);
    try {
      const updated = await reviewImageWorld(world.id, {
        section: "personal_data",
        approved: Boolean(world.reviews?.personal_data),
        personal_data_actions: nextActions,
      });
      setWorld(updated);
    } catch (err) {
      setReviewError(errorMessage(err));
    } finally {
      setReviewingSection(null);
    }
  };

  const handleBuild = async () => {
    if (!world?.id || !allReviewed || nameInvalid || busy || isLocked) return;
    setBuilding(true);
    setBuildError(null);
    try {
      let buildPayload;
      if (isAgentMode) {
        buildPayload = {
          purpose: "agent",
          input_modality: inputModality,
        };
        if (trimmedName) {
          buildPayload.name = trimmedName;
        }
        if (selectedAgentContract) {
          buildPayload.agent_contract = selectedAgentContract;
        }
      } else {
        buildPayload = trimmedName ? { name: trimmedName } : {};
      }
      const created = await buildImageWorld(world.id, buildPayload);
      queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() });
      navigate(
        paths.dashboard.simulate.environments.detail(created.job.job_id),
      );
    } catch (err) {
      setBuildError(errorMessage(err));
      setBuilding(false);
    }
  };

  const handleOpenEnvironment = () => {
    if (!world?.design_job_id) return;
    navigate(paths.dashboard.simulate.environments.detail(world.design_job_id));
  };

  const handleReinspectNewDigest = () => {
    const keepName = world?.name || worldName;
    const keepRuntime = resolveInitialRuntime(world?.runtime || runtime);
    setWorldName(keepName);
    setRuntime(keepRuntime);
    setImageRef("");
    setWorld(null);
    clearActiveWorldId();
    setInspectFailure(null);
    setReviewError(null);
    setBuildError(null);
    setRegistryUsername("");
    setRegistryToken("");
    setShowCredentials(false);
    setSuppliedOpenapi("");
    setSuppliedSchemaSql("");
    setSuppliedMcpTools("");
    setShowSuppliedArtifacts(false);
  };

  const handleSuppliedFile = (setter) => async (event) => {
    const file = event.target.files?.[0];
    if (!file) return;
    const text = await file.text();
    setter(text);
    clearInspectedWorld();
    event.target.value = "";
  };

  const footerDisabled =
    !world || !allReviewed || nameInvalid || busy || isLocked;

  let footerHint = isAgentMode
    ? "The image is never started during inspection; confirm the detected agent contract, input modality, and review checks before building."
    : "The image is never started; unsupported or empty images are refused, not guessed at.";
  if (isPublished) {
    footerHint =
      "Published as a private environment release in your organization.";
  } else if (isBuilding) {
    footerHint = "This environment is building in your workspace.";
  } else if (nameInvalid) {
    footerHint =
      "Fix the world name format before building (lowercase letters, numbers, and underscores).";
  } else if (world && !allReviewed) {
    footerHint = `Next: ${remainingReviewLine.charAt(0).toLowerCase()}${remainingReviewLine.slice(1)}`;
  } else if (isAgentMode && world && allReviewed) {
    footerHint =
      "Ready to build an evaluation environment targeting the agent in this image.";
  } else if (world && allReviewed) {
    footerHint =
      "Building proves it resets and grades (4 checks) and writes starter scenarios.";
  }

  return (
    <Box sx={{ display: "flex", flexDirection: "column", minHeight: "100%" }}>
      <Stack spacing={2.25} sx={{ p: 2.5, flex: 1 }}>
        {isPublished && (
          <Stack spacing={1}>
            <PublishedWorldBanner
              ref={publishedBannerRef}
              world={world}
              onReinspect={handleReinspectNewDigest}
            />
            {world.design_job_id && (
              <Box>
                <Button
                  size="small"
                  variant="outlined"
                  onClick={handleOpenEnvironment}
                  sx={OUTLINED_BTN_SX}
                >
                  Open environment
                </Button>
              </Box>
            )}
          </Stack>
        )}

        {isBuilding && world?.design_job_id && (
          <Alert
            severity="info"
            action={
              <Button variant="outlined"
                size="small"
                color="inherit"
                onClick={handleOpenEnvironment}
              >
                Open environment
              </Button>
            }
          >
            This environment is currently building in your workspace.
          </Alert>
        )}

        {!isLocked && world?.status === "inspected" && world?.design_job_id && (
          <Alert
            severity="warning"
            action={
              <Button
                variant="outlined"
                size="small"
                color="inherit"
                onClick={handleOpenEnvironment}
              >
                Last build stopped — open it
              </Button>
            }
          >
            The previous build did not finish. Open it to continue, or start a
            new build below.
          </Alert>
        )}

        {/* Step 1: The image */}
        <StartCard
          title="1. The image"
          subtitle="Read-only metadata inspection: only table schemas and tool definitions are stored — no row values or secrets."
        >
          <Stack spacing={1.75} sx={{ p: 2 }}>
            <Box data-testid="container-image-purpose-toggle">
              <Typography
                sx={{ ...T12, fontWeight: 600, display: "block", mb: 0.75 }}
              >
                How should we use this container image?
              </Typography>
              <RadioGroup
                aria-label="Container image purpose"
                name="container-image-purpose"
                value={purpose}
                onChange={(e) => {
                  const next = e.target.value === "agent" ? "agent" : "world";
                  setPurpose(next);
                  setInputModality("auto");
                  clearInspectedWorld();
                }}
              >
                <Stack spacing={1}>
                  {CONTAINER_IMAGE_PURPOSES.map((opt) => {
                    const selected = purpose === opt.id;
                    return (
                      <Box
                        key={opt.id}
                        sx={{
                          px: 1.25,
                          py: 0.75,
                          borderRadius: "6px",
                          border: "1px solid",
                          borderColor: selected ? "primary.main" : "divider",
                          bgcolor: selected ? "action.selected" : "transparent",
                        }}
                      >
                        <FormControlLabel
                          value={opt.id}
                          disabled={busy}
                          control={<Radio size="small" sx={{ py: 0.25 }} />}
                          label={
                            <Box sx={{ ml: 0.25 }}>
                              <Typography sx={{ ...T12, fontWeight: 600 }}>
                                {opt.label}
                              </Typography>
                              <Typography
                                sx={{ ...T12, color: "text.secondary" }}
                              >
                                {opt.description}
                              </Typography>
                            </Box>
                          }
                          sx={{
                            m: 0,
                            alignItems: "flex-start",
                            width: "100%",
                          }}
                        />
                      </Box>
                    );
                  })}
                </Stack>
              </RadioGroup>
            </Box>

            <Field
              label="Image"
              required
              mono
              disabled={busy}
              value={imageRef}
              onChange={(val) => {
                setImageRef(val);
                clearInspectedWorld();
              }}
              placeholder="ghcr.io/acme/returns-desk:v1.2 or …@sha256:..."
              error={imageErrorMessage}
              helper={
                tagOnlyImage
                  ? "We'll pin this tag to its current digest."
                  : "Enter a pinned @sha256:… digest or a :tag (pinned to its current digest during inspection)."
              }
            />
            <Box>
              <Typography
                component="label"
                id={RUNTIME_LABEL_ID}
                sx={{ ...T12, fontWeight: 600, display: "block", mb: 0.5 }}
              >
                Runtime
              </Typography>
              <Select
                size="small"
                fullWidth
                labelId={RUNTIME_LABEL_ID}
                value={runtime}
                disabled={busy}
                onChange={(e) => {
                  setRuntime(e.target.value);
                  clearInspectedWorld();
                }}
                sx={{
                  "& .MuiSelect-select": {
                    py: 0.75,
                    px: 1,
                    minHeight: "unset",
                    ...T12,
                  },
                }}
              >
                {CONTAINER_IMAGE_RUNTIMES.map((rt) => (
                  <MenuItem key={rt.id} value={rt.id} sx={T12}>
                    {rt.label}
                  </MenuItem>
                ))}
              </Select>
            </Box>
            <Field
              label={
                isAgentMode
                  ? "Environment name (optional)"
                  : "World name (optional)"
              }
              disabled={busy}
              value={worldName}
              onChange={(val) => {
                setWorldName(val);
              }}
              placeholder="returns_desk"
              error={
                nameInvalid
                  ? "Use lowercase letters, numbers, and underscores, starting with a letter (e.g. returns_desk)."
                  : null
              }
              helper="Defaults to the image repository name if left blank."
            />

            {isAgentMode && (
              <Box data-testid="container-image-input-modality-section">
                <Typography
                  component="label"
                  id={INPUT_MODALITY_LABEL_ID}
                  sx={{ ...T12, fontWeight: 600, display: "block", mb: 0.5 }}
                >
                  Input modality
                </Typography>
                <Select
                  size="small"
                  fullWidth
                  labelId={INPUT_MODALITY_LABEL_ID}
                  value={inputModality}
                  disabled={busy || isLocked}
                  onChange={(e) => setInputModality(e.target.value)}
                  sx={{
                    "& .MuiSelect-select": {
                      py: 0.75,
                      px: 1,
                      minHeight: "unset",
                      ...T12,
                    },
                  }}
                >
                  {AGENT_INPUT_MODALITY_OPTIONS.map((opt) => (
                    <MenuItem key={opt.id} value={opt.id} sx={T12}>
                      {opt.label}
                    </MenuItem>
                  ))}
                </Select>
                <Typography
                  sx={{ ...T12, color: "text.secondary", mt: 0.5 }}
                >
                  Auto pre-selects the modality detected from the agent&apos;s
                  contract; choose an override if needed.
                </Typography>
              </Box>
            )}

            {/* Optional collapsible read-only registry credentials */}
            {!inspectFailure?.needsRegistryAuth && (
              <Box>
                <Button
                  size="small"
                  color="inherit"
                  disabled={busy}
                  aria-expanded={showCredentials}
                  onClick={() => setShowCredentials((prev) => !prev)}
                  startIcon={
                    <Iconify
                      icon={
                        showCredentials
                          ? "solar:alt-arrow-up-linear"
                          : "solar:alt-arrow-down-linear"
                      }
                      width={13}
                    />
                  }
                  sx={{
                    ...BTN_SX,
                    px: 0.5,
                    color: "text.secondary",
                  }}
                >
                  Private registry credentials (read-only)
                </Button>
                <Collapse in={showCredentials} unmountOnExit>
                  <Stack
                    spacing={1.25}
                    sx={{
                      mt: 1,
                      p: 1.5,
                      border: "1px solid",
                      borderColor: "divider",
                      borderRadius: "6px",
                      bgcolor: "action.hover",
                    }}
                  >
                    <Stack
                      direction={{ xs: "column", sm: "row" }}
                      spacing={1.25}
                    >
                      <Field
                        label="Registry username"
                        disabled={busy}
                        value={registryUsername}
                        onChange={setRegistryUsername}
                        placeholder="ci-readonly"
                        sx={{ flex: 1 }}
                      />
                      <Field
                        label="Read-only token"
                        required
                        type="password"
                        disabled={busy}
                        value={registryToken}
                        onChange={setRegistryToken}
                        placeholder="ghp_... or registry token"
                        sx={{ flex: 1 }}
                      />
                    </Stack>
                    <Typography sx={{ ...T12, color: "text.secondary" }}>
                      Used once to inspect the image; never saved or written to
                      logs.
                    </Typography>
                  </Stack>
                </Collapse>
              </Box>
            )}

            {/* Optional collapsible customer-supplied spec / schema / MCP tools */}
            <Box>
              <Button
                size="small"
                color="inherit"
                disabled={busy}
                aria-expanded={showSuppliedArtifacts}
                onClick={() => setShowSuppliedArtifacts((prev) => !prev)}
                startIcon={
                  <Iconify
                    icon={
                      showSuppliedArtifacts
                        ? "solar:alt-arrow-up-linear"
                        : "solar:alt-arrow-down-linear"
                    }
                    width={13}
                  />
                }
                sx={{
                  ...BTN_SX,
                  px: 0.5,
                  color: "text.secondary",
                }}
              >
                Supply OpenAPI, schema, or MCP tools (optional)
              </Button>
              <Collapse in={showSuppliedArtifacts} unmountOnExit>
                <Stack
                  spacing={1.25}
                  sx={{
                    mt: 1,
                    p: 1.5,
                    border: "1px solid",
                    borderColor: "divider",
                    borderRadius: "6px",
                    bgcolor: "action.hover",
                  }}
                >
                  <Typography sx={{ ...T12, color: "text.secondary" }}>
                    For apps that generate specs at runtime (e.g. FastAPI,
                    Express, Nest). Supplied artifacts are labelled as{" "}
                    <strong>Supplied</strong> in review and sealed release
                    metadata.
                  </Typography>
                  <Box>
                    <Stack
                      direction="row"
                      justifyContent="space-between"
                      alignItems="center"
                      sx={{ mb: 0.5 }}
                    >
                      <Typography sx={{ ...T12, fontWeight: 600 }}>
                        OpenAPI spec (JSON or YAML)
                      </Typography>
                      <Button
                        component="label"
                        size="small"
                        variant="outlined"
                        disabled={busy}
                        sx={{ ...T12, minWidth: 0, py: 0 }}
                      >
                        Upload file
                        <input
                          type="file"
                          hidden
                          accept=".json,.yaml,.yml"
                          aria-label="Upload OpenAPI spec"
                          onChange={handleSuppliedFile(setSuppliedOpenapi)}
                        />
                      </Button>
                    </Stack>
                    <Field
                      label="Supplied OpenAPI spec"
                      mono
                      multiline
                      minRows={2}
                      disabled={busy}
                      value={suppliedOpenapi}
                      onChange={(val) => {
                        setSuppliedOpenapi(val);
                        clearInspectedWorld();
                      }}
                      placeholder="Paste openapi.json / openapi.yaml or upload above"
                    />
                  </Box>
                  <Box>
                    <Stack
                      direction="row"
                      justifyContent="space-between"
                      alignItems="center"
                      sx={{ mb: 0.5 }}
                    >
                      <Typography sx={{ ...T12, fontWeight: 600 }}>
                        SQL schema dump (DDL only)
                      </Typography>
                      <Button
                        component="label"
                        size="small"
                        variant="outlined"
                        disabled={busy}
                        sx={{ ...T12, minWidth: 0, py: 0 }}
                      >
                        Upload file
                        <input
                          type="file"
                          hidden
                          accept=".sql"
                          aria-label="Upload SQL schema dump"
                          onChange={handleSuppliedFile(setSuppliedSchemaSql)}
                        />
                      </Button>
                    </Stack>
                    <Field
                      label="Supplied SQL schema"
                      mono
                      multiline
                      minRows={2}
                      disabled={busy}
                      value={suppliedSchemaSql}
                      onChange={(val) => {
                        setSuppliedSchemaSql(val);
                        clearInspectedWorld();
                      }}
                      placeholder="Paste pg_dump --schema-only / schema.sql or upload above"
                    />
                  </Box>
                  <Box>
                    <Stack
                      direction="row"
                      justifyContent="space-between"
                      alignItems="center"
                      sx={{ mb: 0.5 }}
                    >
                      <Typography sx={{ ...T12, fontWeight: 600 }}>
                        MCP tools list (JSON)
                      </Typography>
                      <Button
                        component="label"
                        size="small"
                        variant="outlined"
                        disabled={busy}
                        sx={{ ...T12, minWidth: 0, py: 0 }}
                      >
                        Upload file
                        <input
                          type="file"
                          hidden
                          accept=".json"
                          aria-label="Upload MCP tools JSON"
                          onChange={handleSuppliedFile(setSuppliedMcpTools)}
                        />
                      </Button>
                    </Stack>
                    <Field
                      label="Supplied MCP tools"
                      mono
                      multiline
                      minRows={2}
                      disabled={busy}
                      value={suppliedMcpTools}
                      onChange={(val) => {
                        setSuppliedMcpTools(val);
                        clearInspectedWorld();
                      }}
                      placeholder='Paste MCP tools/list JSON ({"tools": [...]}) or upload above'
                    />
                  </Box>
                </Stack>
              </Collapse>
            </Box>

            <Stack direction="row" alignItems="center" spacing={1.5}>
              <Button
                size="small"
                variant={world ? "outlined" : "contained"}
                color="primary"
                disabled={!canInspect}
                onClick={handleInspect}
                sx={world ? OUTLINED_BTN_SX : BTN_SX}
              >
                {world ? "Inspect again" : "Inspect image"}
              </Button>
              {inspecting && (
                <Stack direction="row" alignItems="center" spacing={1}>
                  <CircularProgress size={14} thickness={5} />
                  <Typography sx={{ ...T12, color: "text.secondary" }}>
                    Reading the image&apos;s files (the image is never started)…
                  </Typography>
                </Stack>
              )}
              {resuming && (
                <Stack direction="row" alignItems="center" spacing={1}>
                  <CircularProgress size={14} thickness={5} />
                  <Typography sx={{ ...T12, color: "text.secondary" }}>
                    Restoring your last image inspection…
                  </Typography>
                </Stack>
              )}
            </Stack>

            {inspectionStages.length > 0 && (
              <InspectionStepper stages={inspectionStages} />
            )}

            {inspectFailure && (
              <InspectionRefusalPanel
                failure={inspectFailure}
                busy={busy}
                registryUsername={registryUsername}
                registryToken={registryToken}
                onRegistryUsernameChange={setRegistryUsername}
                onRegistryTokenChange={setRegistryToken}
                onRetry={handleInspect}
                onRetryWithAuth={handleInspect}
              />
            )}
          </Stack>
        </StartCard>

        {reviewError && <Alert severity="error">{reviewError}</Alert>}

        {world && isAgentMode && (
          <>
            {/* Step 2 (Agent mode): Detected agent contract candidates */}
            <StartCard
              title={`2. Detected agent contract (${agentCandidates.length})`}
              subtitle="Select the invocation contract the harness will use to call the agent inside this image."
            >
              <Box data-testid="agent-contract-candidates-card">
                {agentCandidates.length === 0 ? (
                  <Typography
                    sx={{ ...T12, color: "text.secondary", px: 2, py: 1.5 }}
                  >
                    No invocation contract candidates were automatically
                    detected. You can still build or supply an OpenAPI spec
                    above and re-inspect.
                  </Typography>
                ) : (
                  <RadioGroup
                    aria-label="Detected agent contract"
                    name="agent-contract-candidate"
                    value={
                      selectedCandidateIndex >= 0
                        ? String(selectedCandidateIndex)
                        : ""
                    }
                    onChange={(e) => {
                      const nextIdx = Number(e.target.value);
                      if (
                        !Number.isNaN(nextIdx) &&
                        isSupportedAgentContract(agentCandidates[nextIdx])
                      ) {
                        setSelectedCandidateIndex(nextIdx);
                      }
                    }}
                  >
                    {agentCandidates.map((candidate, idx) => {
                      const supported = isSupportedAgentContract(candidate);
                      const headline = formatContractHeadline(candidate);
                      const confPct = Math.round(
                        Number(candidate.confidence || 0) * 100,
                      );
                      const modalityLabel = formatModalityLabel(
                        candidate.detected_input_modality,
                      );
                      return (
                        <Box
                          key={`${candidate.protocol}-${candidate.path || ""}-${candidate.port || ""}-${idx}`}
                          data-testid={`agent-contract-candidate-${idx}`}
                          sx={{
                            px: 2,
                            py: 1,
                            borderTop: idx ? "1px solid" : "none",
                            borderColor: "divider",
                            opacity: supported ? 1 : 0.65,
                          }}
                        >
                          <FormControlLabel
                            value={String(idx)}
                            disabled={busy || isLocked || !supported}
                            control={<Radio size="small" sx={{ py: 0.25 }} />}
                            label={
                              <Stack spacing={0.5} sx={{ ml: 0.25 }}>
                                <Stack
                                  direction="row"
                                  alignItems="center"
                                  spacing={0.75}
                                  flexWrap="wrap"
                                >
                                  <Typography
                                    sx={{
                                      ...T12,
                                      fontFamily: MONO,
                                      fontWeight: 600,
                                      overflowWrap: "anywhere",
                                    }}
                                  >
                                    {headline}
                                  </Typography>
                                  <QuietTag>{candidate.protocol}</QuietTag>
                                  {!supported && (
                                    <QuietTag>Unsupported</QuietTag>
                                  )}
                                  {candidate.field_name && (
                                    <QuietTag>
                                      {`field: ${candidate.field_name}`}
                                    </QuietTag>
                                  )}
                                  {modalityLabel && (
                                    <QuietTag>{modalityLabel}</QuietTag>
                                  )}
                                  <Typography
                                    sx={{
                                      ...T12,
                                      color: "text.secondary",
                                      fontVariantNumeric: "tabular-nums",
                                    }}
                                  >
                                    {`${confPct}% confidence`}
                                  </Typography>
                                </Stack>
                              </Stack>
                            }
                            sx={{
                              m: 0,
                              alignItems: "flex-start",
                              width: "100%",
                            }}
                          />
                        </Box>
                      );
                    })}
                  </RadioGroup>
                )}
              </Box>
            </StartCard>
          </>
        )}

        {world && (
          <>
            {/* Step 2 (or 3 in agent mode): Tables */}
            <StartCard
              title={`${isAgentMode ? 3 : 2}. Tables (${world.tables.length})`}
              subtitle={
                world.artifact_sources?.tables === "supplied"
                  ? "Supplied schema (not found in image). Generated data fills these."
                  : "The schema we read. Generated data fills these."
              }
              action={
                <Stack direction="row" alignItems="center" spacing={1}>
                  {world.artifact_sources?.tables === "supplied" && (
                    <QuietTag>Supplied</QuietTag>
                  )}
                  <LooksRightToggle
                    sectionLabel="Tables"
                    checked={Boolean(world.reviews.tables)}
                    disabled={busy || isLocked}
                    loading={reviewingSection === "tables"}
                    onChange={(approved) =>
                      handleReviewToggle("tables", approved)
                    }
                  />
                </Stack>
              }
            >
              {world.tables.length === 0 ? (
                <Typography
                  sx={{ ...T12, color: "text.secondary", px: 2, py: 1.5 }}
                >
                  No tables detected.
                </Typography>
              ) : (
                <Box>
                  {world.tables.map((t, idx) => {
                    const colCount = Array.isArray(t.columns)
                      ? t.columns.length
                      : Number(t.column_count ?? 0);
                    const rowCount = Number(t.row_count ?? 0);
                    return (
                      <Stack
                        key={t.name}
                        direction={{ xs: "column", sm: "row" }}
                        alignItems={{ sm: "baseline" }}
                        justifyContent="space-between"
                        spacing={{ xs: 0.25, sm: 1.5 }}
                        sx={{
                          px: 2,
                          py: 1,
                          borderTop: idx ? "1px solid" : "none",
                          borderColor: "divider",
                        }}
                      >
                        <Typography
                          sx={{
                            ...T12,
                            fontFamily: MONO,
                            fontWeight: 600,
                            width: { sm: 220 },
                            flexShrink: 0,
                            minWidth: 0,
                            overflowWrap: "anywhere",
                          }}
                        >
                          {t.name}
                        </Typography>
                        <Typography
                          sx={{
                            ...T12,
                            color: "text.secondary",
                            fontVariantNumeric: "tabular-nums",
                            flex: 1,
                          }}
                        >
                          {`${colCount} ${colCount === 1 ? "column" : "columns"} · ${rowCount.toLocaleString()} ${rowCount === 1 ? "row" : "rows"} counted (not read)`}
                        </Typography>
                      </Stack>
                    );
                  })}
                </Box>
              )}
            </StartCard>

            {/* Step 3 (or 4 in agent mode): Tools */}
            <StartCard
              title={`${isAgentMode ? 4 : 3}. Tools (${world.tools.length})`}
              subtitle={
                world.artifact_sources?.tools === "supplied"
                  ? "Supplied specification (not found in image). What the API does when the agent calls it."
                  : "What the API does to the world when the agent calls it."
              }
              action={
                <Stack direction="row" alignItems="center" spacing={1}>
                  {world.artifact_sources?.tools === "supplied" && (
                    <QuietTag>Supplied</QuietTag>
                  )}
                  <LooksRightToggle
                    sectionLabel="Tools"
                    checked={Boolean(world.reviews.tools)}
                    disabled={busy || isLocked}
                    loading={reviewingSection === "tools"}
                    onChange={(approved) => handleReviewToggle("tools", approved)}
                  />
                </Stack>
              }
            >
              {world.tools.length === 0 ? (
                <Typography
                  sx={{ ...T12, color: "text.secondary", px: 2, py: 1.5 }}
                >
                  No tools detected.
                </Typography>
              ) : (
                <Box>
                  {world.tools.map((tool, idx) => {
                    const mutates = Boolean(tool.mutates_state);
                    const detailText =
                      tool.effect ||
                      tool.description ||
                      (mutates
                        ? "Writes to the world"
                        : "Reads from the world");
                    return (
                      <Stack
                        key={tool.name || tool.label || idx}
                        direction={{ xs: "column", sm: "row" }}
                        alignItems={{ sm: "baseline" }}
                        spacing={{ xs: 0.5, sm: 1.5 }}
                        sx={{
                          px: 2,
                          py: 1,
                          borderTop: idx ? "1px solid" : "none",
                          borderColor: "divider",
                        }}
                      >
                        <Stack
                          direction="row"
                          alignItems="center"
                          spacing={0.75}
                          flexWrap="wrap"
                          sx={{
                            width: { sm: 220 },
                            flexShrink: 0,
                            minWidth: 0,
                          }}
                        >
                          <Typography
                            sx={{
                              ...T12,
                              fontWeight: 600,
                              fontFamily: MONO,
                              overflowWrap: "anywhere",
                            }}
                          >
                            {tool.name || tool.label}
                          </Typography>
                          <QuietTag>{mutates ? "Writes" : "Reads"}</QuietTag>
                        </Stack>
                        <Typography
                          sx={{ ...T12, color: "text.secondary", flex: 1 }}
                        >
                          {detailText}
                        </Typography>
                      </Stack>
                    );
                  })}
                </Box>
              )}
            </StartCard>

            {/* Step 4 (or 5 in agent mode): Personal data */}
            <StartCard
              title={`${isAgentMode ? 5 : 4}. Personal data (${world.personal_data.length} ${world.personal_data.length === 1 ? "column" : "columns"})`}
              subtitle="None of the image's own values reach the world."
              action={
                <LooksRightToggle
                  sectionLabel="Personal data"
                  checked={Boolean(world.reviews.personal_data)}
                  disabled={busy || isLocked}
                  loading={reviewingSection === "personal_data"}
                  onChange={(approved) =>
                    handleReviewToggle("personal_data", approved)
                  }
                />
              }
            >
              {world.personal_data.length === 0 ? (
                <Typography
                  sx={{ ...T12, color: "text.secondary", px: 2, py: 1.5 }}
                >
                  No personal data columns detected.
                </Typography>
              ) : (
                <Box>
                  {world.personal_data.map((col, idx) => {
                    const colKey = `${col.table}.${col.column}`;
                    const kindLabel = col.kind
                      ? String(col.kind).replace(/_/g, " ")
                      : "";
                    const currentAction = resolvePiiAction(col);
                    return (
                      <Stack
                        key={colKey}
                        direction={{ xs: "column", sm: "row" }}
                        alignItems={{ sm: "center" }}
                        spacing={1.25}
                        sx={{
                          px: 2,
                          py: 1,
                          borderTop: idx ? "1px solid" : "none",
                          borderColor: "divider",
                        }}
                      >
                        <Stack
                          direction="row"
                          alignItems="center"
                          spacing={1}
                          sx={{ flex: 1, minWidth: 0 }}
                        >
                          <Typography
                            sx={{
                              ...T12,
                              fontFamily: MONO,
                              fontWeight: 600,
                              minWidth: 0,
                              overflowWrap: "anywhere",
                            }}
                          >
                            {colKey}
                          </Typography>
                          {kindLabel && <QuietTag>{kindLabel}</QuietTag>}
                        </Stack>
                        <Select
                          size="small"
                          value={currentAction}
                          disabled={busy || isLocked}
                          inputProps={{
                            "aria-label": `Action for ${colKey}`,
                          }}
                          onChange={(e) =>
                            handlePersonalDataActionChange(
                              colKey,
                              e.target.value,
                            )
                          }
                          sx={{
                            width: { xs: "100%", sm: 230 },
                            flexShrink: 0,
                            "& .MuiSelect-select": {
                              py: 0.5,
                              px: 1,
                              minHeight: "unset",
                              ...T12,
                            },
                          }}
                        >
                          {PII_ACTION_OPTIONS.map((option) => (
                            <MenuItem
                              key={option.id}
                              value={option.id}
                              sx={T12}
                            >
                              {option.label}
                            </MenuItem>
                          ))}
                        </Select>
                      </Stack>
                    );
                  })}
                </Box>
              )}
            </StartCard>

            {/* Step 5 (or 6 in agent mode): Relationships */}
            <StartCard
              title={`${isAgentMode ? 6 : 5}. Relationships (${world.relationships.length})`}
              subtitle="Generated data keeps these, so every reference resolves."
              action={
                <LooksRightToggle
                  sectionLabel="Relationships"
                  checked={Boolean(world.reviews.relationships)}
                  disabled={busy || isLocked}
                  loading={reviewingSection === "relationships"}
                  onChange={(approved) =>
                    handleReviewToggle("relationships", approved)
                  }
                />
              }
            >
              {world.relationships.length === 0 ? (
                <Typography
                  sx={{ ...T12, color: "text.secondary", px: 2, py: 1.5 }}
                >
                  No foreign key relationships detected.
                </Typography>
              ) : (
                <Box>
                  {world.relationships.map((rel, idx) => (
                    <Box
                      key={`${rel.from_table}.${rel.from_column}->${rel.to_table}.${rel.to_column}`}
                      sx={{
                        px: 2,
                        py: 1,
                        borderTop: idx ? "1px solid" : "none",
                        borderColor: "divider",
                      }}
                    >
                      <Typography sx={{ ...T12, fontFamily: MONO }}>
                        {`${rel.from_table}.${rel.from_column} → ${rel.to_table}.${rel.to_column}`}
                      </Typography>
                    </Box>
                  ))}
                </Box>
              )}
            </StartCard>

            {/* Screen 4: What we didn't read */}
            <WhatWeDidntReadCard items={world.not_read} />
          </>
        )}

        {buildError && <Alert severity="error">{buildError}</Alert>}
      </Stack>

      <StartFooter
        hint={footerHint}
        alwaysShowHint
        disabled={footerDisabled}
        onClick={handleBuild}
        label={
          building
            ? "Starting build…"
            : isBuilding
              ? "Building…"
              : isPublished
                ? "Published"
                : "Build environment"
        }
        icon="solar:box-minimalistic-linear"
      />
    </Box>
  );
}

ContainerImageForm.propTypes = {
  item: PropTypes.object,
  onBusyChange: PropTypes.func,
  initialWorldName: PropTypes.string,
  initialRuntime: PropTypes.string,
};
