import PropTypes from "prop-types";
import {
  Box,
  Button,
  CircularProgress,
  Divider,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import {
  connectorLabel,
  humanizeId,
} from "src/sections/agent-playground/connect/frameworkLabels";
import {
  checkOfProbe,
  failedServerChecks,
  fieldOfCheck,
  firstFixable,
} from "./preflightChecks";
import PreflightFixLink from "./PreflightFixLink";

const PURPOSE_LABELS = {
  target_provider: "Key for the agent's provider",
  simulator_provider: "Key for the simulator",
  api_key: "API key",
};

const STATUS_LABELS = {
  configured: "Provided",
  missing: "Missing",
  optional: "Optional",
};

const isId = (value) => /^[a-z0-9]+(?:_[a-z0-9]+)*$/.test(String(value ?? ""));

const purposeLabel = (purpose) =>
  PURPOSE_LABELS[purpose] ||
  (isId(purpose) ? humanizeId(purpose) : purpose || "");

const requirementStatusLabel = (status) =>
  STATUS_LABELS[status] || humanizeId(status);

export default function RuntimePreflight({
  status = "idle",
  canRun = false,
  blockedReason = null,
  onRun,
  result,
  error,
}) {
  if (status === "idle" || status === "running") {
    const running = status === "running";
    return (
      <Stack spacing={0.75}>
        <Button
          variant="contained"
          color="primary"
          size="small"
          disabled={!canRun || running}
          onClick={onRun}
          startIcon={
            running ? (
              <CircularProgress size={13} thickness={5} color="inherit" />
            ) : (
              <Iconify icon="solar:shield-check-linear" width={15} />
            )
          }
          sx={{ alignSelf: "flex-start" }}
        >
          {running ? "Checking source and credentials…" : "Run preflight"}
        </Button>
        {!running && (
          <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
            {blockedReason ||
              "We check the source and credentials before building."}
          </Typography>
        )}
      </Stack>
    );
  }

  if (status === "error") {
    return (
      <Box
        sx={{
          px: 1.5,
          py: 1.25,
          borderRadius: "8px",
          bgcolor: "status.danger.bg",
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          spacing={1.5}
        >
          <Box>
            <Typography sx={{ typography: "s1", fontWeight: 500 }}>
              Preflight couldn&apos;t run
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
              {errorMessage(error)}
            </Typography>
          </Box>
          <Button
            size="small"
            variant="outlined"
            onClick={onRun}
            startIcon={<Iconify icon="solar:refresh-linear" width={13} />}
          >
            Try again
          </Button>
        </Stack>
      </Box>
    );
  }

  const credentials = result?.credentials;
  const ready = result?.ready_to_submit === true && !!credentials;
  const requirements = (credentials?.requirements || []).filter(
    (item) => item.required || item.status === "configured",
  );
  const probes = credentials?.probe || [];
  const choices = (credentials?.credential_choices || []).filter(
    (choice) => !choice.satisfied,
  );
  const failedProbes = probes.filter((probe) => !probe.ok);
  const missing = requirements.some((item) => item.status === "missing");
  const credentialFailed =
    !credentials || missing || choices.length > 0 || failedProbes.length > 0;
  const failedChecks = failedServerChecks(result, credentialFailed);
  const onlyUnreached =
    !ready &&
    failedProbes.length > 0 &&
    failedProbes.every((probe) => probe.retryable) &&
    !choices.length &&
    !missing &&
    !failedChecks.length;
  const headline = ready
    ? "Ready to build"
    : onlyUnreached
      ? "Couldn't finish the credential check, try again"
      : !credentialFailed && failedChecks.length
        ? `Needs attention: ${failedChecks.map((check) => check.label).join(", ")}`
        : "Credentials need attention";
  const headlineField = ready ? null : fieldOfCheck(firstFixable(result));

  return (
    <Box
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        overflow: "hidden",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        spacing={1.5}
        sx={{
          px: 1.5,
          minHeight: 36,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Typography sx={{ typography: "s1_2", fontWeight: 500 }}>
          Preflight
        </Typography>
        <Button
          size="small"
          onClick={onRun}
          startIcon={<Iconify icon="solar:refresh-linear" width={13} />}
        >
          Re-run
        </Button>
      </Stack>
      <Stack spacing={1.25} sx={{ p: 1.5 }} divider={<Divider />}>
        <Box>
          <Typography
            sx={{
              typography: "s1_2",
              fontWeight: 500,
              color: ready
                ? "status.success.fg"
                : onlyUnreached
                  ? "status.warning.fg"
                  : "status.danger.fg",
            }}
          >
            <PreflightFixLink field={headlineField}>
              {headline}
            </PreflightFixLink>
          </Typography>
          {credentials && (
            <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
              {`${credentials.scanned_files ?? 0} code file${credentials.scanned_files === 1 ? "" : "s"} scanned`}
              {credentials.detected_connectors?.length
                ? ` · Detected: ${credentials.detected_connectors.map(connectorLabel).join(", ")}`
                : ""}
            </Typography>
          )}
        </Box>
        {requirements.map((item) => (
          <Stack
            key={`${item.environment_name}:${item.purpose}`}
            direction="row"
            justifyContent="space-between"
            spacing={1}
          >
            <Box minWidth={0}>
              <Typography
                sx={{
                  typography: "s1",
                  fontWeight: 500,
                  fontFamily: "ui-monospace, Menlo, monospace",
                  overflowWrap: "anywhere",
                }}
              >
                {item.environment_name}
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
                {purposeLabel(item.purpose)}
                {item.kind === "file" ? " · Credential file" : ""}
              </Typography>
            </Box>
            <Typography
              sx={{
                typography: "s3",
                color:
                  item.status === "missing"
                    ? "status.danger.fg"
                    : "status.success.fg",
              }}
            >
              {requirementStatusLabel(item.status)}
            </Typography>
          </Stack>
        ))}
        {choices.map((choice) => (
          <Typography
            key={choice.id}
            sx={{ typography: "s3", color: "status.danger.fg" }}
          >
            Provide one credential set:{" "}
            {choice.options.map((option) => option.join(" + ")).join(" or ")}
          </Typography>
        ))}
        {probes.map((probe) => (
          <Box key={`${probe.provider}:${probe.aliases.join(",")}`}>
            <Typography
              sx={{
                typography: "s1",
                color: probe.ok
                  ? "status.success.fg"
                  : probe.retryable
                    ? "status.warning.fg"
                    : "status.danger.fg",
              }}
            >
              <PreflightFixLink
                field={
                  probe.ok ? null : fieldOfCheck(checkOfProbe(result, probe))
                }
              >
                {probe.label}:{" "}
                {probe.ok
                  ? "verified"
                  : probe.retryable
                    ? "not checked"
                    : "failed"}
              </PreflightFixLink>
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
              {probe.message}
            </Typography>
          </Box>
        ))}
        {failedChecks.map((check) => (
          <Box key={check.id}>
            <Typography sx={{ typography: "s1", color: "status.danger.fg" }}>
              <PreflightFixLink field={fieldOfCheck(check)}>
                {check.label}: failed
              </PreflightFixLink>
            </Typography>
            {check.detail && (
              <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
                {check.detail}
              </Typography>
            )}
            {check.fix && (
              <Typography sx={{ typography: "s3" }}>{check.fix}</Typography>
            )}
          </Box>
        ))}
        {!credentials && (
          <Typography sx={{ typography: "s3", color: "status.danger.fg" }}>
            Preflight did not return a credential report. Re-run before
            building.
          </Typography>
        )}
      </Stack>
    </Box>
  );
}

RuntimePreflight.propTypes = {
  status: PropTypes.oneOf(["idle", "running", "done", "error"]),
  canRun: PropTypes.bool,
  blockedReason: PropTypes.string,
  onRun: PropTypes.func,
  result: PropTypes.shape({
    ready_to_submit: PropTypes.bool,
    checks: PropTypes.array,
    credentials: PropTypes.object,
  }),
  error: PropTypes.object,
};
