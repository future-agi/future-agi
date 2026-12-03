import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  CircularProgress,
  FormControlLabel,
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
  getImageWorld,
  inspectImageWorld,
  proveImageWorld,
  publishImageWorld,
  reviewImageWorld,
} from "src/api/simulate-environments/containerImageWorlds";
import { BUILD_TONES } from "../../buildEnvironment/buildTones";
import { BTN_SX, OUTLINED_BTN_SX, ROW_BOX_SX, T12, T13 } from "../drawerStyles";
import { Field, MONO } from "../forms/formBits";
import { QuietTag, StartCard, StartFooter } from "./startBits";

const DIGEST_PINNED_RE = /^[^\s@]+@sha256:[0-9a-f]{64}$/;
const WORLD_SLUG_RE = /^[a-z][a-z0-9_]*$/;

const RUNTIME_LABEL_ID = "container-image-runtime-label";

const REVIEW_SECTIONS = ["tables", "tools", "personal_data", "relationships"];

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

const PERSONAL_DATA_ACTION_LABELS = {
  replace_with_generated_data: "Replace with generated data",
};

function personalDataActionLabel(action) {
  if (!action) return "Replace with generated data";
  const key = String(action).trim();
  if (PERSONAL_DATA_ACTION_LABELS[key]) {
    return PERSONAL_DATA_ACTION_LABELS[key];
  }
  const words = key.replace(/_/g, " ").trim();
  return words
    ? words.charAt(0).toUpperCase() + words.slice(1)
    : "Replace with generated data";
}

function checkDetailText(detail) {
  return typeof detail === "string" ? detail : "";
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

function LooksRightToggle({
  sectionLabel,
  checked,
  disabled,
  loading,
  onChange,
}) {
  return (
    <Stack direction="row" alignItems="center" spacing={0.75} flexShrink={0}>
      {loading && <CircularProgress size={12} thickness={5} />}
      <FormControlLabel
        sx={{ m: 0, flexShrink: 0, userSelect: "none" }}
        control={
          <Checkbox
            size="small"
            checked={checked}
            disabled={disabled || loading}
            onChange={(e) => onChange(e.target.checked)}
            inputProps={{ "aria-label": `${sectionLabel}: Looks right` }}
            sx={{ p: 0.5 }}
          />
        }
        label={
          <Typography
            component="span"
            sx={{
              ...T12,
              fontWeight: 500,
              color: checked ? "text.primary" : "text.secondary",
            }}
          >
            Looks right
          </Typography>
        }
      />
    </Stack>
  );
}
LooksRightToggle.propTypes = {
  sectionLabel: PropTypes.string.isRequired,
  checked: PropTypes.bool.isRequired,
  disabled: PropTypes.bool,
  loading: PropTypes.bool,
  onChange: PropTypes.func.isRequired,
};

function CheckStatusBadge({ status }) {
  if (status === "passed") {
    return (
      <Stack direction="row" alignItems="center" spacing={0.5} flexShrink={0}>
        <Iconify
          icon="solar:check-circle-bold"
          width={14}
          sx={{ color: BUILD_TONES.green }}
        />
        <Typography sx={{ ...T12, fontWeight: 600, color: BUILD_TONES.green }}>
          Passed
        </Typography>
      </Stack>
    );
  }
  if (status === "failed") {
    return (
      <Stack direction="row" alignItems="center" spacing={0.5} flexShrink={0}>
        <Iconify
          icon="solar:danger-triangle-bold"
          width={14}
          sx={{ color: "error.main" }}
        />
        <Typography sx={{ ...T12, fontWeight: 600, color: "error.main" }}>
          Failed
        </Typography>
      </Stack>
    );
  }
  return (
    <Typography sx={{ ...T12, color: "text.secondary", flexShrink: 0 }}>
      Not run
    </Typography>
  );
}
CheckStatusBadge.propTypes = {
  status: PropTypes.string.isRequired,
};

/**
 * Six-step flow for building a private environment release from a digest-pinned
 * container image on a supported runtime:
 * 1. Inspect the image in an isolated sandbox
 * 2-5. Review Tables, Tools, Personal data, and Relationships ("Looks right")
 * 6. Prove it resets and grades (4 checks) -> Publish private release
 */
export default function ContainerImageForm({ onBusyChange }) {
  const queryClient = useQueryClient();
  const [imageRef, setImageRef] = useState("");
  const [runtime, setRuntime] = useState(CONTAINER_IMAGE_RUNTIMES[0].id);
  const [worldName, setWorldName] = useState("");
  const [world, setWorld] = useState(null);
  const [resuming, setResuming] = useState(() => Boolean(readActiveWorldId()));
  const [inspecting, setInspecting] = useState(false);
  const [inspectError, setInspectError] = useState(null);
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
    const activeId = readActiveWorldId();
    if (!activeId) return undefined;
    let cancelled = false;
    getImageWorld(activeId)
      .then((data) => {
        if (cancelled) return;
        setWorld(data);
        setImageRef(data.image_ref || "");
        setRuntime(data.runtime || CONTAINER_IMAGE_RUNTIMES[0].id);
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
  }, []);

  const clearInspectedWorld = () => {
    if (world) {
      setWorld(null);
      clearActiveWorldId();
    }
    setInspectError(null);
    setReviewError(null);
    setProveError(null);
    setPublishError(null);
  };

  const trimmedImage = imageRef.trim();
  const imageInvalid =
    Boolean(trimmedImage) && !DIGEST_PINNED_RE.test(trimmedImage);
  const trimmedName = worldName.trim();
  const nameInvalid = Boolean(trimmedName) && !WORLD_SLUG_RE.test(trimmedName);
  const canInspect =
    Boolean(trimmedImage) && !imageInvalid && !nameInvalid && !busy;

  const isPublished = world?.status === "published";
  const reviewedCount = world
    ? REVIEW_SECTIONS.filter((key) => Boolean(world.reviews?.[key])).length
    : 0;
  const allReviewed = reviewedCount === REVIEW_SECTIONS.length;

  const checks = PROOF_CHECK_DEFS.map((def) => ({
    key: def.key,
    label: def.label,
    status: world?.checks?.[def.key] || "not_run",
    detail: checkDetailText(world?.check_details?.[def.key]),
  }));
  const allChecksPassed =
    Boolean(world) && checks.every((c) => c.status === "passed");
  const anyCheckFailed = checks.some((c) => c.status === "failed");

  const handleInspect = async () => {
    if (!canInspect) return;
    setInspecting(true);
    setInspectError(null);
    setReviewError(null);
    setProveError(null);
    setPublishError(null);
    try {
      const response = await inspectImageWorld({
        image_ref: trimmedImage,
        runtime,
        name: trimmedName || undefined,
      });
      setWorld(response);
      writeActiveWorldId(response.id);
    } catch (err) {
      setInspectError(errorMessage(err));
    } finally {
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
    footerHint = `Next: tick Looks right on Tables, Tools, Personal data and Relationships first (${reviewedCount} of 4 reviewed).`;
  } else if (world && anyCheckFailed) {
    footerHint = "All four checks must pass before publishing.";
  } else if (world && !allChecksPassed) {
    footerHint = "Run checks to verify reset and grading.";
  }

  return (
    <Box sx={{ display: "flex", flexDirection: "column", minHeight: "100%" }}>
      <Stack spacing={2.25} sx={{ p: 2.5, flex: 1 }}>
        {/* Step 1: The image */}
        <StartCard
          title="1. The image"
          subtitle="Inspected in an isolated sandbox: no network, no secrets, a read-only copy."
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
              error={
                imageInvalid
                  ? "Pin the image by digest using lowercase @sha256:<64 hex characters> (tags like :latest are not accepted)."
                  : null
              }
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
            {inspectError && <Alert severity="error">{inspectError}</Alert>}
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
                      : 0;
                    const rowCount = t.row_count ?? 0;
                    return (
                      <Stack
                        key={t.name}
                        direction="row"
                        alignItems="center"
                        justifyContent="space-between"
                        spacing={1.5}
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
                            minWidth: 0,
                          }}
                        >
                          {t.name}
                        </Typography>
                        <Typography
                          sx={{
                            ...T12,
                            color: "text.secondary",
                            fontVariantNumeric: "tabular-nums",
                            flexShrink: 0,
                          }}
                        >
                          {`${colCount} columns · ${rowCount} rows in the image`}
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
                  {world.tools.map((tool, idx) => (
                    <Box
                      key={tool.name || tool.label || idx}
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
                        flexWrap="wrap"
                      >
                        <Typography
                          sx={{
                            ...T12,
                            fontWeight: 600,
                            fontFamily: tool.label ? "inherit" : MONO,
                          }}
                        >
                          {tool.label || tool.name}
                        </Typography>
                        {tool.label &&
                          tool.name &&
                          tool.label !== tool.name && (
                            <Typography
                              sx={{
                                ...T12,
                                fontFamily: MONO,
                                color: "text.secondary",
                              }}
                            >
                              {tool.name}
                            </Typography>
                          )}
                      </Stack>
                      {tool.description && (
                        <Typography
                          sx={{ ...T12, color: "text.secondary", mt: 0.25 }}
                        >
                          {tool.description}
                        </Typography>
                      )}
                    </Box>
                  ))}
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
                    const kindLabel = col.kind
                      ? String(col.kind).replace(/_/g, " ")
                      : "";
                    return (
                      <Stack
                        key={`${col.table}.${col.column}`}
                        direction="row"
                        alignItems="center"
                        spacing={1.25}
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
                            minWidth: 0,
                          }}
                        >
                          {`${col.table}.${col.column}`}
                        </Typography>
                        {kindLabel && <QuietTag>{kindLabel}</QuietTag>}
                        <Typography
                          sx={{
                            ...T12,
                            color: "text.secondary",
                            ml: "auto",
                            flexShrink: 0,
                          }}
                        >
                          {personalDataActionLabel(col.action)}
                        </Typography>
                      </Stack>
                    );
                  })}
                </Box>
              )}
            </StartCard>

            {/* Step 5: Relationships */}
            <StartCard
              title={`5. Relationships (${world.relationships.length})`}
              subtitle="Generated data keeps these, so every order has its customer."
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
                  {proving ? "Running checks…" : "Run checks"}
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
                      {`Tick Looks right on Tables, Tools, Personal data and Relationships first (${reviewedCount} of 4 reviewed).`}
                    </Typography>
                  </Box>
                )}
                {proveError && (
                  <Box sx={{ p: 1.5 }}>
                    <Alert severity="error">{proveError}</Alert>
                  </Box>
                )}
                {checks.map((check, idx) => (
                  <Stack
                    key={check.key}
                    direction="row"
                    alignItems="flex-start"
                    justifyContent="space-between"
                    spacing={1.5}
                    sx={{
                      px: 2,
                      py: 1.125,
                      borderTop: idx ? "1px solid" : "none",
                      borderColor: "divider",
                    }}
                  >
                    <Box minWidth={0} flex={1}>
                      <Typography sx={{ ...T13, fontWeight: 500 }}>
                        {check.label}
                      </Typography>
                      {check.detail && (
                        <Typography
                          sx={{
                            ...T12,
                            color:
                              check.status === "failed"
                                ? "error.main"
                                : "text.secondary",
                            mt: 0.25,
                          }}
                        >
                          {check.detail}
                        </Typography>
                      )}
                    </Box>
                    <CheckStatusBadge status={check.status} />
                  </Stack>
                ))}
              </Box>
            </StartCard>
          </>
        )}

        {publishError && <Alert severity="error">{publishError}</Alert>}

        {isPublished && (
          <Stack
            direction="row"
            alignItems="center"
            spacing={1.25}
            sx={{
              ...ROW_BOX_SX,
              px: 1.75,
              py: 1.25,
              borderColor: BUILD_TONES.green,
            }}
          >
            <Iconify
              icon="solar:check-circle-bold"
              width={16}
              sx={{ color: BUILD_TONES.green, flexShrink: 0 }}
            />
            <Typography sx={{ ...T12, color: "text.primary" }}>
              {world.release_digest
                ? `Your organization's private environment release is registered (digest ${world.release_digest.slice(0, 19)}…). Add a scenario suite next to run it from Ready environments.`
                : "Your organization's private environment release is registered. Add a scenario suite next to run it from Ready environments."}
            </Typography>
          </Stack>
        )}
      </Stack>

      <StartFooter
        hint={footerHint}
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
  onBusyChange: PropTypes.func,
};
