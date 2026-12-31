import PropTypes from "prop-types";
import { useEffect, useId, useMemo, useState } from "react";
import {
  Box,
  Button,
  Checkbox,
  Radio,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import StatusBadge from "src/components/status-badge";
import SecretField from "../../buildDrawer/forms/shared/SecretField";
import { SECRET_VAR_NAME_RE } from "src/api/simulate-environments/conversationProjection";
import { replayBlockProps } from "src/utils/replay-block";
import { BUILD_QUESTION_COPY as C } from "../../workspace/workspace.constants";

const MONO = "ui-monospace, SFMono-Regular, Menlo, monospace";
const MAX_NON_SECRET_ENV_LENGTH = 512;
const SECRET_NAME_RE = SECRET_VAR_NAME_RE;

function remainingWarmSeconds(warmUntil, nowMs) {
  const target = Date.parse(warmUntil);
  if (!Number.isFinite(target)) return null;
  return Math.max(0, Math.floor((target - nowMs) / 1000));
}

function formatCountdown(remainingSeconds) {
  if (remainingSeconds == null) return null;
  const mins = Math.floor(remainingSeconds / 60);
  const secs = remainingSeconds % 60;
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

function formatExpiryDate(expiresAt) {
  const ts = Date.parse(expiresAt);
  if (!Number.isFinite(ts)) return null;
  try {
    return new Intl.DateTimeFormat(undefined, {
      month: "short",
      day: "numeric",
      year: "numeric",
    }).format(new Date(ts));
  } catch {
    return expiresAt;
  }
}

function formatEvidenceList(evidence) {
  if (!Array.isArray(evidence)) return [];
  return evidence
    .map((entry) => {
      if (!entry || typeof entry !== "object" || !entry.path) return null;
      return entry.line != null ? `${entry.path}:${entry.line}` : entry.path;
    })
    .filter(Boolean);
}

function normalizeOptions(question) {
  const raw = Array.isArray(question?.options) ? question.options : [];
  const lockfileLabels =
    C.types.choose_build_override.node_lockfile.optionLabels;
  return raw.map((opt) => {
    if (typeof opt === "string") {
      const label =
        question.type === "choose_build_override" &&
        question.subject === "node_lockfile" &&
        lockfileLabels[opt]
          ? lockfileLabels[opt]
          : opt;
      return { value: opt, label, description: undefined };
    }
    const value = opt?.value ?? opt?.label ?? String(opt);
    const label = opt?.label ?? value;
    return { value, label, description: opt?.description };
  });
}

function copyFor(question, evidenceList, isSecret) {
  const firstEvidence = evidenceList[0] || null;
  if (question.type === "supply_missing_env_var") {
    const spec = C.types.supply_missing_env_var;
    const forcedSecret = isSecret && !question.secret;
    return {
      title: question.title || spec.title(question.subject),
      body: question.body || spec.body(question.subject, firstEvidence),
      primary: forcedSecret
        ? spec.primarySecret
        : question.primary_label ||
          (isSecret ? spec.primarySecret : spec.primaryNonSecret),
    };
  }
  if (question.type === "choose_entrypoint") {
    const spec = C.types.choose_entrypoint;
    return {
      title: question.title || spec.title,
      body: question.body || spec.body,
      primary: question.primary_label || spec.primary,
    };
  }
  const overrideSpec =
    C.types.choose_build_override[question.subject] ||
    C.types.choose_build_override.fallback;
  return {
    title: question.title || overrideSpec.title,
    body: question.body || overrideSpec.body,
    primary: question.primary_label || overrideSpec.primary,
  };
}

function BuildOptionRow({
  label,
  description,
  selected,
  multi,
  onSelect,
  groupName,
}) {
  const descId = useId();
  return (
    <Box
      role={multi ? "checkbox" : "radio"}
      aria-label={label}
      aria-describedby={description ? descId : undefined}
      aria-checked={Boolean(selected)}
      tabIndex={0}
      onClick={onSelect}
      onKeyDown={(event) => {
        if (event.target !== event.currentTarget) return;
        if (event.key === " " || event.key === "Enter") {
          event.preventDefault();
          onSelect();
        }
      }}
      sx={{
        p: 1.25,
        borderRadius: "6px",
        cursor: "pointer",
        border: "1px solid",
        borderColor: selected ? "text.primary" : "divider",
        bgcolor: selected ? "action.selected" : "background.paper",
        "&:hover": { bgcolor: selected ? "action.selected" : "action.hover" },
        "&:focus-visible": {
          outline: "2px solid",
          outlineColor: "text.primary",
          outlineOffset: 2,
        },
      }}
    >
      <Stack direction="row" alignItems="flex-start" spacing={1.25}>
        {multi ? (
          <Checkbox
            checked={Boolean(selected)}
            tabIndex={-1}
            size="small"
            onChange={() => {}}
            inputProps={{ "aria-hidden": true }}
            sx={{ p: 0, mt: "1px", flexShrink: 0, pointerEvents: "none" }}
          />
        ) : (
          <Radio
            checked={Boolean(selected)}
            tabIndex={-1}
            size="small"
            name={groupName}
            onChange={() => {}}
            inputProps={{ "aria-hidden": true }}
            sx={{ p: 0, mt: "1px", flexShrink: 0, pointerEvents: "none" }}
          />
        )}
        <Box flex={1} minWidth={0}>
          <Typography
            sx={{
              typography: "s1",
              fontWeight: selected ? 500 : 400,
              color: "text.primary",
            }}
          >
            {label}
          </Typography>
          {description && (
            <Typography
              id={descId}
              sx={{ typography: "s3", color: "text.secondary", mt: 0.25 }}
            >
              {description}
            </Typography>
          )}
        </Box>
      </Stack>
    </Box>
  );
}
BuildOptionRow.propTypes = {
  label: PropTypes.string.isRequired,
  description: PropTypes.string,
  selected: PropTypes.bool,
  multi: PropTypes.bool,
  onSelect: PropTypes.func.isRequired,
  groupName: PropTypes.string,
};

export default function BuildQuestionCard({
  question,
  onAnswer,
  onAnswerSecret,
  onStop,
}) {
  const groupName = useId();
  const [envValue, setEnvValue] = useState("");
  const [selectedSingle, setSelectedSingle] = useState(null);
  const [selectedMulti, setSelectedMulti] = useState([]);
  const [submitting, setSubmitting] = useState(false);
  const [errorText, setErrorText] = useState(null);
  const [nowMs, setNowMs] = useState(() => Date.now());

  const isParked = Boolean(question.parked);
  const hasWarmWindow = !isParked && Boolean(question.warm_until);

  useEffect(() => {
    if (!hasWarmWindow) return undefined;
    setNowMs(Date.now());
    const id = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(id);
  }, [hasWarmWindow, question.warm_until]);

  const isEnvVar = question.type === "supply_missing_env_var";
  const isSecret =
    isEnvVar &&
    (Boolean(question.secret) ||
      SECRET_NAME_RE.test(String(question.subject || "")));
  const isMulti =
    question.type === "choose_build_override" && Boolean(question.multi);

  const evidenceList = useMemo(
    () => formatEvidenceList(question.evidence),
    [question.evidence],
  );
  const options = useMemo(() => normalizeOptions(question), [question]);
  const copy = useMemo(
    () => copyFor(question, evidenceList, isSecret),
    [question, evidenceList, isSecret],
  );

  const warmSecondsLeft = hasWarmWindow
    ? remainingWarmSeconds(question.warm_until, nowMs)
    : null;
  const countdown = formatCountdown(warmSecondsLeft);
  const warmExpired = warmSecondsLeft === 0;
  const expiryDate = question.expires_at
    ? formatExpiryDate(question.expires_at)
    : null;

  const canSubmit = isEnvVar
    ? envValue.trim().length > 0
    : isMulti
      ? selectedMulti.length > 0
      : selectedSingle !== null;

  const toggleMulti = (value) => {
    setSelectedMulti((prev) =>
      prev.includes(value)
        ? prev.filter((item) => item !== value)
        : [...prev, value],
    );
  };

  const handleSubmit = async () => {
    if (!canSubmit || submitting) return;
    setSubmitting(true);
    setErrorText(null);
    try {
      if (isSecret) {
        const secretToSend = envValue;
        setEnvValue("");
        await onAnswerSecret(secretToSend);
      } else if (isEnvVar) {
        await onAnswer(envValue.trim());
        setEnvValue("");
      } else if (isMulti) {
        await onAnswer(selectedMulti);
      } else {
        await onAnswer(selectedSingle);
      }
    } catch (error) {
      setErrorText(error?.message || "Couldn't submit your answer. Try again.");
    } finally {
      if (isSecret) setEnvValue("");
      setSubmitting(false);
    }
  };

  return (
    <Box
      data-testid="build-question-card"
      data-question-type={question.type}
      sx={{
        borderRadius: "8px",
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
        overflow: "hidden",
      }}
    >
      {/* Header */}
      <Stack spacing={0.75} sx={{ px: 2, py: 1.5 }}>
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          gap={1}
        >
          <StatusBadge
            role={isParked ? "warning" : "info"}
            variant="badge"
            label={isParked ? C.badge.parked : C.badge.waiting}
          />
          {question.question_id && (
            <Typography
              sx={{
                typography: "s3",
                fontFamily: MONO,
                color: "text.tertiary",
              }}
            >
              {question.subject}
            </Typography>
          )}
        </Stack>
        <Typography sx={{ typography: "m3", color: "text.primary" }}>
          {copy.title}
        </Typography>
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          {copy.body}
        </Typography>
        {evidenceList.length > 0 && (
          <Stack direction="row" flexWrap="wrap" gap={0.5} sx={{ pt: 0.25 }}>
            {evidenceList.map((loc) => (
              <Typography
                key={loc}
                component="code"
                sx={{
                  typography: "s3",
                  fontFamily: MONO,
                  color: "text.primary",
                  bgcolor: "action.hover",
                  px: 0.75,
                  py: 0.25,
                  borderRadius: "4px",
                }}
              >
                {loc}
              </Typography>
            ))}
          </Stack>
        )}
      </Stack>

      {/* Warm countdown or parked banner */}
      {(countdown || isParked) && (
        <Box
          data-testid={
            isParked ? "build-question-parked" : "build-question-countdown"
          }
          sx={{
            px: 2,
            py: 0.875,
            borderTop: "1px solid",
            borderBottom: "1px solid",
            borderColor: "divider",
            bgcolor: isParked ? "status.warning.bg" : "status.info.bg",
          }}
        >
          <Typography
            sx={{
              typography: "s3",
              color: isParked ? "status.warning.fg" : "status.info.fg",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {isParked
              ? [
                  C.parkedBanner,
                  expiryDate ? C.parkedExpires(expiryDate) : null,
                ]
                  .filter(Boolean)
                  .join(" ")
              : warmExpired
                ? C.warmExpiredBanner
                : C.warmBanner(countdown)}
          </Typography>
        </Box>
      )}

      {/* Typed control */}
      <Box sx={{ px: 2, py: 1.5 }}>
        {isSecret ? (
          <SecretField
            label={question.subject}
            required
            value={envValue}
            onChange={setEnvValue}
            placeholder={C.types.supply_missing_env_var.placeholderSecret}
            helper={
              question.helper_text ||
              C.types.supply_missing_env_var.secretHelper
            }
          />
        ) : isEnvVar ? (
          <Box>
            <Typography
              component="label"
              sx={{
                typography: "s3",
                fontWeight: 600,
                display: "block",
                mb: 0.5,
                color: "text.primary",
              }}
            >
              {question.subject}
            </Typography>
            <TextField
              {...replayBlockProps()}
              fullWidth
              size="small"
              value={envValue}
              onChange={(event) => setEnvValue(event.target.value)}
              placeholder={C.types.supply_missing_env_var.placeholderNonSecret}
              inputProps={{
                "aria-label": question.subject,
                maxLength: MAX_NON_SECRET_ENV_LENGTH,
                spellCheck: false,
              }}
              InputProps={{
                sx: { typography: "s1", fontFamily: MONO },
              }}
            />
          </Box>
        ) : (
          <Stack
            spacing={0.75}
            role={isMulti ? "group" : "radiogroup"}
            aria-label={copy.title}
          >
            {options.map((opt) => (
              <BuildOptionRow
                key={opt.value}
                label={opt.label}
                description={opt.description}
                selected={
                  isMulti
                    ? selectedMulti.includes(opt.value)
                    : selectedSingle === opt.value
                }
                multi={isMulti}
                onSelect={() =>
                  isMulti
                    ? toggleMulti(opt.value)
                    : setSelectedSingle(opt.value)
                }
                groupName={groupName}
              />
            ))}
          </Stack>
        )}

        {errorText && (
          <Typography
            role="alert"
            sx={{ typography: "s3", color: "status.danger.fg", mt: 1 }}
          >
            {errorText}
          </Typography>
        )}
      </Box>

      {/* Footer */}
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="flex-end"
        spacing={1}
        sx={{
          px: 2,
          py: 1.25,
          borderTop: "1px solid",
          borderColor: "divider",
        }}
      >
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={onStop}
          disabled={submitting}
        >
          {C.stopBuild}
        </Button>
        <Button
          size="small"
          variant="contained"
          color="primary"
          onClick={handleSubmit}
          disabled={!canSubmit || submitting}
        >
          {copy.primary}
        </Button>
      </Stack>
    </Box>
  );
}

BuildQuestionCard.propTypes = {
  question: PropTypes.shape({
    schema_version: PropTypes.number,
    source: PropTypes.string,
    message_id: PropTypes.string,
    kind: PropTypes.string,
    question_id: PropTypes.string,
    type: PropTypes.oneOf([
      "supply_missing_env_var",
      "choose_entrypoint",
      "choose_build_override",
    ]).isRequired,
    subject: PropTypes.string.isRequired,
    secret: PropTypes.bool,
    multi: PropTypes.bool,
    options: PropTypes.arrayOf(
      PropTypes.oneOfType([
        PropTypes.string,
        PropTypes.shape({
          value: PropTypes.string,
          label: PropTypes.string,
          description: PropTypes.string,
        }),
      ]),
    ),
    options_only: PropTypes.bool,
    evidence: PropTypes.arrayOf(
      PropTypes.shape({
        path: PropTypes.string.isRequired,
        line: PropTypes.number,
      }),
    ),
    warm_until: PropTypes.string,
    parked: PropTypes.bool,
    expires_at: PropTypes.string,
    title: PropTypes.string,
    body: PropTypes.string,
    helper_text: PropTypes.string,
    primary_label: PropTypes.string,
  }).isRequired,
  onAnswer: PropTypes.func.isRequired,
  onAnswerSecret: PropTypes.func.isRequired,
  onStop: PropTypes.func.isRequired,
};
