import useSimulationAccess from "../../hooks/useSimulationAccess";
import PropTypes from "prop-types";
import { useEffect, useId, useRef, useState } from "react";
import { enqueueSnackbar } from "notistack";
import { alpha } from "@mui/material/styles";
import {
  Box,
  Button,
  ButtonBase,
  CircularProgress,
  Stack,
  Switch,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import {
  PREFLIGHT_STATUS_RANK,
  formatPreflightElapsed,
  hasBlockingPreflightCheck,
  normalizePreflightCheck,
} from "src/api/simulate-environments/preflightChecks";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { CreditExhaustionBanner } from "src/components/CreditExhaustionBanner";
import SoonTag from "../../components/SoonTag";
import { uiOnlyText } from "../../uiOnlyText";
import {
  MAX_SCENARIOS,
  isValidScenarioCount,
} from "../../panels/scenarioCountRules";
import {
  MAX_PARALLELISM,
  PARALLELISM_COPY,
  clampParallelism,
  isParallelismOverLimit,
} from "../../parallelism.constants";
import ParallelismLimitError from "../../panels/ParallelismLimitError";
import {
  DISABLED_FALLBACK,
  choiceKeysHint,
  requirementDetail,
  unmetChoices,
} from "../../panels/preflightCopy";
import { isUncheckedProbe, keyGate } from "../../panels/keyGate";
import { connectorLabel } from "src/sections/agent-playground/connect/frameworkLabels";
import DisabledReason from "../../components/DisabledReason";
import KeysNotChecked from "../../components/KeysNotChecked";
import { sampleAgentFor, useConnectMode } from "../connectNewAgent";
import BuildSourceFields from "./shared/BuildSourceFields";
import RefusedValuesForm from "./RefusedValuesForm";
import TextLink from "./shared/TextLink";
import {
  checkOfProbe,
  fieldsOfCheck,
  fixFields,
} from "../../panels/preflightChecks";
import PreflightFixLink from "../../panels/PreflightFixLink";
import {
  BTN_SX,
  FILL_SX,
  INPUT_SX,
  ROW_BOX_SX,
  T12,
  chipSx,
  focusRing,
} from "../drawerStyles";

/*
  The pieces every setup form in the Build environment drawer is made of,
  sized and worded as in the design's connect forms.
*/

export const MONO = "ui-monospace, SFMono-Regular, Menlo, monospace";

/** A section label above a control: 12px semibold, quiet. */
export function Label({ children }) {
  return (
    <Typography
      sx={{
        ...T12,
        fontWeight: 600,
        color: "text.secondary",
        letterSpacing: 0.4,
      }}
    >
      {children}
    </Typography>
  );
}
Label.propTypes = { children: PropTypes.node };

/** Text with a trailing info icon whose tooltip says the rest. */
export function HintLine({ text, hint }) {
  return (
    <Box
      component="span"
      sx={{ display: "inline-flex", alignItems: "center", gap: 0.5 }}
    >
      {text}
      {hint && (
        <CustomTooltip show title={hint} arrow size="small">
          <Iconify
            icon="solar:info-circle-linear"
            width={13}
            aria-label={hint}
            sx={{ color: "text.disabled", cursor: "help", flexShrink: 0 }}
          />
        </CustomTooltip>
      )}
    </Box>
  );
}
HintLine.propTypes = { text: PropTypes.node, hint: PropTypes.string };

export function Helper({ children, error = false }) {
  if (!children) return null;
  return (
    <Typography
      role={error ? "alert" : undefined}
      sx={{ ...T12, color: error ? "error.main" : "text.secondary", mt: 0.5 }}
    >
      {children}
    </Typography>
  );
}
Helper.propTypes = { children: PropTypes.node, error: PropTypes.bool };

/** A labelled 28px input with its helper line. */
export function Field({
  label,
  required,
  helper,
  error,
  mono,
  multiline,
  minRows = 2,
  disabled,
  value,
  onChange,
  placeholder,
  type,
  inputProps,
  sx,
}) {
  const autoId = useId();
  const inputId = inputProps?.id || autoId;
  return (
    <Box sx={{ minWidth: 0, ...sx }}>
      {label && (
        <Typography
          component="label"
          htmlFor={inputId}
          sx={{ ...T12, fontWeight: 600, display: "block", mb: 0.5 }}
        >
          {label}
          {required && (
            <Box
              component="span"
              aria-hidden="true"
              sx={{ color: "error.main", ml: 0.5 }}
            >
              *
            </Box>
          )}
        </Typography>
      )}
      <TextField
        fullWidth
        size="small"
        disabled={disabled}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
        type={type}
        multiline={multiline}
        minRows={multiline ? minRows : undefined}
        error={!!error}
        autoComplete={type === "password" ? "new-password" : "off"}
        inputProps={{
          "aria-label": typeof label === "string" ? label : undefined,
          ...(required && { "aria-required": true }),
          spellCheck: false,
          ...inputProps,
          id: inputId,
        }}
        sx={{
          ...INPUT_SX,
          ...(mono
            ? {}
            : {
                "& .MuiInputBase-input": {
                  fontFamily: "inherit",
                  py: 0.75,
                  px: 1,
                  ...T12,
                },
              }),
        }}
      />
      <Helper error={!!error}>{error || helper}</Helper>
    </Box>
  );
}
Field.propTypes = {
  label: PropTypes.node,
  required: PropTypes.bool,
  helper: PropTypes.node,
  error: PropTypes.node,
  mono: PropTypes.bool,
  multiline: PropTypes.bool,
  minRows: PropTypes.number,
  disabled: PropTypes.bool,
  value: PropTypes.string,
  onChange: PropTypes.func.isRequired,
  placeholder: PropTypes.string,
  type: PropTypes.string,
  inputProps: PropTypes.object,
  sx: PropTypes.object,
};

/** A chip that picks one value: Voice or Chat, Public or Private. */
export function ChipToggle({
  label,
  icon,
  on,
  onClick,
  soon = false,
  fullWidth = false,
}) {
  return (
    <ButtonBase
      aria-pressed={on}
      disabled={soon}
      onClick={onClick}
      sx={{
        ...chipSx(on),
        justifyContent: "flex-start",
        ...(fullWidth && { width: "100%" }),
        "&.Mui-focusVisible": focusRing,
      }}
    >
      {icon && (
        <Iconify
          icon={icon}
          width={13}
          sx={{ color: on ? "text.primary" : "text.secondary" }}
        />
      )}
      <Box component="span" sx={{ color: soon ? "text.disabled" : "inherit" }}>
        {label}
      </Box>
      {soon && <SoonTag />}
    </ButtonBase>
  );
}
ChipToggle.propTypes = {
  label: PropTypes.node,
  icon: PropTypes.string,
  on: PropTypes.bool,
  onClick: PropTypes.func,
  soon: PropTypes.bool,
  fullWidth: PropTypes.bool,
};

/** Two or more short options in a 28px track, as Web or Phone. */
export function SegmentedToggle({ value, onChange, options, label }) {
  return (
    <Stack
      direction="row"
      role="group"
      aria-label={label}
      spacing={0.25}
      sx={{
        p: "2px",
        borderRadius: "6px",
        bgcolor: "action.hover",
        width: "fit-content",
        flexShrink: 0,
        alignSelf: "flex-start",
      }}
    >
      {options.map((o) => {
        const on = value === o.value;
        return (
          <ButtonBase
            key={o.value}
            aria-pressed={on}
            disabled={o.soon}
            onClick={() => onChange(o.value)}
            sx={{
              height: 24,
              px: 1.25,
              gap: 0.75,
              borderRadius: "4px",
              fontSize: 11,
              lineHeight: "22px",
              fontWeight: 500,
              color: on ? "text.primary" : "text.secondary",
              bgcolor: on ? "background.paper" : "transparent",
              boxShadow: (t) =>
                on ? `0 0 0 1px ${t.palette.divider}` : "none",
              "&:hover": { color: "text.primary" },
              "&.Mui-disabled": { color: "text.disabled" },
              "&.Mui-focusVisible": focusRing,
            }}
          >
            {o.label}
            {o.soon && <SoonTag sx={{ height: 18 }} />}
          </ButtonBase>
        );
      })}
    </Stack>
  );
}
SegmentedToggle.propTypes = {
  value: PropTypes.string,
  onChange: PropTypes.func.isRequired,
  options: PropTypes.arrayOf(
    PropTypes.shape({
      value: PropTypes.string,
      label: PropTypes.node,
      soon: PropTypes.bool,
    }),
  ).isRequired,
  label: PropTypes.string,
};

/** A bordered row with a title, a line and a switch at the end. */
export function ToggleRow({
  title,
  body,
  hint,
  checked,
  onChange,
  disabled = false,
  soon = false,
}) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.5}
      sx={{ ...ROW_BOX_SX, px: 1.75, py: 1.25 }}
    >
      <Box flex={1} minWidth={0}>
        <Typography sx={{ ...T12, fontWeight: 600 }}>{title}</Typography>
        {body && (
          <Typography sx={{ ...T12, color: "text.secondary", mt: 0.25 }}>
            <HintLine text={body} hint={hint} />
          </Typography>
        )}
      </Box>
      {soon && <SoonTag />}
      <Switch
        size="small"
        checked={!!checked}
        disabled={disabled || soon}
        onChange={(e) => onChange?.(e.target.checked)}
        inputProps={{ "aria-label": title }}
      />
    </Stack>
  );
}
ToggleRow.propTypes = {
  title: PropTypes.node,
  body: PropTypes.node,
  hint: PropTypes.string,
  checked: PropTypes.bool,
  onChange: PropTypes.func,
  disabled: PropTypes.bool,
  soon: PropTypes.bool,
};

/** A radio card: an icon, a label, a short line, and a check when picked. */
export function WhereOption({
  icon,
  label,
  short,
  hint,
  on,
  onClick,
  soon = false,
}) {
  return (
    <ButtonBase
      role="radio"
      aria-checked={on}
      aria-label={label}
      disabled={soon}
      onClick={onClick}
      sx={{
        display: "flex",
        alignItems: "flex-start",
        gap: 1.25,
        px: 1.5,
        py: 1.25,
        textAlign: "left",
        borderRadius: "6px",
        border: "1px solid",
        borderColor: on ? "text.primary" : "divider",
        bgcolor: (t) =>
          on ? alpha(t.palette.text.primary, 0.08) : "transparent",
        "&.Mui-focusVisible": focusRing,
      }}
    >
      <Iconify
        icon={icon}
        width={14}
        sx={{ color: "text.secondary", mt: 0.25, flexShrink: 0 }}
      />
      <Box flex={1} minWidth={0}>
        <Typography sx={{ ...T12, fontWeight: 600 }}>{label}</Typography>
        <Typography
          component="div"
          sx={{ ...T12, color: "text.secondary", mt: 0.25 }}
        >
          <HintLine text={short} hint={hint} />
        </Typography>
      </Box>
      {soon ? (
        <SoonTag />
      ) : (
        <Iconify
          icon={on ? "solar:check-circle-bold" : "solar:circle-linear"}
          width={14}
          sx={{ color: on ? "text.primary" : "text.disabled", flexShrink: 0 }}
        />
      )}
    </ButtonBase>
  );
}
WhereOption.propTypes = {
  icon: PropTypes.string,
  label: PropTypes.string,
  short: PropTypes.node,
  hint: PropTypes.string,
  on: PropTypes.bool,
  onClick: PropTypes.func,
  soon: PropTypes.bool,
};

/** A count row: title and line on the left, a small number box on the right. */
export function NumberRow({
  title,
  line,
  error,
  value,
  onChange,
  ariaLabel,
  disabled,
}) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.5}
      sx={{ ...ROW_BOX_SX, px: 1.5, py: 1 }}
    >
      <Box flex={1} minWidth={0}>
        <Typography sx={{ ...T12, fontWeight: 600 }}>{title}</Typography>
        <Typography
          sx={{ ...T12, color: error ? "error.main" : "text.secondary" }}
        >
          {error || line}
        </Typography>
      </Box>
      <TextField
        size="small"
        value={value}
        disabled={disabled}
        onChange={(e) => onChange(e.target.value)}
        error={!!error}
        inputProps={{ inputMode: "numeric", "aria-label": ariaLabel || title }}
        sx={{
          ...INPUT_SX,
          width: 96,
          flexShrink: 0,
          "& .MuiInputBase-root": { minHeight: 32 },
        }}
      />
    </Stack>
  );
}
NumberRow.propTypes = {
  title: PropTypes.node,
  line: PropTypes.node,
  error: PropTypes.node,
  value: PropTypes.string,
  onChange: PropTypes.func.isRequired,
  ariaLabel: PropTypes.string,
  disabled: PropTypes.bool,
};

/** How many scenarios the build generates, 1 to 1,000. Digits only. */
export function ScenarioRow({ value, onChange }) {
  const n = Number(value) || 0;
  const ok = isValidScenarioCount(value);
  const onInput = (raw) => {
    const digits = raw.replace(/\D/g, "").replace(/^0+/, "").slice(0, 4);
    onChange(
      digits && Number(digits) > MAX_SCENARIOS ? String(MAX_SCENARIOS) : digits,
    );
  };
  return (
    <NumberRow
      title="Scenarios to generate"
      line={`We'll generate ${n.toLocaleString()} scenario${n === 1 ? "" : "s"} when it builds. Set any number up to ${MAX_SCENARIOS.toLocaleString()}.`}
      error={ok ? null : `Between 1 and ${MAX_SCENARIOS.toLocaleString()}.`}
      value={value}
      onChange={onInput}
    />
  );
}
ScenarioRow.propTypes = {
  value: PropTypes.string,
  onChange: PropTypes.func.isRequired,
};

/** How many scenarios run at once in one sandbox (the build's parallelism). */
export function ParallelRow({ build }) {
  const {
    parallelismEnabled: enabled,
    parallelism,
    parallelismInput,
    admittedParallelism,
  } = build;
  // null until preflight answers: editable, with a hint that preflight checks it.
  const on = enabled !== false;
  // The notes the old Build tab showed: what a typed-over-the-limit value becomes, and
  // what preflight admits once it has run.
  const notes = [
    on &&
      !isParallelismOverLimit(parallelismInput) &&
      String(parallelismInput ?? "") !== String(parallelism) &&
      `Will use ${parallelism}.`,
    on &&
      typeof admittedParallelism === "number" &&
      PARALLELISM_COPY.admitted(admittedParallelism, parallelism),
  ].filter(Boolean);
  return (
    <NumberRow
      title={PARALLELISM_COPY.label}
      error={
        on && isParallelismOverLimit(parallelismInput) ? (
          <ParallelismLimitError />
        ) : null
      }
      line={
        <>
          {PARALLELISM_COPY.hint(enabled)}
          {notes.map((n) => (
            <Box
              key={n}
              component="span"
              sx={{ display: "block", color: "text.primary" }}
            >
              {n}
            </Box>
          ))}
        </>
      }
      value={on ? parallelismInput : "1"}
      onChange={build.setParallelism}
      disabled={!on}
    />
  );
}
ParallelRow.propTypes = { build: PropTypes.object.isRequired };

const IDLE_TEXT =
  "Preflight checks the source and credentials before building.";

const SUPPORTED_AGENTS_LINES = [
  "Languages: Python (3.11–3.14) and Node.js.",
  "Frameworks: LangGraph, Google ADK, CrewAI, LiveKit, Retell, Vapi, MCP, or HTTP chat.",
  "Requires a dependency manifest (pyproject.toml, requirements.txt, or package.json) and no committed secrets.",
];

const probeWord = (probe) => {
  if (probe.ok) return "Verified";
  if (probe.rejected) return "Rejected";
  return isUncheckedProbe(probe) ? "Not checked" : "Failed";
};

function candidatesOf(result) {
  const fromSource = Array.isArray(result?.source?.candidates)
    ? result.source.candidates
    : [];
  const fromChecks = (result?.checks || []).flatMap((check) =>
    Array.isArray(check?.candidates) ? check.candidates : [],
  );
  return [...new Set([...fromSource, ...fromChecks].filter(Boolean))];
}

const CREDENTIAL_REQUIREMENT_CHECK_IDS = new Set([
  "credentials_present",
  "credential_files",
]);
const CREDENTIAL_PROBE_CHECK_IDS = new Set([
  "credentials_valid",
  "provider_target",
  "phone_routing",
]);

// The rows a finished preflight lists, from static checks[] and the credential report.
function checksOf(result, probeOutcomes) {
  const serverChecks = Array.isArray(result?.checks) ? result.checks : [];
  const credentials = result?.credentials;
  const hasRequirementDetail = Boolean(
    credentials &&
      ((credentials.requirements || []).some(
        (r) => r.required || r.status === "configured",
      ) ||
        unmetChoices(result).length > 0),
  );
  const hasProbeDetail = Boolean(
    credentials && (credentials.probe || []).length > 0,
  );

  // Avoid duplicating legacy credential/source summary rows when the credential
  // report already renders the detailed per-key / per-provider rows (unless the
  // check itself carries a blocking status, reason_code, or path:line evidence).
  const checkRows = serverChecks
    .filter((check) => {
      if (
        hasRequirementDetail &&
        CREDENTIAL_REQUIREMENT_CHECK_IDS.has(check?.id) &&
        check?.status !== "block" &&
        !(Array.isArray(check?.evidence) && check.evidence.length > 0)
      ) {
        return false;
      }
      if (
        check?.status === "block" ||
        check?.reason_code ||
        (Array.isArray(check?.evidence) && check.evidence.length > 0)
      ) {
        return true;
      }
      if (
        credentials &&
        check?.id === "source" &&
        check?.status === "passed" &&
        !check?.detail
      ) {
        return false;
      }
      if (hasProbeDetail && CREDENTIAL_PROBE_CHECK_IDS.has(check?.id)) {
        return false;
      }
      return true;
    })
    .map((check, index) => ({
      ...normalizePreflightCheck(check, index),
      serverCheck:
        Boolean(credentials) &&
        (check?.status === "failed" || check?.status === "block"),
      fields:
        check?.status === "failed" ||
        check?.status === "block" ||
        check?.status === "warn"
          ? fieldsOfCheck(check)
          : [],
    }));

  if (!credentials && !checkRows.length) {
    return [
      {
        key: "report",
        label: "Credential report",
        detail: "Preflight did not return one. Re-run before building.",
        evidence: [],
        status: "block",
        role: "danger",
        word: "Failed",
        ok: false,
      },
    ];
  }

  let credentialRows = [];
  if (credentials) {
    const probes = credentials.probe || [];
    const accepted = new Set(
      probes.filter((p) => p.ok).flatMap((p) => p.aliases || []),
    );
    const { rejectedBy } = keyGate(result);
    const rejected = new Set(Object.keys(rejectedBy));
    const presentWord = (name) => {
      if (rejected.has(name)) return "Rejected";
      return accepted.has(name) ? "Verified" : "Provided";
    };
    const requirements = (credentials.requirements || [])
      .filter((r) => r.required || r.status === "configured")
      .map((r) => {
        const ok = r.status !== "missing" && !rejected.has(r.environment_name);
        return {
          key: `req:${r.environment_name}:${r.purpose}`,
          label: r.environment_name,
          detail: `${requirementDetail(r, rejectedBy)}${r.kind === "file" ? " · Credential file" : ""}`,
          evidence: [],
          status: ok ? "pass" : "block",
          ok,
          missing: r.status === "missing",
          word:
            r.status === "missing"
              ? "Missing"
              : presentWord(r.environment_name),
        };
      });
    const choices = unmetChoices(result).map((c) => ({
      key: `choice:${c.id}`,
      label: c.purpose || "Credential set",
      detail: choiceKeysHint(c),
      evidence: [],
      status: "block",
      ok: false,
      missing: true,
      word: "Missing",
    }));
    const probeRows = probes.map((p) => {
      const ok = !!p.ok;
      return {
        key: `probe:${p.provider}:${(p.aliases || []).join(",")}`,
        label: p.label,
        detail: p.message,
        evidence: [],
        status: ok ? "pass" : "block",
        ok,
        fields: ok ? [] : fieldsOfCheck(checkOfProbe(result, p)),
        ...(probeOutcomes && {
          word: probeWord(p),
          unreached: isUncheckedProbe(p),
        }),
      };
    });
    credentialRows = [...requirements, ...choices, ...probeRows];
  }

  return [...checkRows, ...credentialRows].sort(
    (a, b) =>
      (PREFLIGHT_STATUS_RANK[a.status] ?? 2) -
      (PREFLIGHT_STATUS_RANK[b.status] ?? 2),
  );
}

function SupportedAgentsHelper() {
  return (
    <Box
      data-testid="supported-agents-helper"
      sx={{
        px: 1.5,
        py: 1,
        borderTop: "1px solid",
        borderColor: "divider",
        bgcolor: "action.hover",
      }}
    >
      <Typography sx={{ ...T12, fontWeight: 600, color: "text.primary" }}>
        Supported agents
      </Typography>
      {SUPPORTED_AGENTS_LINES.map((line) => (
        <Typography key={line} sx={{ ...T12, color: "text.secondary" }}>
          {line}
        </Typography>
      ))}
    </Box>
  );
}

const toneOf = (ok, warn) =>
  ok ? "status.success.fg" : warn ? "status.warning.fg" : "status.danger.fg";

const rowToneOf = (check) => {
  if (check.status === "skipped") return "text.secondary";
  if (check.status === "warn") return "status.warning.fg";
  return toneOf(check.ok, check.missing || check.unreached);
};

/** The preflight row: a prompt to run it, then what it found. */
export function PreflightRow({
  build,
  canRun,
  blockedReason,
  onRun,
  onSelectSubfolder,
  readyTitle = "Ready to build",
  probeOutcomes = true,
  connectorName = connectorLabel,
}) {
  const { status } = build;
  const settled = status !== "idle" && status !== "running";
  const running = status === "running";
  const failedToRun = status === "error";
  const checks =
    settled && !failedToRun ? checksOf(build.result, probeOutcomes) : [];
  const failed = checks.filter((c) => !c.ok).length;
  const hasBlock =
    settled && !failedToRun && hasBlockingPreflightCheck(build.result);
  const ready =
    settled && !failedToRun && Boolean(build.readyToSubmit) && !hasBlock;
  const credentials = build.result?.credentials;
  const candidates = settled && !failedToRun ? candidatesOf(build.result) : [];
  const elapsedLabel =
    settled && !failedToRun
      ? formatPreflightElapsed(build.result?.elapsed_ms)
      : null;
  const missingOnly =
    settled &&
    !failedToRun &&
    !ready &&
    !hasBlock &&
    failed > 0 &&
    checks.every((c) => c.ok || c.missing);
  const unreachedOnly =
    settled &&
    !failedToRun &&
    !ready &&
    !hasBlock &&
    failed > 0 &&
    checks.every((c) => c.ok || c.unreached);
  // Only server checks failed: name them rather than count them.
  const failedRows = checks.filter((c) => !c.ok);
  const serverOnly = failedRows.every((c) => c.serverCheck);
  const title = failedToRun
    ? "Preflight couldn't run"
    : ready
      ? readyTitle
      : missingOnly
        ? `Add ${failed} required key${failed === 1 ? "" : "s"} to continue`
        : unreachedOnly
          ? "Couldn't finish the credential check, try again"
          : failed && serverOnly
            ? `Needs attention: ${failedRows.map((c) => c.label).join(", ")}`
            : failed
              ? `Needs attention: ${failed} of ${checks.length} check${checks.length === 1 ? "" : "s"} failed`
              : "Needs attention";
  const scannedFiles = credentials?.scanned_files ?? 0;
  const summary = failedToRun
    ? errorMessage(build.error)
    : credentials
      ? `${scannedFiles} source file${scannedFiles === 1 ? "" : "s"} scanned${credentials.detected_connectors?.length ? ` · Detected: ${credentials.detected_connectors.map(connectorName).join(", ")}` : ""}`
      : null;
  return (
    <Box data-testid="preflight-row" sx={{ ...ROW_BOX_SX, overflow: "hidden" }}>
      {settled ? (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 1.5,
            py: 1,
            borderBottom: checks.length ? "1px solid" : "none",
            borderColor: "divider",
          }}
        >
          <Iconify
            icon={
              ready ? "solar:check-circle-bold" : "solar:danger-triangle-bold"
            }
            width={14}
            sx={{
              color: toneOf(ready, missingOnly || unreachedOnly),
              flexShrink: 0,
            }}
          />
          <Box flex={1} minWidth={0}>
            <Typography sx={{ ...T12, fontWeight: 600 }}>
              <PreflightFixLink fields={ready ? [] : fixFields(build.result)}>
                {title}
              </PreflightFixLink>
            </Typography>
            {summary && (
              <Typography sx={{ ...T12, color: "text.secondary" }}>
                {summary}
              </Typography>
            )}
          </Box>
          <Button variant="outlined"
            size="small"
            onClick={onRun}
            startIcon={<Iconify icon="solar:refresh-linear" width={13} />}
            sx={{ ...BTN_SX, color: "text.secondary", flexShrink: 0 }}
          >
            Re-run
          </Button>
        </Stack>
      ) : (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.25}
          sx={{ px: 1.5, py: 1.125 }}
        >
          {running ? (
            <CircularProgress
              size={14}
              thickness={5}
              sx={{ color: "text.secondary", flexShrink: 0 }}
            />
          ) : (
            <Iconify
              icon="solar:shield-check-linear"
              width={14}
              sx={{ color: "text.secondary", flexShrink: 0 }}
            />
          )}
          <Typography
            sx={{
              ...T12,
              flex: 1,
              color: running ? "text.primary" : "text.secondary",
            }}
          >
            {running
              ? "Checking the source and credentials…"
              : (!canRun && blockedReason) || IDLE_TEXT}
          </Typography>
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={!canRun || running}
            onClick={onRun}
            sx={{ ...BTN_SX, flexShrink: 0 }}
          >
            Run preflight
          </Button>
        </Stack>
      )}
      {checks.map((c, i) => (
        <Stack
          key={c.key}
          direction="row"
          spacing={1.5}
          alignItems="flex-start"
          data-preflight-status={c.status}
          sx={{
            px: 1.5,
            py: 0.875,
            borderTop: i ? "1px solid" : "none",
            borderColor: "divider",
          }}
        >
          <Box flex={1} minWidth={0}>
            <Typography
              sx={{ ...T12, fontWeight: 600, overflowWrap: "anywhere" }}
            >
              <PreflightFixLink fields={c.fields}>{c.label}</PreflightFixLink>
            </Typography>
            {c.detail && (
              <Typography
                sx={{
                  ...T12,
                  color: "text.secondary",
                  overflowWrap: "anywhere",
                }}
              >
                {c.detail}
              </Typography>
            )}
            {c.fix && (
              <Typography sx={{ ...T12, overflowWrap: "anywhere" }}>
                {c.fix}
              </Typography>
            )}
            {c.evidence?.length > 0 && (
              <Stack direction="row" flexWrap="wrap" gap={0.5} sx={{ mt: 0.5 }}>
                {c.evidence.map((loc) => (
                  <Typography
                    key={loc}
                    component="code"
                    sx={{
                      ...T12,
                      fontFamily: MONO,
                      color: "text.primary",
                      bgcolor: "action.hover",
                      px: 0.625,
                      py: 0.125,
                      borderRadius: "4px",
                      overflowWrap: "anywhere",
                    }}
                  >
                    {loc}
                  </Typography>
                ))}
              </Stack>
            )}
          </Box>
          <Typography
            sx={{
              ...T12,
              fontWeight: 600,
              pt: 0.25,
              flexShrink: 0,
              color: rowToneOf(c),
            }}
          >
            {c.word || (c.ok ? "Verified" : "Failed")}
          </Typography>
        </Stack>
      ))}
      {candidates.length > 0 && (
        <Box
          data-testid="preflight-subfolder-candidates"
          sx={{
            px: 1.5,
            py: 0.875,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <Typography
            sx={{ ...T12, fontWeight: 600, color: "text.secondary", mb: 0.5 }}
          >
            Pick an agent folder
          </Typography>
          <Stack direction="row" flexWrap="wrap" gap={0.75}>
            {candidates.map((candidate) =>
              onSelectSubfolder ? (
                <Button
                  key={candidate}
                  size="small"
                  variant="outlined"
                  onClick={() => onSelectSubfolder(candidate)}
                  sx={{
                    ...BTN_SX,
                    fontFamily: MONO,
                    color: "text.primary",
                    borderColor: "divider",
                  }}
                >
                  {candidate}
                </Button>
              ) : (
                <Typography
                  key={candidate}
                  component="code"
                  sx={{
                    ...T12,
                    fontFamily: MONO,
                    color: "text.primary",
                    bgcolor: "action.hover",
                    px: 0.75,
                    py: 0.25,
                    borderRadius: "4px",
                  }}
                >
                  {candidate}
                </Typography>
              ),
            )}
          </Stack>
        </Box>
      )}
      {elapsedLabel && (
        <Box
          data-testid="preflight-elapsed"
          sx={{
            px: 1.5,
            py: 0.625,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <Typography
            sx={{
              ...T12,
              color: "text.tertiary",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {elapsedLabel}
          </Typography>
        </Box>
      )}
      {settled && !failedToRun && !ready && <SupportedAgentsHelper />}
    </Box>
  );
}
PreflightRow.propTypes = {
  build: PropTypes.object.isRequired,
  canRun: PropTypes.bool,
  blockedReason: PropTypes.string,
  onRun: PropTypes.func.isRequired,
  onSelectSubfolder: PropTypes.func,
  readyTitle: PropTypes.string,
  probeOutcomes: PropTypes.bool,
  connectorName: PropTypes.func,
};

const UI_ONLY_NOTICE =
  "This flow isn't wired to the API yet. Preflight shows sample checks and building is off.";
const CONNECT_NOTICE =
  "Connecting an agent here isn't wired to the API yet. Connect agent adds a sample agent to finish this setup.";

/** The top line of a UI-only form (the header carries its "UI only" pill). */
export function UiOnlyNotice({ text = UI_ONLY_NOTICE }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.25}
      sx={{ ...ROW_BOX_SX, px: 1.5, py: 1, mb: 1.75, bgcolor: "action.hover" }}
    >
      <Iconify
        icon="solar:info-circle-linear"
        width={14}
        sx={{ color: "text.secondary", flexShrink: 0 }}
      />
      <Typography sx={{ ...T12, color: "text.secondary" }}>{text}</Typography>
    </Stack>
  );
}
UiOnlyNotice.propTypes = { text: PropTypes.string };

const SAMPLE_PREFLIGHT_MS = 900;

/**
 * The build state of a UI-only form, shaped like usePanelBuild so the form
 * switches to the real hook the day its API lands. Preflight returns
 * `sampleChecks` as passed checks; "building" only says it isn't wired.
 */
export function useUiOnlyBuild(sampleChecks = []) {
  const [status, setStatus] = useState("idle");
  const [parallelismInput, setParallelismInput] = useState("1");
  const timer = useRef(null);
  useEffect(() => () => clearTimeout(timer.current), []);
  const resetPreflight = () => {
    clearTimeout(timer.current);
    setStatus("idle");
  };
  const done = status === "done";
  return {
    status,
    result: done
      ? {
          ready_to_submit: true,
          credentials: {
            scanned_files: 0,
            detected_connectors: [],
            requirements: sampleChecks.map((c) => ({
              environment_name: c.label,
              purpose: c.detail,
              required: true,
              status: "configured",
            })),
            credential_choices: [],
            probe: [],
          },
        }
      : null,
    error: null,
    readyToSubmit: done,
    canCommit: done,
    committing: false,
    parallelism: clampParallelism(parallelismInput),
    parallelismInput,
    parallelismEnabled: true,
    admittedParallelism: undefined,
    setParallelism: (v) => {
      setParallelismInput(String(v ?? ""));
      resetPreflight();
    },
    runPreflight: () => {
      setStatus("running");
      timer.current = setTimeout(() => setStatus("done"), SAMPLE_PREFLIGHT_MS);
    },
    resetPreflight,
    commitBuild: () =>
      enqueueSnackbar(
        uiOnlyText(
          "UI only: building from this flow isn't wired to the API yet.",
          "Building from this flow isn't available yet.",
        ),
        { variant: "info" },
      ),
    creditExhaustion: { error: null, onUpgrade: () => {}, onDismiss: () => {} },
  };
}

export function SourceLine({ where, onChange }) {
  return (
    <Typography
      component="div"
      data-testid="form-source-line"
      sx={{ ...T12, color: "text.secondary" }}
    >
      <Box component="span" sx={{ fontFamily: MONO, color: "text.primary" }}>
        {where}
      </Box>
      {" · "}
      <TextLink onClick={onChange}>Change</TextLink>
    </Typography>
  );
}
SourceLine.propTypes = {
  where: PropTypes.node,
  onChange: PropTypes.func.isRequired,
};

export function FormFooter({ start, hint, busyLabel, children }) {
  return (
    <Stack
      data-testid="form-footer"
      direction="row"
      alignItems="center"
      spacing={2}
      sx={{
        px: 2.5,
        py: 1.5,
        borderTop: "1px solid",
        borderColor: "divider",
        position: "sticky",
        bottom: 0,
        zIndex: 2,
        bgcolor: "background.paper",
      }}
    >
      {start}
      <Box flex={1} />
      {busyLabel ? (
        <Stack direction="row" alignItems="center" spacing={1}>
          <CircularProgress
            size={13}
            thickness={5}
            sx={{ color: "text.secondary" }}
          />
          <Typography sx={{ ...T12, color: "text.secondary" }}>
            {busyLabel}
          </Typography>
        </Stack>
      ) : (
        hint && (
          <Typography sx={{ ...T12, color: "text.secondary" }}>
            {hint}
          </Typography>
        )
      )}
      {children}
    </Stack>
  );
}
FormFooter.propTypes = {
  start: PropTypes.node,
  hint: PropTypes.node,
  busyLabel: PropTypes.node,
  children: PropTypes.node,
};

/**
 * The card every setup form sits in: its intro, its fields, the scenario
 * count, parallel worlds and preflight, then a footer that stays at the
 * drawer's bottom edge. `hint` says why the build can't start yet; preflight's
 * own state is added here. While the build is being created the drawer is told
 * (`onBusyChange`) so nothing closes it mid-request.
 *
 * Opened to connect an agent (in connect mode), the form only connects: no
 * scenario count or parallel worlds, a sample preflight that's optional, and
 * "Connect agent" adds a sample agent once the fields are filled. Nothing
 * reaches the build API.
 */
export function FormCard({
  intro,
  children,
  build,
  scenarioCount,
  onScenarioCount,
  canRun,
  blockedReason,
  onRun,
  onSelectSubfolder,
  hint,
  onBusyChange,
  uiOnly = false,
  fill = false,
  valuesInline = false,
}) {
  const connect = useConnectMode();
  // An environment's Connect agent (UI only) finishes with a sample agent.
  const sampleConnect = connect?.sample ? connect : null;
  const sample = useUiOnlyBuild(
    sampleConnect
      ? [
          {
            label: sampleConnect.item.name,
            detail: "Reached with these details",
          },
        ]
      : [],
  );
  const { canEdit } = useSimulationAccess();
  const supported = !connect && !uiOnly;
  const filled = fill && !connect;
  const reviewingSources = Boolean(build.sources?.selection);
  useEffect(() => {
    onBusyChange?.(build.committing);
  }, [build.committing, onBusyChange]);
  useEffect(() => () => onBusyChange?.(false), [onBusyChange]);

  const countOk = isValidScenarioCount(scenarioCount);
  const parallelOk = !(
    build.parallelismEnabled !== false &&
    isParallelismOverLimit(build.parallelismInput)
  );
  const footerHint = sampleConnect
    ? hint || null
    : !supported
      ? "This setup is unavailable."
      : hint ||
        (!countOk
          ? `Scenarios to generate: 1 to ${MAX_SCENARIOS.toLocaleString()}`
          : !parallelOk
            ? `Parallel worlds: 1 to ${MAX_PARALLELISM}`
            : !build.canCommit
              ? build.status === "done" &&
                !build.valuesRefusedAtBuild &&
                build.keys?.blocked
                ? build.keys.reason
                : build.valuesToFix?.length || build.agentValuesToFix?.length
                  ? valuesInline && !build.agentValuesToFix?.length
                    ? "Update the highlighted values above, then run preflight again"
                    : "Update the values above to continue"
                  : build.status === "done" || build.status === "error"
                    ? "Fix what preflight found, then run it again"
                    : "Run preflight first"
              : null);
  const uncheckedKeys =
    build.status === "done" &&
    !build.readyToSubmit &&
    build.canCommit &&
    build.keys?.unchecked?.length
      ? build.keys.unchecked
      : null;
  const disabled = !canEdit || !!footerHint || build.sources?.blocked;
  const disabledReason =
    footerHint ||
    (!canEdit
      ? "You don't have permission to build environments"
      : DISABLED_FALLBACK);

  return (
    <Box
      data-testid="form-card"
      sx={
        filled
          ? FILL_SX
          : {
              border: "1px solid",
              borderColor: "divider",
              borderRadius: "8px",
              bgcolor: "background.paper",
              overflow: "clip",
            }
      }
    >
      <Box sx={{ p: 2.5, ...(filled && { flex: 1 }) }}>
        {connect ? (
          <UiOnlyNotice text={CONNECT_NOTICE} />
        ) : (
          uiOnly && <UiOnlyNotice />
        )}
        {intro && (
          <Typography sx={{ ...T12, color: "text.secondary", mb: 1.75 }}>
            {intro}
          </Typography>
        )}
        <Stack spacing={1.75}>{children}</Stack>
        <Stack spacing={1.25} sx={{ mt: 1.75 }}>
          {sampleConnect && (
            <PreflightRow
              build={sample}
              canRun={canRun && canEdit}
              blockedReason={blockedReason}
              onRun={sample.runPreflight}
              readyTitle="Ready to connect"
            />
          )}
          {supported && (
            <>
              <ScenarioRow value={scenarioCount} onChange={onScenarioCount} />
              <ParallelRow build={build} />
              {canEdit && build.sources && (
                <BuildSourceFields
                  sources={build.sources}
                  disabled={build.committing}
                />
              )}
              <PreflightRow
                build={build}
                canRun={canRun && canEdit && parallelOk}
                blockedReason={blockedReason}
                onRun={onRun}
                onSelectSubfolder={onSelectSubfolder}
              />
              {uncheckedKeys && <KeysNotChecked names={uncheckedKeys} />}
              <RefusedValuesForm
                build={build}
                canEdit={canEdit}
                valuesInline={valuesInline}
              />
              <CreditExhaustionBanner
                error={build.creditExhaustion.error}
                onUpgrade={build.creditExhaustion.onUpgrade}
                onDismiss={build.creditExhaustion.onDismiss}
              />
            </>
          )}
        </Stack>
      </Box>
      <FormFooter
        hint={disabled ? footerHint : null}
        busyLabel={
          build.committing
            ? reviewingSources
              ? "Preparing source review…"
              : "Building the environment…"
            : null
        }
      >
        <DisabledReason
          disabled={disabled && !build.committing}
          reason={disabledReason}
        >
          <Button
            size="medium"
            variant="contained"
            color="primary"
            disabled={disabled || build.committing}
            onClick={
              sampleConnect
                ? () =>
                    sampleConnect.onConnected(
                      sampleAgentFor(
                        sampleConnect.item,
                        sampleConnect.modality,
                      ),
                    )
                : build.commitBuild
            }
            startIcon={<Iconify icon="solar:link-circle-linear" width={13} />}
            sx={{ ...BTN_SX, flexShrink: 0 }}
          >
            {sampleConnect
              ? "Connect agent"
              : reviewingSources
                ? "Review sources"
                : "Connect and build environment"}
          </Button>
        </DisabledReason>
      </FormFooter>
    </Box>
  );
}
FormCard.propTypes = {
  // The design without its API yet: sample preflight, no real build.
  uiOnly: PropTypes.bool,
  fill: PropTypes.bool,
  valuesInline: PropTypes.bool,
  intro: PropTypes.node,
  children: PropTypes.node,
  build: PropTypes.object.isRequired,
  scenarioCount: PropTypes.string,
  onScenarioCount: PropTypes.func.isRequired,
  canRun: PropTypes.bool,
  blockedReason: PropTypes.string,
  onRun: PropTypes.func.isRequired,
  onSelectSubfolder: PropTypes.func,
  hint: PropTypes.string,
  onBusyChange: PropTypes.func,
};
