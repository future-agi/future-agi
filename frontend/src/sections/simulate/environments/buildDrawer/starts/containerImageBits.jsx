import PropTypes from "prop-types";
import { forwardRef } from "react";
import { alpha } from "@mui/material/styles";
import { visuallyHidden } from "@mui/utils";
import {
  Box,
  Button,
  Checkbox,
  CircularProgress,
  FormControlLabel,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  CONTAINER_IMAGE_RUNTIMES,
  DEFAULT_NOT_READ_ITEMS,
  containerImageRuntimeLabel,
  extractImageDigest,
  formatInspectDate,
  shortImageDigest,
} from "src/api/simulate-environments/containerImageWorlds";
import { BUILD_TONES } from "../../buildEnvironment/buildTones";
import { OUTLINED_BTN_SX, ROW_BOX_SX, T12, T13 } from "../drawerStyles";
import { Field, MONO } from "../forms/formBits";
import { QuietTag, StartCard } from "./startBits";
import { listOf } from "./containerImageUtils";

const SHORT_RUNTIME_NAMES = Object.freeze({
  postgres_rest: "Postgres + REST",
  "postgres-rest": "Postgres + REST",
  mysql_rest: "MySQL + REST",
  "mysql-rest": "MySQL + REST",
  sqlite_mcp: "SQLite + MCP",
  "sqlite-mcp": "SQLite + MCP",
});

const REFUSAL_COPY = Object.freeze({
  image_not_found: {
    title: "Image or digest not found",
    guidance:
      "Check the registry path and @sha256: digest, and verify the manifest exists in the registry.",
  },
  private_registry_auth_required: {
    title: "Private registry — read-only access required",
    guidance:
      "Provide read-only registry credentials to inspect this image. Credentials are used once and never saved or written to logs.",
  },
  runtime_unsupported: {
    title: "Unsupported runtime",
    guidance: null,
  },
  image_python_required: {
    title: "python3 required in image",
    guidance:
      "Isolated inspection requires python3 inside the image, so Node, Go, or distroless images without python3 cannot be inspected directly.",
  },
  network_refused: {
    title: "Network access refused during inspection",
    guidance:
      "Image inspection runs with outbound network access disabled and cannot reach external services.",
  },
  inspection_timeout: {
    title: "Inspection timed out",
    guidance:
      "Inspection did not finish in time. Try again when the registry or image startup is responsive.",
  },
  image_ref_unpinned: {
    title: "Pin it by digest",
    guidance:
      "Use a digest-pinned image reference (…@sha256:<64 lowercase hex characters>). A tag can point at a different image tomorrow.",
  },
  image_ref_invalid: {
    title: "Invalid image reference",
    guidance:
      "Check the registry hostname, repository path, and lowercase @sha256: digest format.",
  },
  image_digest_mismatch: {
    title: "Image digest mismatch",
    guidance:
      "The digest returned by the registry did not match the pinned @sha256: digest you requested.",
  },
  image_probe_failed: {
    title: "Image inspection failed",
    guidance:
      "The image could not start or complete metadata inspection cleanly.",
  },
  image_schema_invalid: {
    title: "Unsupported or invalid schema",
    guidance:
      "The database schema or tool specification could not be parsed for a supported runtime.",
  },
  container_world_empty: {
    title: "No tables or tools found",
    guidance:
      "Inspection found no tables or exposed tools in this image. Verify the image initializes its schema and tool server.",
  },
  container_world_unmaterializable: {
    title: "Could not build synthetic world",
    guidance:
      "The inspected schema could not be materialized into a deterministic synthetic world.",
  },
  container_image_worlds_disabled: {
    title: "Container image worlds unavailable",
    guidance: "Container image worlds are disabled in this deployment.",
  },
});

function StageStatusIcon({ status }) {
  if (status === "done") {
    return (
      <Iconify
        icon="solar:check-circle-bold"
        width={15}
        sx={{ color: BUILD_TONES.green, flexShrink: 0 }}
      />
    );
  }
  if (status === "running") {
    return (
      <CircularProgress
        size={13}
        thickness={5}
        sx={{ color: "primary.main", flexShrink: 0 }}
      />
    );
  }
  if (status === "failed") {
    return (
      <Iconify
        icon="solar:close-circle-bold"
        width={15}
        sx={{ color: "error.main", flexShrink: 0 }}
      />
    );
  }
  return (
    <Box
      aria-hidden="true"
      sx={{
        width: 15,
        height: 15,
        display: "inline-flex",
        alignItems: "center",
        justifyContent: "center",
        flexShrink: 0,
      }}
    >
      <Box
        sx={{
          width: 6,
          height: 6,
          borderRadius: "50%",
          bgcolor: "text.disabled",
        }}
      />
    </Box>
  );
}
StageStatusIcon.propTypes = {
  status: PropTypes.oneOf(["done", "running", "failed", "pending"]).isRequired,
};

export function InspectionStepper({ stages }) {
  if (!stages || stages.length === 0) return null;
  return (
    <Box
      component="ol"
      aria-label="Inspection progress"
      aria-live="polite"
      sx={{
        ...ROW_BOX_SX,
        listStyle: "none",
        m: 0,
        p: 0,
        bgcolor: "background.paper",
        overflow: "hidden",
      }}
    >
      {stages.map((stage, idx) => (
        <Stack
          key={stage.id}
          component="li"
          data-stage-id={stage.id}
          data-stage-status={stage.status}
          aria-current={stage.status === "running" ? "step" : undefined}
          direction="row"
          alignItems="flex-start"
          spacing={1}
          sx={{
            px: 1.5,
            py: 0.875,
            borderTop: idx ? "1px solid" : "none",
            borderColor: "divider",
          }}
        >
          <Box sx={{ pt: "1px", display: "inline-flex" }}>
            <StageStatusIcon status={stage.status} />
          </Box>
          <Box flex={1} minWidth={0}>
            <Typography
              sx={{
                ...T12,
                fontWeight:
                  stage.status === "failed" || stage.status === "running"
                    ? 600
                    : 500,
                color:
                  stage.status === "failed"
                    ? "error.main"
                    : stage.status === "pending"
                      ? "text.secondary"
                      : "text.primary",
              }}
            >
              {stage.label}
              <Box component="span" sx={visuallyHidden}>
                {` — ${stage.status}`}
              </Box>
            </Typography>
            {stage.detail && (
              <Typography
                sx={{
                  ...T12,
                  color:
                    stage.status === "failed" ? "error.main" : "text.secondary",
                  mt: 0.125,
                }}
              >
                {stage.detail}
              </Typography>
            )}
          </Box>
        </Stack>
      ))}
    </Box>
  );
}
InspectionStepper.propTypes = {
  stages: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string.isRequired,
      label: PropTypes.string.isRequired,
      status: PropTypes.oneOf(["done", "running", "failed", "pending"])
        .isRequired,
      detail: PropTypes.string,
    }),
  ),
};

function formatSupportedRuntimes(runtimes) {
  const names =
    Array.isArray(runtimes) && runtimes.length > 0
      ? runtimes.map(
          (rt) => SHORT_RUNTIME_NAMES[rt] || containerImageRuntimeLabel(rt),
        )
      : CONTAINER_IMAGE_RUNTIMES.map(
          (rt) => SHORT_RUNTIME_NAMES[rt.id] || rt.label,
        );
  return listOf(names);
}

export function InspectionRefusalPanel({
  failure,
  busy,
  registryUsername,
  registryToken,
  onRegistryUsernameChange,
  onRegistryTokenChange,
  onRetry,
  onRetryWithAuth,
}) {
  if (!failure) return null;

  const lookupCode = failure.needsRegistryAuth
    ? "private_registry_auth_required"
    : failure.code;
  const copy = lookupCode ? REFUSAL_COPY[lookupCode] : null;
  const title = copy?.title || "Inspection failed";
  const guidance =
    lookupCode === "runtime_unsupported"
      ? `Only supported runtimes can be inspected: ${formatSupportedRuntimes(failure.supportedRuntimes)}.`
      : copy?.guidance || "";

  const canSubmitAuth = !busy && Boolean(registryToken.trim());

  return (
    <Box
      role="alert"
      sx={{
        ...ROW_BOX_SX,
        borderColor: "error.main",
        bgcolor: (t) => alpha(t.palette.error.main, 0.04),
        p: 1.5,
      }}
    >
      <Stack spacing={1.25}>
        <Stack direction="row" alignItems="flex-start" spacing={1}>
          <Iconify
            icon="solar:danger-triangle-bold"
            width={16}
            sx={{ color: "error.main", mt: 0.2, flexShrink: 0 }}
          />
          <Box flex={1} minWidth={0}>
            <Typography sx={{ ...T13, fontWeight: 600, color: "error.main" }}>
              {title}
            </Typography>
            {failure.message && (
              <Typography sx={{ ...T12, color: "text.primary", mt: 0.25 }}>
                {failure.message}
              </Typography>
            )}
            {guidance && (
              <Typography sx={{ ...T12, color: "text.secondary", mt: 0.375 }}>
                {guidance}
              </Typography>
            )}
          </Box>
        </Stack>

        {failure.needsRegistryAuth && (
          <Stack
            spacing={1.25}
            sx={{
              pt: 1.25,
              borderTop: "1px solid",
              borderColor: "divider",
            }}
          >
            <Stack direction={{ xs: "column", sm: "row" }} spacing={1.25}>
              <Field
                label="Registry username"
                disabled={busy}
                value={registryUsername}
                onChange={onRegistryUsernameChange}
                placeholder="ci-readonly"
                sx={{ flex: 1 }}
              />
              <Field
                label="Read-only token"
                required
                type="password"
                disabled={busy}
                value={registryToken}
                onChange={onRegistryTokenChange}
                placeholder="ghp_... or registry token"
                sx={{ flex: 1 }}
              />
            </Stack>
            <Typography sx={{ ...T12, color: "text.secondary" }}>
              Used once to inspect the image; never saved or written to logs.
            </Typography>
            <Box>
              <Button
                size="small"
                variant="contained"
                color="primary"
                disabled={!canSubmitAuth}
                onClick={onRetryWithAuth}
              >
                Retry with read-only access
              </Button>
            </Box>
          </Stack>
        )}

        {!failure.needsRegistryAuth &&
          (failure.code === "inspection_timeout" || failure.retryable) && (
            <Box>
              <Button
                size="small"
                variant="outlined"
                disabled={busy}
                onClick={onRetry}
                sx={OUTLINED_BTN_SX}
              >
                Try again
              </Button>
            </Box>
          )}
      </Stack>
    </Box>
  );
}
InspectionRefusalPanel.propTypes = {
  failure: PropTypes.shape({
    code: PropTypes.string,
    message: PropTypes.string,
    failedStage: PropTypes.string,
    stages: PropTypes.oneOfType([PropTypes.array, PropTypes.object]),
    supportedRuntimes: PropTypes.arrayOf(PropTypes.string),
    needsRegistryAuth: PropTypes.bool,
    retryable: PropTypes.bool,
  }),
  busy: PropTypes.bool,
  registryUsername: PropTypes.string,
  registryToken: PropTypes.string,
  onRegistryUsernameChange: PropTypes.func.isRequired,
  onRegistryTokenChange: PropTypes.func.isRequired,
  onRetry: PropTypes.func.isRequired,
  onRetryWithAuth: PropTypes.func.isRequired,
};

export function LooksRightToggle({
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

function normalizeNotReadItem(item, fallbackKey) {
  if (typeof item === "string") {
    const title = item.trim();
    return title ? { id: fallbackKey, title, detail: "" } : null;
  }
  if (!item || typeof item !== "object") return null;
  const title = String(item.title || item.label || item.name || "").trim();
  if (!title) return null;
  return {
    id: item.id ? String(item.id).trim() : fallbackKey,
    title,
    detail: String(item.detail || item.description || "").trim(),
  };
}

function mergeNotReadItems(serverItems) {
  const merged = DEFAULT_NOT_READ_ITEMS.map((item, idx) =>
    normalizeNotReadItem(item, `default_${idx}`),
  ).filter(Boolean);
  if (!Array.isArray(serverItems) || serverItems.length === 0) {
    return merged;
  }
  const indexById = new Map(merged.map((entry, idx) => [entry.id, idx]));
  const indexByTitle = new Map(
    merged.map((entry, idx) => [entry.title.toLowerCase(), idx]),
  );

  serverItems.forEach((raw, idx) => {
    const normalized = normalizeNotReadItem(raw, `server_${idx}`);
    if (!normalized) return;
    const matchById = indexById.get(normalized.id);
    if (matchById != null) {
      merged[matchById] = normalized;
      return;
    }
    const matchByTitle = indexByTitle.get(normalized.title.toLowerCase());
    if (matchByTitle != null) {
      merged[matchByTitle] = normalized;
      return;
    }
    const nextIdx = merged.length;
    merged.push(normalized);
    indexById.set(normalized.id, nextIdx);
    indexByTitle.set(normalized.title.toLowerCase(), nextIdx);
  });

  return merged;
}

export function WhatWeDidntReadCard({ items }) {
  const rows = mergeNotReadItems(items);
  return (
    <StartCard
      title="What we didn't read"
      subtitle="Inspection never reads these, and this review does not cover them."
    >
      <Box>
        {rows.map((item, idx) => (
          <Stack
            key={item.id || item.title || idx}
            direction="row"
            alignItems="flex-start"
            spacing={1.25}
            sx={{
              px: 2,
              py: 1,
              borderTop: idx ? "1px solid" : "none",
              borderColor: "divider",
            }}
          >
            <Iconify
              icon="solar:eye-closed-linear"
              width={15}
              sx={{ color: "text.secondary", mt: 0.25, flexShrink: 0 }}
            />
            <Box flex={1} minWidth={0}>
              <Typography sx={{ ...T12, fontWeight: 600 }}>
                {item.title}
              </Typography>
              {item.detail && (
                <Typography sx={{ ...T12, color: "text.secondary", mt: 0.125 }}>
                  {item.detail}
                </Typography>
              )}
            </Box>
          </Stack>
        ))}
      </Box>
    </StartCard>
  );
}
WhatWeDidntReadCard.propTypes = {
  items: PropTypes.arrayOf(
    PropTypes.oneOfType([
      PropTypes.string,
      PropTypes.shape({
        id: PropTypes.string,
        title: PropTypes.string,
        label: PropTypes.string,
        detail: PropTypes.string,
        description: PropTypes.string,
      }),
    ]),
  ),
};

function CheckStatusBadge({ status, proving }) {
  if (proving) {
    return (
      <Stack direction="row" alignItems="center" spacing={0.5} flexShrink={0}>
        <CircularProgress size={12} thickness={5} />
        <Typography sx={{ ...T12, fontWeight: 500, color: "text.secondary" }}>
          Running
        </Typography>
      </Stack>
    );
  }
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
  proving: PropTypes.bool,
};

export function ProofCheckRow({ check, index, proving = false }) {
  const failed = !proving && check.status === "failed";
  return (
    <Box
      sx={{
        px: 2,
        py: 1.125,
        borderTop: index ? "1px solid" : "none",
        borderColor: "divider",
      }}
    >
      <Stack
        direction="row"
        alignItems="flex-start"
        justifyContent="space-between"
        spacing={1.5}
      >
        <Typography sx={{ ...T13, fontWeight: 500 }}>{check.label}</Typography>
        <CheckStatusBadge status={check.status} proving={proving} />
      </Stack>
      {!proving &&
        check.detail &&
        (failed ? (
          <Box
            component="pre"
            role="log"
            aria-label={`${check.label} failure log`}
            sx={{
              m: 0,
              mt: 1,
              p: 1.25,
              borderRadius: "6px",
              border: "1px solid",
              borderColor: "divider",
              bgcolor: "action.hover",
              fontFamily: MONO,
              fontSize: 12,
              lineHeight: "18px",
              color: "error.main",
              whiteSpace: "pre-wrap",
              wordBreak: "break-word",
              overflowX: "auto",
            }}
          >
            {check.detail}
          </Box>
        ) : (
          <Typography sx={{ ...T12, color: "text.secondary", mt: 0.25 }}>
            {check.detail}
          </Typography>
        ))}
    </Box>
  );
}
ProofCheckRow.propTypes = {
  check: PropTypes.shape({
    key: PropTypes.string.isRequired,
    label: PropTypes.string.isRequired,
    status: PropTypes.string.isRequired,
    detail: PropTypes.string,
  }).isRequired,
  index: PropTypes.number.isRequired,
  proving: PropTypes.bool,
};

export const PublishedWorldBanner = forwardRef(function PublishedWorldBanner(
  { world, onReinspect },
  ref,
) {
  const imageDigest =
    world.resolved_image_digest || extractImageDigest(world.image_ref) || "";
  const inspectedDate = formatInspectDate(
    world.inspected_at || world.created_at,
  );
  const starterCount =
    world.starter_scenario_count ?? world.scenario_count ?? null;

  return (
    <Box
      ref={ref}
      tabIndex={-1}
      sx={{
        ...ROW_BOX_SX,
        px: 2,
        py: 1.5,
        borderColor: BUILD_TONES.green,
        bgcolor: (t) => alpha(t.palette.success.main, 0.04),
        outline: "none",
      }}
    >
      <Stack spacing={1.25}>
        <Stack
          direction={{ xs: "column", sm: "row" }}
          alignItems="flex-start"
          justifyContent="space-between"
          spacing={1.5}
        >
          <Stack direction="row" alignItems="flex-start" spacing={1.25}>
            <Iconify
              icon="solar:check-circle-bold"
              width={18}
              sx={{ color: BUILD_TONES.green, mt: 0.125, flexShrink: 0 }}
            />
            <Box minWidth={0}>
              <Stack
                direction="row"
                alignItems="center"
                spacing={1}
                flexWrap="wrap"
              >
                <Typography sx={{ ...T13, fontWeight: 600 }}>
                  {world.name || "Private release"}
                </Typography>
                <QuietTag>Private release</QuietTag>
                {starterCount != null && starterCount > 0 && (
                  <QuietTag>
                    {`${starterCount} starter ${starterCount === 1 ? "scenario" : "scenarios"}`}
                  </QuietTag>
                )}
              </Stack>
              <Typography sx={{ ...T12, color: "text.secondary", mt: 0.375 }}>
                {starterCount != null && starterCount > 0
                  ? "Your organization's private environment release is registered and ready to run from Ready environments."
                  : "Your organization's private environment release is registered. Add a scenario suite next to run it from Ready environments."}
              </Typography>
            </Box>
          </Stack>
          <Button
            size="small"
            variant="outlined"
            onClick={onReinspect}
            sx={{ ...OUTLINED_BTN_SX, flexShrink: 0 }}
          >
            Re-inspect a new digest
          </Button>
        </Stack>

        <Stack
          direction="row"
          flexWrap="wrap"
          spacing={2}
          sx={{
            pt: 1,
            borderTop: "1px solid",
            borderColor: "divider",
            rowGap: 0.75,
          }}
        >
          {world.release_digest && (
            <Box>
              <Typography sx={{ ...T12, color: "text.secondary" }}>
                Release digest
              </Typography>
              <Tooltip arrow title={world.release_digest}>
                <Typography
                  component="span"
                  tabIndex={0}
                  sx={{
                    ...T12,
                    fontFamily: MONO,
                    fontWeight: 500,
                    display: "inline-block",
                  }}
                >
                  {shortImageDigest(world.release_digest)}
                </Typography>
              </Tooltip>
            </Box>
          )}
          {imageDigest && (
            <Box>
              <Typography sx={{ ...T12, color: "text.secondary" }}>
                Pinned image digest
              </Typography>
              <Tooltip arrow title={world.image_ref || imageDigest}>
                <Typography
                  component="span"
                  tabIndex={0}
                  sx={{
                    ...T12,
                    fontFamily: MONO,
                    fontWeight: 500,
                    display: "inline-block",
                  }}
                >
                  {shortImageDigest(imageDigest)}
                </Typography>
              </Tooltip>
            </Box>
          )}
          {inspectedDate && (
            <Box>
              <Typography sx={{ ...T12, color: "text.secondary" }}>
                Inspected
              </Typography>
              <Typography sx={{ ...T12, fontWeight: 500 }}>
                {inspectedDate}
              </Typography>
            </Box>
          )}
        </Stack>
      </Stack>
    </Box>
  );
});
PublishedWorldBanner.propTypes = {
  world: PropTypes.shape({
    name: PropTypes.string,
    image_ref: PropTypes.string,
    resolved_image_digest: PropTypes.string,
    release_digest: PropTypes.string,
    inspected_at: PropTypes.string,
    created_at: PropTypes.string,
    starter_scenario_count: PropTypes.number,
    scenario_count: PropTypes.number,
  }).isRequired,
  onReinspect: PropTypes.func.isRequired,
};
