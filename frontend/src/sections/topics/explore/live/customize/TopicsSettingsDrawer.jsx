import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  FormControlLabel,
  InputAdornment,
  MenuItem,
  Radio,
  RadioGroup,
  Stack,
  Switch,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
  Typography,
} from "@mui/material";
import { useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import {
  capitalised,
  errorMessage,
  unitWords,
  useDisableTopics,
  useEnableTopics,
  useProjectEnvironments,
  useSaveTopicsConfig,
} from "../../api/configApi";
import {
  createTopicAlert,
  refreshAlerts,
  updateTopicAlert,
  useTopicAlerts,
} from "../../api/alertsApi";
import {
  capToUsdInput,
  creditsAsUsd,
  isUsdInput,
  usdInputToCap,
} from "../creditUnit";
import { useLiveRead } from "../liveApi";
import CustomizeDrawer from "./CustomizeDrawer";
import { AgentDescription, CountBars, InfoTip } from "./customizeParts";
import {
  LANGUAGES,
  NO_WEBHOOK,
  READING_MODELS,
  alertChanges,
  describedBody,
  environmentChoices,
  isVoiceUnitConfig,
  lensesBody,
  lensesChanged,
  needsWebhook,
  projectAlerts,
  readLabel,
  savedText,
  switchable,
  unitChoicesFor,
  weekCredits,
  weekUnits,
} from "./settingsModel";

// Topics settings for a project where Topics is on: coverage and what it
// costs a week, how units are read, what is read, the groupings, the
// language of topic names, privacy, alerts and how long to wait after the
// last message. Save applies them to new units within about the wait.
// Turning Topics off for the project stops reading its units.

const SECTION = { borderTop: 1, borderColor: "divider", pt: 2 };

function Section({ id, title, help, children }) {
  return (
    <Box component="section" aria-labelledby={`settings-${id}`} sx={SECTION}>
      <Stack direction="row" alignItems="center" gap={0.75} sx={{ mb: 1.5 }}>
        <Typography
          id={`settings-${id}`}
          variant="m3"
          component="h3"
          tabIndex={-1}
          sx={{ outline: 0 }}
        >
          {title}
        </Typography>
        {help && <InfoTip title={help} label={title} />}
      </Stack>
      <Stack gap={1.5}>{children}</Stack>
    </Box>
  );
}
Section.propTypes = {
  id: PropTypes.string.isRequired,
  title: PropTypes.string.isRequired,
  help: PropTypes.string,
  children: PropTypes.node,
};

// A label (with its help as a tooltip) and its control on one line.
function Row({ label, help, children }) {
  return (
    <Stack direction="row" alignItems="center" gap={1.5}>
      <Tooltip title={help ?? ""} arrow placement="top-start">
        <Typography variant="s1" sx={{ flex: 1, minWidth: 0 }}>
          {label}
        </Typography>
      </Tooltip>
      {children}
    </Stack>
  );
}
Row.propTypes = {
  label: PropTypes.node.isRequired,
  help: PropTypes.string,
  children: PropTypes.node,
};

const whole = (value) => Number.isInteger(Number(value));
const within = (value, low, high) =>
  whole(value) && Number(value) >= low && Number(value) <= high;

export default function TopicsSettingsDrawer({
  projectId,
  projectName,
  config,
  onAddGrouping,
  onClose,
  section = null,
}) {
  const client = useQueryClient();
  // Opened at one section ("Group settings" on the map opens Group by
  // options): it scrolls into view and takes focus once the drawer is open.
  useEffect(() => {
    if (!section) return undefined;
    const id = setTimeout(() => {
      const heading = document.getElementById(`settings-${section}`);
      heading?.scrollIntoView?.({ block: "start" });
      heading?.focus?.();
    }, 0);
    return () => clearTimeout(id);
  }, [section]);
  const units = unitWords(config);
  const paused = config.status === "paused_credits";
  const savedRate = config.coverage_rate ?? 1;
  const savedMode =
    config.basic_only == null
      ? config.reading_mode ?? "basic"
      : config.basic_only
        ? "basic"
        : "model";
  const [mode, setMode] = useState(savedMode);
  const [model, setModel] = useState(config.reading_model || "fast");
  const [about, setAbout] = useState(config.agent_description ?? "");
  const [all, setAll] = useState(savedRate >= 1);
  const [sample, setSample] = useState(
    String(savedRate < 1 ? Math.round(savedRate * 100) : 20),
  );
  const [environment, setEnvironment] = useState(config.environment ?? "");
  const [enabled, setEnabled] = useState(() =>
    Object.fromEntries(
      switchable(config).map((l) => [l.id, l.enabled !== false]),
    ),
  );
  const [language, setLanguage] = useState(config.naming_language ?? "");
  const [on, setOn] = useState(true);
  const [redact, setRedact] = useState(Boolean(config.redact_pii));
  const [wait, setWait] = useState(
    String(Math.max(1, Math.ceil((config.readiness_s ?? 600) / 60))),
  );
  // In US dollars, as it is shown and typed (creditUnit); as it was when the
  // drawer opened, though the settings may be read again meanwhile.
  const [savedCap] = useState(() => capToUsdInput(config.credits?.cap));
  const [cap, setCap] = useState(savedCap);
  // The field says "" for text that is no number ("1e309", "-"), as it does
  // where it is empty: that must not take the limit away.
  const [capUnread, setCapUnread] = useState(false);
  const capOK = !capUnread && isUsdInput(cap);
  const [consent, setConsent] = useState(false);
  const [alerts, setAlerts] = useState(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const save = useSaveTopicsConfig();
  const enable = useEnableTopics();
  const disable = useDisableTopics();
  const pricing = useLiveRead("pricing", { project_id: projectId });
  // The environments the spans name in the attribute Topics filters on
  // (deployment.environment), as the setup page reads them: Observe's own
  // environment list is another field, so its values matched nothing here.
  const environmentRead = useProjectEnvironments(projectId);
  const environments = environmentChoices(
    [{ values: environmentRead.data ?? [] }],
    config.environment,
  );
  const existing = useTopicAlerts(projectId);
  const saved = projectAlerts(existing.data?.alerts);
  useEffect(() => {
    if (alerts || !existing.data) return;
    const kinds = projectAlerts(existing.data.alerts);
    const isOn = (kind) => Boolean(kinds[kind]) && kinds[kind].status === "on";
    setAlerts({
      webhook: "",
      // A new alert with no webhook sends where any Topics alert of the
      // project already does, a topic's own included.
      hasSlack: (existing.data.alerts ?? []).some((a) => a.send_to?.slack),
      newTopic: isOn("new_topic"),
      drop: isOn("measure_drop_points"),
      dropPts: String(
        Math.round((kinds.measure_drop_points?.threshold ?? 0.1) * 100),
      ),
      grow: isOn("volume_jump"),
      growPct: String(Math.round(kinds.volume_jump?.threshold ?? 50)),
    });
  }, [alerts, existing.data]);

  const basic = mode === "basic";
  const billed = Boolean(pricing.data?.billed);
  const prices = pricing.data?.per_1k?.topics ?? {};
  const rate = all ? 1 : Number(sample) / 100;
  const perWeek = weekUnits(pricing.data, savedRate);
  const credits = (id) =>
    weekCredits({ units: perWeek, rate, per1k: prices[id], basic: false });
  // At the saved settings the server's own estimate leads; a change is
  // priced from what the model read last week.
  const atSaved =
    rate === savedRate &&
    model === (config.reading_model || "fast") &&
    mode === savedMode;
  const serverWeek = pricing.data?.week_estimate?.credits;
  let week = basic ? 0 : credits(model);
  if (!basic && atSaved && Number.isFinite(serverWeek))
    week = Math.round(serverWeek);
  const onCount = Object.values(enabled).filter(Boolean).length;
  const needsConsent = !basic && savedMode !== "model";
  // An alert switched on with nowhere to send it is caught here, before
  // any request: the webhook field says what it needs.
  const noDestination = Boolean(alerts) && needsWebhook(saved, alerts);
  const valid =
    (all || within(sample, 1, 99)) &&
    within(wait, 1, 1440) &&
    onCount > 0 &&
    capOK &&
    (!alerts?.drop || within(alerts.dropPts, 1, 50)) &&
    (!alerts?.grow || within(alerts.growPct, 5, 500)) &&
    !noDestination &&
    (!needsConsent || consent);
  const setAlert = (field) => (value) =>
    setAlerts((before) => ({ ...before, [field]: value }));

  // Only what was changed is sent: a switch turned on creates or unmutes
  // its alert, one turned off mutes it (never deletes it), a new
  // threshold or webhook updates it. A muted alert left off stays as is.
  const syncAlerts = async () => {
    if (!alerts) return;
    const changes = alertChanges(saved, alerts);
    for (const change of changes) {
      if (change.create)
        await createTopicAlert({ project_id: projectId, ...change.create });
      else await updateTopicAlert(change.id, change.update);
    }
    if (changes.length) refreshAlerts(client, projectId);
  };

  const apply = async () => {
    if (busy) return;
    setError("");
    setBusy(true);
    try {
      if (!on) {
        await disable.mutateAsync({ project_id: projectId });
        enqueueSnackbar(
          `Topics is off for ${projectName || "this project"}. Nothing more is read.`,
          { variant: "success" },
        );
        onClose();
        return;
      }
      if (!valid) return;
      const result = await save.mutateAsync({
        project_id: projectId,
        reading_mode: mode,
        ...(!basic ? { reading_model: model } : {}),
        ...describedBody(config, about, basic),
        coverage_rate: rate,
        readiness_s: Number(wait) * 60,
        redact_pii: redact,
        naming_language: language,
        environment: environment.trim(),
        ...(lensesChanged(config, enabled)
          ? { lenses: lensesBody(config, enabled) }
          : {}),
        // A limit nobody changed is not written again, but the switch to AI
        // always says it: left out, the server sets a limit of its own.
        ...((billed && cap !== savedCap) || needsConsent
          ? { credit_cap: usdInputToCap(cap) }
          : {}),
      });
      if (result?.reading_mode && result.reading_mode !== mode)
        throw new Error("Reading mode was not confirmed. Refresh and retry.");
      try {
        await syncAlerts();
      } catch (err) {
        // Settings sends alerts to Slack only: the server's wording, which
        // also offers an email, would point to a field it doesn't have.
        const said = errorMessage(err, "The alerts could not be saved.");
        setError(
          `Settings saved. ${said.replace(" or an email", "").replace(" or email", "")}`,
        );
        return;
      }
      if (paused)
        await enable.mutateAsync({ project_id: projectId, confirm: true });
      enqueueSnackbar(
        savedText({
          minutes: Number(wait),
          rate,
          many: units.many,
          credits: billed ? week : null,
        }),
        { variant: "success" },
      );
      onClose();
    } catch (err) {
      setError(errorMessage(err, "Could not save the settings. Try again."));
    } finally {
      setBusy(false);
    }
  };

  const bars = READING_MODELS.map((m) => ({
    key: m.id,
    label: m.label,
    value: credits(m.id) ?? 0,
  }));
  const isVoice = isVoiceUnitConfig(config);
  const unitChoices = unitChoicesFor(config);
  let weekText = "–";
  if (basic) weekText = creditsAsUsd(0);
  else if (billed && Number.isFinite(week)) weekText = creditsAsUsd(week);
  let costHelp = `${formatCount(Math.round((perWeek ?? 0) * rate))} ${units.many} a week × ${creditsAsUsd(prices[model] ?? 0)} per 1,000.`;
  if (basic)
    costHelp = "Basic sorting runs on local embeddings, so it costs nothing.";
  else if (!billed)
    costHelp =
      "This deployment does not bill credits. Your model provider bills the reads.";
  return (
    <CustomizeDrawer
      title="Topics settings"
      subtitle={projectName}
      width={640}
      onClose={onClose}
      footer={
        <>
          <Box sx={{ flex: 1 }} />
          <Button color="inherit" disabled={busy} onClick={onClose}>
            Cancel
          </Button>
          <Button
            variant="contained"
            color={on ? "primary" : "error"}
            disabled={busy || (on && !valid)}
            onClick={apply}
          >
            {!on ? "Turn off Topics" : paused ? "Save and resume" : "Save"}
          </Button>
        </>
      }
    >
      <Stack gap={2.5}>
        <Box component="section" aria-labelledby="settings-coverage">
          <Typography id="settings-coverage" variant="m3" component="h3">
            Coverage and cost
          </Typography>
          <Stack direction="row" alignItems="baseline" gap={1} sx={{ my: 1 }}>
            {/* A deployment that bills nothing says so, not "–". */}
            {!basic && !billed ? (
              <Typography
                variant="m3"
                component="p"
                data-testid="week-credits"
                sx={{ fontWeight: 600 }}
              >
                Not billed on this deployment
              </Typography>
            ) : (
              <>
                <Typography
                  variant="m1"
                  component="p"
                  data-testid="week-credits"
                  sx={{ fontWeight: 600 }}
                >
                  {weekText}
                </Typography>
                <Typography variant="s1" color="text.secondary">
                  a week
                </Typography>
              </>
            )}
            <InfoTip title={costHelp} label="How the cost is counted" />
          </Stack>
          <RadioGroup
            aria-label="Coverage"
            value={all ? "all" : "sample"}
            onChange={(_, value) => setAll(value === "all")}
          >
            <FormControlLabel
              value="all"
              control={<Radio size="small" />}
              label={`All ${units.many}`}
            />
            <Stack direction="row" alignItems="center" gap={1}>
              <FormControlLabel
                value="sample"
                control={<Radio size="small" />}
                label="Sample"
                sx={{ mr: 0 }}
              />
              <TextField
                size="small"
                type="number"
                value={sample}
                disabled={all}
                error={!all && !within(sample, 1, 99)}
                onChange={(event) => setSample(event.target.value)}
                inputProps={{
                  min: 1,
                  max: 99,
                  "aria-label": "Sample percent",
                }}
                sx={{ width: 84 }}
              />
              <Typography variant="s1">%</Typography>
            </Stack>
          </RadioGroup>
        </Box>
        <Section
          id="reading"
          title="Reading"
          help={`Reads each ${units.one} and writes one line per grouping. Basic groups with local embeddings and no model.`}
        >
          <RadioGroup
            row
            aria-label="Reading mode"
            value={mode}
            onChange={(_, value) => setMode(value)}
          >
            <FormControlLabel
              value="basic"
              control={<Radio size="small" />}
              label="Basic"
            />
            <FormControlLabel
              value="model"
              control={<Radio size="small" />}
              label="AI-assisted"
            />
          </RadioGroup>
          {!basic && (
            <>
              <TextField
                select
                size="small"
                label="Reading model"
                value={model}
                onChange={(event) => setModel(event.target.value)}
              >
                {READING_MODELS.map((m) => (
                  <MenuItem key={m.id} value={m.id}>
                    <Box>
                      {m.label}
                      <Typography
                        variant="s3"
                        color="text.secondary"
                        component="div"
                      >
                        {billed && Number.isFinite(prices[m.id])
                          ? `${creditsAsUsd(prices[m.id])} per 1,000 ${units.many}`
                          : m.note}
                      </Typography>
                    </Box>
                  </MenuItem>
                ))}
              </TextField>
              <AgentDescription
                value={about}
                onChange={setAbout}
                one={units.one}
              />
              {billed && perWeek != null && (
                <Box>
                  <Typography variant="s3" color="text.secondary">
                    Cost a week by reading model
                  </Typography>
                  <Box sx={{ mt: 0.75 }}>
                    <CountBars
                      items={bars}
                      labelWidth={80}
                      valueWidth={88}
                      format={creditsAsUsd}
                    />
                  </Box>
                </Box>
              )}
              {needsConsent && (
                <FormControlLabel
                  control={
                    <Checkbox
                      size="small"
                      checked={consent}
                      onChange={(_, next) => setConsent(next)}
                    />
                  }
                  label={
                    billed
                      ? "I understand that model calls use AI credits."
                      : "My configured provider may charge for model calls."
                  }
                />
              )}
            </>
          )}
        </Section>
        <Section id="read" title="What to read">
          <Row
            label="Read"
            help={
              isVoice
                ? "Voice projects always read calls."
                : `Locked while Topics is on: turn it off to read ${config.unit === "traces" ? "sessions" : "traces"} instead.`
            }
          >
            <ToggleButtonGroup
              size="small"
              exclusive
              value={config.unit ?? "sessions"}
              aria-label="What Topics reads"
            >
              {unitChoices.map((u) => (
                <ToggleButton key={u} value={u} disabled>
                  {readLabel(u, config)}
                </ToggleButton>
              ))}
            </ToggleButtonGroup>
          </Row>
          {/* The project's own environments, as Observe's picker lists
              them; All environments reads every one. */}
          <TextField
            select
            size="small"
            label="Environment"
            value={environment}
            onChange={(event) => setEnvironment(event.target.value)}
            SelectProps={{ displayEmpty: true }}
            InputLabelProps={{ shrink: true }}
            helperText={`Only ${units.many} from this environment are read.`}
          >
            <MenuItem value="">All environments</MenuItem>
            {environments.map((value) => (
              <MenuItem key={value} value={value}>
                {`environment = ${value}`}
              </MenuItem>
            ))}
          </TextField>
        </Section>
        <Section
          id="groupings"
          title="Group by options"
          help="Each grouping on reads every unit once more, so turning one off lowers the cost."
        >
          {switchable(config).map((lens) => (
            <Row
              key={lens.id}
              label={lens.name || lens.id}
              help={lens.question || undefined}
            >
              <Switch
                checked={enabled[lens.id] !== false}
                onChange={(_, next) =>
                  setEnabled((before) => ({ ...before, [lens.id]: next }))
                }
                inputProps={{ "aria-label": lens.name || lens.id }}
              />
            </Row>
          ))}
          {onCount === 0 && (
            <Typography variant="s3" color="error.main">
              Keep at least one grouping on.
            </Typography>
          )}
          {onAddGrouping && (
            <Box>
              <Button size="small" color="inherit" onClick={onAddGrouping}>
                + Add grouping
              </Button>
            </Box>
          )}
        </Section>
        <Section id="language" title="Naming language">
          {/* The default ("") reads "Same as most conversations", not blank. */}
          <TextField
            select
            size="small"
            label="Topic names in"
            value={language}
            SelectProps={{ displayEmpty: true }}
            onChange={(event) => setLanguage(event.target.value)}
            helperText="Conversations in any language are grouped together."
          >
            {LANGUAGES.map((l) => (
              <MenuItem key={l.id || "same"} value={l.id}>
                {l.label}
              </MenuItem>
            ))}
            {!LANGUAGES.some((l) => l.id === language) && (
              <MenuItem value={language}>{language}</MenuItem>
            )}
          </TextField>
        </Section>
        <Section id="privacy" title="Privacy">
          <Row
            label="Topics for this project"
            help={`Opt-in per project. Off stops reading ${projectName || "this project"}'s ${units.many}.`}
          >
            <Switch
              checked={on}
              onChange={(_, next) => setOn(next)}
              inputProps={{ "aria-label": "Topics for this project" }}
            />
          </Row>
          {!on && (
            <Alert severity="warning">
              {`Save turns Topics off for this project. Nothing more is read; what was sorted is kept.`}
            </Alert>
          )}
          <Row
            label="Redact personal data"
            help="Optional, off by default. When on, emails, phone numbers and card numbers are removed before summarising, so they never reach the reading model."
          >
            <Switch
              checked={redact}
              onChange={(_, next) => setRedact(next)}
              inputProps={{ "aria-label": "Redact personal data" }}
            />
          </Row>
        </Section>
        <Section
          id="alerts"
          title="Alerts"
          help="Topics alerts are listed under Observe › Alerts too."
        >
          {!alerts ? (
            <Typography variant="s1" color="text.secondary">
              {existing.isError ? "Could not read the alerts." : "Reading…"}
            </Typography>
          ) : (
            <>
              <TextField
                size="small"
                label="Slack webhook"
                placeholder={
                  alerts.hasSlack
                    ? "Saved. Paste a new one to change it"
                    : "https://hooks.slack.com/services/…"
                }
                value={alerts.webhook}
                onChange={(event) => setAlert("webhook")(event.target.value)}
                error={noDestination}
                helperText={
                  noDestination
                    ? NO_WEBHOOK
                    : "The Slack channel the alerts post to."
                }
              />
              <Row label="New topic" help="Alert when a new topic appears">
                <Switch
                  checked={alerts.newTopic}
                  onChange={(_, next) => setAlert("newTopic")(next)}
                  inputProps={{
                    "aria-label": "Alert when a new topic appears",
                  }}
                />
              </Row>
              <Row
                label={
                  <Stack direction="row" alignItems="center" gap={1}>
                    <span>Measure drops</span>
                    <TextField
                      size="small"
                      type="number"
                      value={alerts.dropPts}
                      onChange={(event) =>
                        setAlert("dropPts")(event.target.value)
                      }
                      inputProps={{ min: 1, max: 50, "aria-label": "Points" }}
                      sx={{ width: 72 }}
                    />
                    <span>points</span>
                  </Stack>
                }
              >
                <Switch
                  checked={alerts.drop}
                  onChange={(_, next) => setAlert("drop")(next)}
                  inputProps={{ "aria-label": "Alert on drops" }}
                />
              </Row>
              <Row
                label={
                  <Stack direction="row" alignItems="center" gap={1}>
                    <span>{capitalised(units.many)} grow</span>
                    <TextField
                      size="small"
                      type="number"
                      value={alerts.growPct}
                      onChange={(event) =>
                        setAlert("growPct")(event.target.value)
                      }
                      inputProps={{
                        min: 5,
                        max: 500,
                        "aria-label": "Percent",
                      }}
                      sx={{ width: 80 }}
                    />
                    <span>% a day</span>
                  </Stack>
                }
              >
                <Switch
                  checked={alerts.grow}
                  onChange={(_, next) => setAlert("grow")(next)}
                  inputProps={{ "aria-label": "Alert on growth" }}
                />
              </Row>
            </>
          )}
        </Section>
        <Section id="ready" title="Readiness">
          <Row
            label={
              <Stack direction="row" alignItems="center" gap={1}>
                <span>Wait</span>
                <TextField
                  size="small"
                  type="number"
                  value={wait}
                  error={!within(wait, 1, 1440)}
                  onChange={(event) => setWait(event.target.value)}
                  inputProps={{ min: 1, max: 1440, "aria-label": "Minutes" }}
                  sx={{ width: 84 }}
                />
                <span>min</span>
              </Stack>
            }
            help={`Sort a ${units.one} this many minutes after its last message, so it is finished before it is read.`}
          />
        </Section>
        {billed && (
          <Section id="limit" title="Monthly credit limit">
            <TextField
              size="small"
              type="number"
              label="US dollars a month"
              placeholder="Organization limit"
              value={cap}
              error={!capOK}
              onInput={(event) => setCapUnread(event.target.validity.badInput)}
              onChange={(event) => setCap(event.target.value)}
              helperText={`Used this month: ${creditsAsUsd(pricing.data?.cap?.used ?? 0)}.`}
              inputProps={{ min: 0, step: "any" }}
              InputProps={{
                startAdornment: (
                  <InputAdornment position="start">$</InputAdornment>
                ),
              }}
            />
          </Section>
        )}
        {error && <Alert severity="error">{error}</Alert>}
      </Stack>
    </CustomizeDrawer>
  );
}

TopicsSettingsDrawer.propTypes = {
  projectId: PropTypes.string.isRequired,
  projectName: PropTypes.string,
  config: PropTypes.object.isRequired,
  // Opens the New grouping drawer in place of this one.
  onAddGrouping: PropTypes.func,
  onClose: PropTypes.func.isRequired,
  // The section to open at, by id ("groupings").
  section: PropTypes.string,
};
