import React, { useState } from "react";
import ClosableDialog from "src/components/custom-dialog/closable-dialog";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  InputAdornment,
  LinearProgress,
  MenuItem,
  Radio,
  RadioGroup,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import {
  errorMessage,
  unitWords,
  useEnableTopics,
  useDisableTopics,
  useSaveTopicsConfig,
  useSetupPreview,
  useStartSetupPreview,
} from "../api/configApi";
import { AgentDescription } from "./customize/customizeParts";
import { describedBody } from "./customize/settingsModel";
import {
  capToUsdInput,
  creditsAsUsd,
  isUsdInput,
  usdInputToCap,
} from "./creditUnit";
import { useLiveRead } from "./liveApi";
import { panel, titleStyle } from "../TopicAttention";

const levels = [
  ["fast", "Fast"],
  ["balanced", "Balanced"],
  ["thorough", "Thorough"],
];

function Preview({ preview, unit }) {
  const result = preview.data;
  if (preview.isError || result?.status === "failed")
    return (
      <Alert severity="warning">The preview could not finish. Try again.</Alert>
    );
  if (!result || result.status === "running")
    return <LinearProgress aria-label="Reading sample" />;
  const topics = (result.topics ?? [])
    .filter((item) => item.lens === "want")
    .slice(0, 4);
  return (
    <Box sx={{ ...panel, p: 1.5 }}>
      <Typography component="h3" sx={titleStyle}>
        Sample · {formatCount(result.sampled)} {unit.many}
      </Typography>
      {topics.map((topic, i) => (
        <Stack
          key={i}
          direction="row"
          alignItems="center"
          gap={1}
          sx={{ mt: 1 }}
        >
          <Typography variant="s1" noWrap sx={{ flex: 1 }}>
            {topic.name}
          </Typography>
          <LinearProgress
            variant="determinate"
            value={Math.min(
              100,
              (100 * topic.sessions) / (result.sampled || 1),
            )}
            sx={{ flex: 1 }}
          />
          <Typography variant="s1">{formatCount(topic.sessions)}</Typography>
        </Stack>
      ))}
      {!topics.length && (
        <Typography variant="s1" color="text.secondary">
          No groups in the sample
        </Typography>
      )}
    </Box>
  );
}
Preview.propTypes = {
  preview: PropTypes.object.isRequired,
  unit: PropTypes.object.isRequired,
};

export default function LiveSettings({ projectId, config, onClose }) {
  const starting = !["live", "paused_credits", "backfilling"].includes(
    config.status,
  );
  const paused = config.status === "paused_credits";
  // The saved choice, not how the last sessions were read: those fall back to
  // basic while no model answers, and saving that would turn the model off.
  const savedMode =
    config.basic_only == null
      ? config.reading_mode ?? "basic"
      : config.basic_only
        ? "basic"
        : "model";
  const [mode, setMode] = useState(starting ? "basic" : savedMode);
  const [rate, setRate] = useState(
    String(Math.round((config.coverage_rate ?? 1) * 100)),
  );
  const [quiet, setQuiet] = useState(
    String(Math.max(1, Math.ceil((config.readiness_s ?? 600) / 60))),
  );
  const [model, setModel] = useState(config.reading_model || "fast");
  const [about, setAbout] = useState(config.agent_description ?? "");
  // In US dollars, as it is shown and typed (creditUnit); as it was when the
  // dialog opened, though the settings may be read again meanwhile.
  const [savedLimit] = useState(() => capToUsdInput(config.credits?.cap));
  const [limit, setLimit] = useState(savedLimit);
  // The field says "" for text that is no number ("1e309", "-"), as it does
  // where it is empty: that must not take the limit away.
  const [limitUnread, setLimitUnread] = useState(false);
  const [redact, setRedact] = useState(config.redact_pii !== false);
  const [stop, setStop] = useState(false);
  const [error, setError] = useState("");
  const [confirmAI, setConfirmAI] = useState(false);
  const [previewId, setPreviewId] = useState(null);
  const save = useSaveTopicsConfig();
  const enable = useEnableTopics();
  const disable = useDisableTopics();
  const preview = useStartSetupPreview();
  const reading = useSetupPreview(previewId);
  const pricing = useLiveRead("pricing", { project_id: projectId });
  const unit = unitWords(config);
  const billed = Boolean(pricing.data?.billed);
  const price = pricing.data?.per_1k?.topics?.[model];
  const basic = mode === "basic";
  const switchingToAI = !basic && config.reading_mode !== "model";
  const rateOK =
    Number(rate) > 0 && Number(rate) <= 100 && Number.isFinite(Number(rate));
  const capOK = !limitUnread && isUsdInput(limit);
  const busy =
    save.isPending ||
    enable.isPending ||
    disable.isPending ||
    preview.isPending;
  const cannotQuote =
    !pricing.data || pricing.isError || (billed && !Number.isFinite(price));
  const quietOK =
    Number.isInteger(Number(quiet)) &&
    Number(quiet) >= 1 &&
    Number(quiet) <= 1440;
  const canSave =
    !busy &&
    rateOK &&
    capOK &&
    quietOK &&
    (basic || (!cannotQuote && confirmAI));
  const saveSettings = async () => {
    const saved = await save.mutateAsync({
      project_id: projectId,
      reading_mode: mode,
      coverage_rate: Number(rate) / 100,
      readiness_s: Number(quiet) * 60,
      redact_pii: redact,
      ...(!basic ? { reading_model: model } : {}),
      ...describedBody(config, about, basic),
      ...((billed && limit !== savedLimit) || switchingToAI
        ? { credit_cap: usdInputToCap(limit) }
        : {}),
    });
    if (saved?.reading_mode !== mode)
      throw new Error(
        "Reading mode was not confirmed. Refresh before turning on Topics.",
      );
  };
  const startPreview = async () => {
    setError("");
    try {
      // The sample is read as the saved settings say (the model, and whether
      // personal data is redacted first), so what is on screen is saved.
      await saveSettings();
      const result = await preview.mutateAsync({ project_id: projectId });
      if (!result?.preview_id) throw new Error("No preview was returned.");
      setPreviewId(result.preview_id);
    } catch (err) {
      setError(errorMessage(err, "Could not start the preview."));
    }
  };
  const apply = async () => {
    if (busy || (!stop && !canSave)) return;
    setError("");
    try {
      if (stop) {
        await disable.mutateAsync({ project_id: projectId });
      } else {
        await saveSettings();
        if (starting || paused)
          await enable.mutateAsync({
            project_id: projectId,
            confirm: true,
            ...(!basic && reading.data?.status === "done"
              ? { preview_id: previewId }
              : {}),
          });
      }
      enqueueSnackbar(
        stop
          ? "Live Topics turned off"
          : starting || paused
            ? "Live Topics enabled"
            : "Topics settings saved",
        { variant: "success" },
      );
      onClose();
    } catch (err) {
      setError(errorMessage(err, "Could not update Topics. Try again."));
    }
  };
  return (
    <ClosableDialog
      open
      fullWidth
      maxWidth="sm"
      aria-labelledby="live-topics-settings"
      onClose={() => {
        if (!busy) onClose();
      }}
    >
      <DialogTitle id="live-topics-settings">
        {stop ? "Turn off live Topics?" : "Live Topics"}
      </DialogTitle>
      <DialogContent>
        {stop ? (
          <Typography variant="body2">
            Stop sorting new {unit.many}. Previously sorted data follows your
            retention settings.
          </Typography>
        ) : (
          <Stack gap={2} sx={{ pt: 0.75 }}>
            <RadioGroup
              aria-label="Reading mode"
              value={mode}
              onChange={(_, next) => {
                setMode(next);
                setConfirmAI(false);
                setError("");
              }}
            >
              <Box
                sx={{
                  display: "grid",
                  gridTemplateColumns: { xs: "1fr", sm: "1fr 1fr" },
                  gap: 1.5,
                }}
              >
                {[
                  ["basic", "Basic", "Local embeddings · no generation fees"],
                  ["model", "AI-assisted", "Use your configured model"],
                ].map(([key, label, note]) => (
                  <Box
                    key={key}
                    sx={{
                      ...panel,
                      px: 1.5,
                      pb: 1.5,
                      borderColor: key === mode ? "text.secondary" : "divider",
                    }}
                  >
                    <FormControlLabel
                      value={key}
                      control={<Radio size="small" />}
                      label={label}
                    />
                    <Typography
                      variant="s1"
                      color="text.secondary"
                      display="block"
                    >
                      {note}
                    </Typography>
                  </Box>
                ))}
              </Box>
            </RadioGroup>
            {!basic && (
              <TextField
                size="small"
                select
                label="Reading model"
                value={model}
                onChange={(e) => {
                  setModel(e.target.value);
                  setConfirmAI(false);
                }}
              >
                {levels.map(([key, label]) => (
                  <MenuItem key={key} value={key}>
                    {label}
                  </MenuItem>
                ))}
              </TextField>
            )}
            {!basic && (
              <AgentDescription
                value={about}
                onChange={setAbout}
                one={unit.one}
              />
            )}
            <Stack direction={{ xs: "column", sm: "row" }} gap={1.5}>
              <TextField
                size="small"
                label="Coverage (%)"
                type="number"
                inputProps={{ min: 1, max: 100, step: 1 }}
                value={rate}
                onChange={(e) => {
                  setRate(e.target.value);
                  setConfirmAI(false);
                }}
                error={!rateOK}
                fullWidth
              />
              <TextField
                size="small"
                label="Quiet time (minutes)"
                type="number"
                inputProps={{ min: 1, max: 1440, step: 1 }}
                value={quiet}
                onChange={(e) => setQuiet(e.target.value)}
                error={!quietOK}
                fullWidth
              />
              {billed && (
                <TextField
                  size="small"
                  label="Monthly credit limit (USD)"
                  placeholder="Organization limit"
                  type="number"
                  inputProps={{ min: 0, step: "any" }}
                  InputProps={{
                    startAdornment: (
                      <InputAdornment position="start">$</InputAdornment>
                    ),
                  }}
                  value={limit}
                  error={!capOK}
                  onInput={(e) => setLimitUnread(e.target.validity.badInput)}
                  onChange={(e) => {
                    setLimit(e.target.value);
                    setConfirmAI(false);
                  }}
                  fullWidth
                />
              )}
            </Stack>
            {billed && (
              <Stack direction="row" gap={2} flexWrap="wrap">
                <Typography variant="s1">
                  Used this month · {creditsAsUsd(pricing.data.cap?.used)}
                </Typography>
                {!basic && Number.isFinite(price) && (
                  <Typography variant="s1">
                    Est. {creditsAsUsd(price)} / 1,000 {unit.many}
                  </Typography>
                )}
              </Stack>
            )}
            {!basic && cannotQuote && (
              <Alert
                severity="warning"
                action={
                  <Button size="small" onClick={() => pricing.refetch()}>
                    Retry
                  </Button>
                }
              >
                Pricing unavailable. AI-assisted sorting is on hold.
              </Alert>
            )}
            <FormControlLabel
              control={
                <Checkbox
                  size="small"
                  checked={redact}
                  onChange={(_, next) => setRedact(next)}
                />
              }
              label="Redact personal information"
            />
            {!basic && (
              <>
                <FormControlLabel
                  control={
                    <Checkbox
                      size="small"
                      checked={confirmAI}
                      onChange={(_, next) => setConfirmAI(next)}
                    />
                  }
                  label={
                    billed
                      ? "I understand that model calls use AI credits."
                      : "My configured provider may charge for model calls."
                  }
                />
                {starting && (
                  <Stack gap={1}>
                    <Button
                      variant="outlined"
                      color="inherit"
                      disabled={
                        busy ||
                        cannotQuote ||
                        !confirmAI ||
                        reading.data?.status === "running"
                      }
                      onClick={startPreview}
                    >
                      Preview sample
                    </Button>
                    {previewId && <Preview preview={reading} unit={unit} />}
                  </Stack>
                )}
              </>
            )}
          </Stack>
        )}
        {error && (
          <Alert severity="error" sx={{ mt: 1.5 }}>
            {error}
          </Alert>
        )}
      </DialogContent>
      <DialogActions sx={{ flexWrap: "wrap", gap: 1 }}>
        {!starting && !stop && (
          <Button color="error" disabled={busy} onClick={() => setStop(true)}>
            Turn off
          </Button>
        )}
        <Box sx={{ flex: 1 }} />
        <Button
          color="inherit"
          disabled={busy}
          onClick={stop ? () => setStop(false) : onClose}
        >
          {stop ? "Back" : "Cancel"}
        </Button>
        <Button
          disabled={stop ? busy : !canSave}
          variant="contained"
          color={stop ? "error" : "inherit"}
          onClick={apply}
        >
          {stop
            ? "Turn off Topics"
            : paused
              ? "Resume Topics"
              : starting
                ? "Turn on Topics"
                : "Save settings"}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}
LiveSettings.propTypes = {
  projectId: PropTypes.string.isRequired,
  config: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
};
