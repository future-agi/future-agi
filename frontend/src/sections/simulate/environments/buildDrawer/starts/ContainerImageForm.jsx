import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Collapse,
  MenuItem,
  Select,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { HARNESS_RELEASES_KEY } from "src/api/harness/releases";
import {
  ACTIVE_IMAGE_WORLD_STORAGE_KEY,
  CONTAINER_IMAGE_RUNTIMES,
  PII_ACTION_OPTIONS,
  getImageWorld,
  inspectImageWorld,
  proveImageWorld,
  publishImageWorld,
  reviewImageWorld,
} from "src/api/simulate-environments/containerImageWorlds";
import { BTN_SX, OUTLINED_BTN_SX, T12 } from "../drawerStyles";
import { Field, MONO } from "../forms/formBits";
import { QuietTag, StartCard, StartFooter } from "./startBits";
import {
  InspectionRefusalPanel,
  InspectionStepper,
  LooksRightToggle,
  ProofCheckRow,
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
const WORLD_SLUG_RE = /^[a-z][a-z0-9_]*$/;

const RUNTIME_LABEL_ID = "container-image-runtime-label";

const REVIEW_SECTION_META = [
  { key: "tables", label: "Tables" },
  { key: "tools", label: "Tools" },
  { key: "personal_data", label: "Personal data" },
  { key: "relationships", label: "Relationships" },
];

const PROOF_CHECK_DEFS = [
  {
    key: "starts_from_pinned_image",
    label: "It starts from the pinned image",
  },
  {
    key: "resets_to_same_state_twice",
    label: "It resets to the same state twice",
  },
  {
    key: "reference_solution_passes",
    label: "The reference solution passes",
  },
  {
    key: "wrong_answer_fails",
    label: "A wrong answer fails",
  },
];

function checkDetailText(detail, status) {
  if (typeof detail === "string") return detail;
  if (status === "failed" && detail && typeof detail === "object") {
    if (typeof detail.log === "string") return detail.log;
    if (typeof detail.message === "string") return detail.message;
    if (typeof detail.detail === "string") return detail.detail;
    return JSON.stringify(detail, null, 2);
  }
  return "";
}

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
 * Six-step flow for building a private environment release from a digest-pinned
 * container image on a supported runtime:
 * 1. Inspect the image in an isolated sandbox (staged progress + refusal states)
 * 2-5. Review Tables, Tools, Personal data (with per-column PII action),
 *      Relationships, and "What we didn't read"
 * 6. Prove it resets and grades (4 checks with inline failure logs) -> Publish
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
  const publishedBannerRef = useRef(null);
  const [imageRef, setImageRef] = useState("");
  const [runtime, setRuntime] = useState(presetRuntime);
  const [worldName, setWorldName] = useState(presetName);
  const [showCredentials, setShowCredentials] = useState(false);
  const [registryUsername, setRegistryUsername] = useState("");
  const [registryToken, setRegistryToken] = useState("");
  const [world, setWorld] = useState(null);
  const [resuming, setResuming] = useState(
    () => !skipResume && Boolean(readActiveWorldId()),
  );
  const [inspecting, setInspecting] = useState(false);
  const [inspectFailure, setInspectFailure] = useState(null);
  const [reviewingSection, setReviewingSection] = useState(null);
  const [reviewError, setReviewError] = useState(null);
  const [proving, setProving] = useState(false);
  const [proveError, setProveError] = useState(null);
  const [publishing, setPublishing] = useState(false);
  const [publishError, setPublishError] = useState(null);

  const busy = Boolean(
    resuming || inspecting || reviewingSection || proving || publishing,
  );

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
    setInspectFailure(null);
    setReviewError(null);
    setProveError(null);
    setPublishError(null);
  };

  const trimmedImage = imageRef.trim();
  const tagOnlyImage = Boolean(trimmedImage) && hasTagOnly(trimmedImage);
  const imageInvalid =
    Boolean(trimmedImage) && !DIGEST_PINNED_RE.test(trimmedImage);
  const uppercaseDigest =
    imageInvalid && UPPERCASE_DIGEST_RE.test(trimmedImage);
  const imageErrorMessage = !imageInvalid
    ? null
    : uppercaseDigest
      ? "Digest must use lowercase hex characters (sha256:…)"
      : tagOnlyImage
        ? "Pin it by digest (…@sha256:…). A tag can point at a different image tomorrow."
        : "Enter a digest-pinned image reference, like ghcr.io/acme/returns-desk@sha256:… (64 lowercase hex characters).";

  const trimmedName = worldName.trim();
  const nameInvalid = Boolean(trimmedName) && !WORLD_SLUG_RE.test(trimmedName);
  const canInspect =
    Boolean(trimmedImage) && !imageInvalid && !nameInvalid && !busy;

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

  const checks = PROOF_CHECK_DEFS.map((def) => {
    const status = world?.checks?.[def.key] || "not_run";
    return {
      key: def.key,
      label: def.label,
      status,
      detail: checkDetailText(world?.check_details?.[def.key], status),
    };
  });
  const allChecksPassed =
    Boolean(world) && checks.every((c) => c.status === "passed");
  const anyCheckFailed = checks.some((c) => c.status === "failed");
  const anyCheckRun = checks.some((c) => c.status !== "not_run");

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
    setProveError(null);
    setPublishError(null);
    try {
      const requestPayload = {
        image_ref: trimmedImage,
        runtime,
        name: trimmedName || undefined,
      };
      if (auth) {
        requestPayload.registry_auth = auth;
      }
      const response = await inspectImageWorld(requestPayload);
      setWorld(response);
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
    if (!world?.id || busy || isPublished) return;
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

  const handleProve = async () => {
    if (!world?.id || !allReviewed || busy) return;
    setProving(true);
    setProveError(null);
    setPublishError(null);
    try {
      const proved = await proveImageWorld(world.id);
      setWorld(proved);
    } catch (err) {
      setProveError(errorMessage(err));
    } finally {
      setProving(false);
    }
  };

  const handlePublish = async () => {
    if (!world?.id || !allReviewed || !allChecksPassed || nameInvalid || busy)
      return;
    setPublishing(true);
    setPublishError(null);
    try {
      const published = await publishImageWorld(
        world.id,
        trimmedName ? { name: trimmedName } : {},
      );
      setWorld(published);
      clearActiveWorldId();
      await queryClient.invalidateQueries({
        queryKey: HARNESS_RELEASES_KEY,
      });
      enqueueSnackbar(
        "Published as a private environment release in your organization.",
        { variant: "success" },
      );
    } catch (err) {
      setPublishError(errorMessage(err));
    } finally {
      setPublishing(false);
    }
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
    setProveError(null);
    setPublishError(null);
    setRegistryUsername("");
    setRegistryToken("");
    setShowCredentials(false);
  };

  const footerDisabled =
    !world ||
    !allReviewed ||
    !allChecksPassed ||
    nameInvalid ||
    busy ||
    isPublished;

  let footerHint =
    "Not every image can be inspected; unsupported ones are refused, not guessed at.";
  if (isPublished) {
    footerHint =
      "Published as a private environment release in your organization.";
  } else if (nameInvalid) {
    footerHint =
      "Fix the world name format before publishing (lowercase letters, numbers, and underscores).";
  } else if (world && !allReviewed) {
    footerHint = `Next: ${remainingReviewLine.charAt(0).toLowerCase()}${remainingReviewLine.slice(1)}`;
  } else if (world && anyCheckFailed) {
    footerHint = "All four checks must pass before publishing.";
  } else if (world && !allChecksPassed) {
    footerHint = "Run checks to verify reset and grading.";
  } else if (world && allChecksPassed) {
    footerHint =
      "Ready: it resets and grades. Only your organization will see it.";
  }

  return (
    <Box sx={{ display: "flex", flexDirection: "column", minHeight: "100%" }}>
      <Stack spacing={2.25} sx={{ p: 2.5, flex: 1 }}>
        {isPublished && (
          <PublishedWorldBanner
            ref={publishedBannerRef}
            world={world}
            onReinspect={handleReinspectNewDigest}
          />
        )}

        {/* Step 1: The image */}
        <StartCard
          title="1. The image"
          subtitle="Read-only metadata inspection: only table schemas and tool definitions are stored — no row values or secrets."
        >
          <Stack spacing={1.75} sx={{ p: 2 }}>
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
              placeholder="ghcr.io/acme/returns-desk@sha256:..."
              error={imageErrorMessage}
              helper="Must be digest-pinned with @sha256:…. Tags like :latest are refused."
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
              label="World name (optional)"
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
                      width={14}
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
                    Starting the image in isolation and reading its schema and
                    API…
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

        {world && (
          <>
            {/* Step 2: Tables */}
            <StartCard
              title={`2. Tables (${world.tables.length})`}
              subtitle="The schema we read. Generated data fills these."
              action={
                <LooksRightToggle
                  sectionLabel="Tables"
                  checked={Boolean(world.reviews.tables)}
                  disabled={busy || isPublished}
                  loading={reviewingSection === "tables"}
                  onChange={(approved) =>
                    handleReviewToggle("tables", approved)
                  }
                />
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

            {/* Step 3: Tools */}
            <StartCard
              title={`3. Tools (${world.tools.length})`}
              subtitle="What the API does to the world when the agent calls it."
              action={
                <LooksRightToggle
                  sectionLabel="Tools"
                  checked={Boolean(world.reviews.tools)}
                  disabled={busy || isPublished}
                  loading={reviewingSection === "tools"}
                  onChange={(approved) => handleReviewToggle("tools", approved)}
                />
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

            {/* Step 4: Personal data */}
            <StartCard
              title={`4. Personal data (${world.personal_data.length} ${world.personal_data.length === 1 ? "column" : "columns"})`}
              subtitle="None of the image's own values reach the world."
              action={
                <LooksRightToggle
                  sectionLabel="Personal data"
                  checked={Boolean(world.reviews.personal_data)}
                  disabled={busy || isPublished}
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
                          disabled={busy || isPublished}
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

            {/* Step 5: Relationships */}
            <StartCard
              title={`5. Relationships (${world.relationships.length})`}
              subtitle="Generated data keeps these, so every reference resolves."
              action={
                <LooksRightToggle
                  sectionLabel="Relationships"
                  checked={Boolean(world.reviews.relationships)}
                  disabled={busy || isPublished}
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

            {/* Step 6: Prove it resets and grades */}
            <StartCard
              title="6. Prove it resets and grades"
              subtitle="All four must pass before it becomes a private release."
              action={
                <Button
                  size="small"
                  variant="outlined"
                  disabled={!allReviewed || busy || isPublished}
                  onClick={handleProve}
                  startIcon={
                    proving ? (
                      <CircularProgress size={12} thickness={5} />
                    ) : undefined
                  }
                  sx={{ ...OUTLINED_BTN_SX, flexShrink: 0 }}
                >
                  {proving
                    ? "Running checks…"
                    : anyCheckRun
                      ? "Run again"
                      : "Run checks"}
                </Button>
              }
            >
              <Box>
                {!allReviewed && (
                  <Box
                    sx={{
                      px: 2,
                      py: 1,
                      bgcolor: "action.hover",
                      borderBottom: "1px solid",
                      borderColor: "divider",
                    }}
                  >
                    <Typography sx={{ ...T12, color: "text.secondary" }}>
                      {remainingReviewLine}
                    </Typography>
                  </Box>
                )}
                {proveError && (
                  <Box sx={{ p: 1.5 }}>
                    <Alert severity="error">{proveError}</Alert>
                  </Box>
                )}
                {checks.map((check, idx) => (
                  <ProofCheckRow
                    key={check.key}
                    check={check}
                    index={idx}
                    proving={proving}
                  />
                ))}
              </Box>
            </StartCard>
          </>
        )}

        {publishError && <Alert severity="error">{publishError}</Alert>}
      </Stack>

      <StartFooter
        hint={footerHint}
        alwaysShowHint
        disabled={footerDisabled}
        onClick={handlePublish}
        label={
          publishing
            ? "Publishing…"
            : isPublished
              ? "Published"
              : "Publish private release"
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
