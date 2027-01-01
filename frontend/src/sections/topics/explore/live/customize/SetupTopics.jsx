import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Chip,
  FormControlLabel,
  LinearProgress,
  MenuItem,
  Radio,
  RadioGroup,
  Skeleton,
  Stack,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import {
  capitalised,
  errorMessage,
  unitWords,
  useEnableTopics,
  useProjectEnvironments,
  useSaveTopicsConfig,
  useSetupPreview,
  useStartSetupPreview,
} from "../../api/configApi";
import OutcomeBar, { OutcomeLegend } from "../../OutcomeBars";
import { estimateAsUsd } from "../creditUnit";
import { compactCount } from "../liveModel";
import {
  AgentDescription,
  CountBars,
  DailyBars,
  InfoTip,
  StepHeading,
} from "./customizeParts";
import {
  describedBody,
  isVoiceUnitConfig,
  readLabel,
  unitChoicesFor,
} from "./settingsModel";
import {
  PREVIEW_PATIENCE_MS,
  previewJudged,
  setupFound,
  setupWeek,
  topicCount,
} from "./setupModel";

// Topics before it is on for a project: what it would show, from a sample
// of the project's own units (the server starts the preview when this page
// opens and reuses one from the last six hours), and Set up Topics: what
// is read, a preview, then Turn on. Topics never turns on by itself.

const SAMPLE = 500;
const PREVIEW_SLOW =
  "This is taking longer than usual. The preview is optional: you can turn Topics on without it.";
const panelSx = { border: 1, borderColor: "divider", borderRadius: "8px" };
// Why the last Turn on went back off (the config's paused_reason), as the
// setup page says it.
const FAILED_STARTS = {
  no_model:
    "Couldn't turn on Topics: AI-assisted reading needs Future AGI's managed models, which this deployment can't use. Turn it on with Basic reading instead.",
  start_failed:
    "Topics couldn't finish turning on last time. Set it up again to retry.",
};
// What the "how it works" cards show when there is no sample to draw them
// from (the preview failed or has not run): the design's own example.
const outcomeOf = (resolved, unresolved) => ({
  resolved,
  partial: 0,
  escalated: 0,
  unresolved,
});
const HOW_EXAMPLE = {
  asked: "Where is my order?",
  topics: [
    { name: "Order status", sessions: 10, outcomes: outcomeOf(8, 2) },
    { name: "Refunds", sessions: 7, outcomes: outcomeOf(4, 3) },
    { name: "Change address", sessions: 4, outcomes: outcomeOf(1, 3) },
    { name: "Billing question", sessions: 3, outcomes: outcomeOf(2, 1) },
  ],
};
const NOT_BILLED =
  "This deployment does not bill credits. Your model provider bills the reads.";

// What the free preview leaves out: it groups by shared words, without a
// model, so nothing in it says how a session ended.
function NotJudged({ units }) {
  return (
    <Typography variant="s1" color="text.secondary">
      {`A free preview: it groups ${units.many} by the words they share. How each one ended is not judged here. AI-assisted reading names the topics and judges that.`}
    </Typography>
  );
}
NotJudged.propTypes = { units: PropTypes.object.isRequired };

// The preview of the first screen: the sample's topics as outcome bars,
// with the first thing Topics would flag called out. One read without a
// model has no outcomes to colour or flag: plain bars with their counts.
function FirstScreen({ preview, units }) {
  const found = setupFound(preview);
  if (found.length === 0) {
    const sampled = preview?.sampled ?? 0;
    return (
      <Alert severity="info">
        {sampled === 0
          ? `No ${units.many} from the last 30 days to preview yet. You can still set up Topics — it will sort new ${units.many} as they arrive.`
          : `No recurring topics found in this sample of ${formatCount(sampled)} ${units.many}. You can still set up Topics to sort incoming ${units.many}.`}
      </Alert>
    );
  }
  const max = Math.max(1, ...found.map((t) => t.sessions));
  const judged = previewJudged(preview);
  const finding = judged ? preview?.first_finding : null;
  const colour = judged ? ", colour is how they ended" : "";
  return (
    <Box sx={{ ...panelSx, p: 2 }}>
      <Stack direction="row" alignItems="center" gap={0.75} sx={{ mb: 1.5 }}>
        <Typography variant="m3" component="h3" sx={{ fontWeight: 600 }}>
          Preview: What users want
        </Typography>
        <InfoTip
          title={`From a sample of ${formatCount(preview?.sampled ?? SAMPLE)} ${units.many}. Length is ${units.many}${colour}. Turned on, Topics counts every ${units.one}, not a sample.`}
        />
        <Box sx={{ flex: 1 }} />
        <OutcomeLegend topics={found} soft live />
      </Stack>
      {finding?.text && (
        <Stack
          direction="row"
          alignItems="center"
          gap={1}
          sx={{ mb: 1.5, color: "status.danger.solid" }}
        >
          <Iconify icon="solar:danger-circle-linear" width={14} />
          <Typography variant="s1" sx={{ fontWeight: 500 }}>
            {finding.text}
          </Typography>
        </Stack>
      )}
      {!judged && (
        <Box sx={{ mb: 1.5 }}>
          <NotJudged units={units} />
        </Box>
      )}
      <Stack gap={1}>
        {found.map((topic) => (
          <Box
            key={topic.name}
            sx={{
              display: "grid",
              gridTemplateColumns: "minmax(120px,1fr) minmax(0,2.5fr) 56px",
              alignItems: "center",
              gap: 1.5,
            }}
          >
            <Typography variant="s1" noWrap title={topic.name}>
              {topic.name}
            </Typography>
            <OutcomeBar topic={topic} max={max} soft units={units} />
            <Typography
              variant="s1"
              color="text.secondary"
              sx={{ textAlign: "right", fontVariantNumeric: "tabular-nums" }}
            >
              {topic.outcomes
                ? formatPercent(
                    (topic.outcomes.resolved ?? 0) / (topic.sessions || 1),
                  )
                : formatCount(topic.sessions)}
            </Typography>
          </Box>
        ))}
      </Stack>
    </Box>
  );
}
FirstScreen.propTypes = {
  preview: PropTypes.object,
  units: PropTypes.object.isRequired,
};

// The three cards under the preview: small crops of what Topics shows, drawn
// from the sample, or, with no sample to draw from, from an example
// (HOW_EXAMPLE, marked as one) so they never render blank.
function HowCards({ preview, units }) {
  const sampled = setupFound(preview).filter((t) => !/^other$/i.test(t.name));
  const example = sampled.length === 0;
  const found = example ? HOW_EXAMPLE.topics : sampled;
  const top = found[0]?.name;
  // How a session ends is drawn from the sample only when it was judged.
  const endings = example || !previewJudged(preview);
  const ended = (endings ? HOW_EXAMPLE.topics : found).slice(0, 3);
  const max = Math.max(1, ...ended.map((t) => t.sessions));
  const cards = [
    {
      title: `Reads every ${units.one}`,
      help: `One short line per ${units.one}: what the user wanted, where the AI fell short, how they felt.`,
      body: (
        <Stack gap={0.75}>
          <Typography variant="s3" color="text.secondary">
            User
          </Typography>
          {example && <Typography variant="s1">{HOW_EXAMPLE.asked}</Typography>}
          <Typography variant="s1">
            {top ? `Wanted: ${top.toLowerCase()}` : "Wanted: …"}
          </Typography>
        </Stack>
      ),
    },
    {
      title: "Groups them into topics",
      help: `Lines that mean the same thing become one topic. New ${units.many} are sorted in within about 15 minutes.`,
      body: (
        <Stack direction="row" flexWrap="wrap" gap={0.75}>
          {found.slice(0, 5).map((t) => (
            <Chip
              key={t.name}
              size="small"
              variant="outlined"
              label={example ? t.name : `${t.name} ${compactCount(t.sessions)}`}
            />
          ))}
        </Stack>
      ),
    },
    {
      title: "Shows how each ends",
      help: "One bar per topic: length is how many, colour is how it ended.",
      example: endings,
      // An example's bars carry no counts to point at.
      body: (
        <Stack
          gap={0.75}
          aria-hidden={endings || undefined}
          sx={endings ? { pointerEvents: "none" } : undefined}
        >
          {ended.map((t) => (
            <OutcomeBar key={t.name} topic={t} max={max} soft units={units} />
          ))}
        </Stack>
      ),
    },
  ];
  return (
    <Box
      sx={{
        display: "grid",
        gridTemplateColumns: { xs: "1fr", sm: "repeat(3,minmax(0,1fr))" },
        gap: 1.5,
      }}
    >
      {cards.map((c) => (
        <Stack key={c.title} gap={1.5} sx={{ ...panelSx, p: 2 }} title={c.help}>
          <Box sx={{ minHeight: 56 }}>{c.body}</Box>
          <Stack direction="row" alignItems="baseline" gap={1}>
            <Typography variant="m3" sx={{ fontWeight: 600 }}>
              {c.title}
            </Typography>
            {(c.example ?? example) && (
              <Typography variant="s3" color="text.secondary">
                Example
              </Typography>
            )}
          </Stack>
        </Stack>
      ))}
    </Box>
  );
}
HowCards.propTypes = {
  preview: PropTypes.object,
  units: PropTypes.object.isRequired,
};

// One step of the setup flow: open, done with a summary and Edit, or
// waiting its turn.
function Step({ n, title, summary, state, onEdit, children }) {
  const current = state === "open" ? "step" : undefined;
  return (
    <Box sx={{ ...panelSx, p: 2 }} aria-current={current}>
      <StepHeading n={n} title={title} done={state === "done"}>
        {state === "done" && (
          <Button size="small" color="inherit" onClick={onEdit}>
            Edit
          </Button>
        )}
      </StepHeading>
      {state === "done" && summary && (
        <Typography variant="s1" color="text.secondary">
          {summary}
        </Typography>
      )}
      {state === "open" && children}
    </Box>
  );
}
Step.propTypes = {
  n: PropTypes.number.isRequired,
  title: PropTypes.string.isRequired,
  summary: PropTypes.string,
  state: PropTypes.oneOf(["open", "done", "later"]).isRequired,
  onEdit: PropTypes.func,
  children: PropTypes.node,
};

export default function SetupTopics({ projectId, config, canWrite }) {
  const units = unitWords(config);
  const [step, setStep] = useState(0);
  const [unit, setUnit] = useState(config.unit ?? "sessions");
  const [environment, setEnvironment] = useState(config.environment ?? "");
  const [changing, setChanging] = useState(false);
  const environments = useProjectEnvironments(projectId, changing);
  const [previewId, setPreviewId] = useState(null);
  const [startError, setStartError] = useState("");
  // Turning Topics back on keeps the reading the project had (a project
  // turned off and on again was AI-assisted); a new one starts on Basic.
  const savedMode = config.reading_mode;
  const [mode, setMode] = useState(savedMode === "model" ? "model" : "basic");
  const [about, setAbout] = useState(config.agent_description ?? "");
  const [consent, setConsent] = useState(false);
  // Consent is asked once, when AI-assisted is newly picked.
  const needsConsent = mode === "model" && savedMode !== "model";
  const [error, setError] = useState("");
  // The last Turn on went back off: why, until a new start clears it.
  const lastFailure = FAILED_STARTS[config.paused_reason] ?? null;
  const start = useStartSetupPreview();
  const preview = useSetupPreview(previewId);
  const save = useSaveTopicsConfig();
  const enable = useEnableTopics();
  const started = useRef(false);
  const run = async () => {
    setStartError("");
    try {
      const result = await start.mutateAsync({ project_id: projectId });
      if (!result?.preview_id) throw new Error("No preview was returned.");
      setPreviewId(result.preview_id);
    } catch (err) {
      setStartError(errorMessage(err, "The preview could not start."));
    }
  };
  // The page reads a sample once when it opens, for someone who may turn
  // Topics on; the server hands back a preview from the last six hours.
  useEffect(() => {
    if (!canWrite || started.current) return;
    started.current = true;
    run();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [canWrite]);
  const data = preview.data;
  const reading =
    start.isPending ||
    (Boolean(previewId) && !["done", "failed"].includes(data?.status));
  const failed = Boolean(startError) || data?.status === "failed";
  // The models refuse this install: retrying can't help, so the note says
  // why in the server's words and offers no Retry.
  const noModel =
    !startError && data?.status === "failed" && data?.error_code === "no_model";
  // The server has already said this install can't use the models: Basic
  // is picked, so Turn on never meets that refusal first.
  const refused = noModel || config.paused_reason === "no_model";
  useEffect(() => {
    if (refused) setMode("basic");
  }, [refused]);
  // A preview still reading after half a minute no longer holds up Turn on.
  const [slow, setSlow] = useState(false);
  useEffect(() => {
    setSlow(false);
    if (!reading) return undefined;
    const timer = setTimeout(() => setSlow(true), PREVIEW_PATIENCE_MS);
    return () => clearTimeout(timer);
  }, [reading]);
  // The reading the last failed Turn on asked for.
  const [failedMode, setFailedMode] = useState(null);
  const week = setupWeek(data);
  const perWeek = data?.estimate?.credits_per_week;
  const month = data?.estimate?.credits_30_days;
  // A deployment that never bills says so at once, whether or not the
  // sample preview runs.
  const notBilled =
    !Number.isFinite(perWeek) &&
    (data?.status === "done" || config.credits?.billed === false);
  const busy = save.isPending || enable.isPending;
  // Basic reads with local embeddings: only AI-assisted costs credits.
  const showCredits =
    mode === "model" && Number.isFinite(month) && Number.isFinite(perWeek);
  const isVoice = isVoiceUnitConfig(config);
  const unitChoices = unitChoicesFor(config);
  const selectedMany = unit === (config.unit ?? "sessions") ? units.many : unit;
  const unitWord = capitalised(selectedMany);
  // The Environment menu: every environment the spans name lately, and the
  // one saved, so it stays picked when it has gone quiet.
  const named = (environments.data ?? []).map((item) => item.value);
  const saved = (config.environment ?? "").trim();
  const environmentChoices = [
    ...new Set([...named, ...(saved ? [saved] : [])]),
  ];
  const readSummary = `${unitWord} from ${environment.trim() || "all environments"}${Number.isFinite(week.total) ? ` · ${compactCount(week.total)} in the last 7 days` : ""}`;

  const next = async () => {
    setChanging(false);
    const readChanged =
      unit !== (config.unit ?? "sessions") ||
      environment !== (config.environment ?? "");
    if (readChanged) {
      try {
        await save.mutateAsync({
          project_id: projectId,
          unit,
          environment: environment.trim(),
        });
        await run();
      } catch (err) {
        setError(errorMessage(err, "Could not save what to read."));
        return;
      }
    }
    setStep(2);
  };
  const turnOn = async (readingMode = mode) => {
    const consenting = readingMode === "model" && savedMode !== "model";
    if (busy || (consenting && !consent)) return;
    setError("");
    setFailedMode(null);
    try {
      // The reading shown (the project's own unless changed here) is
      // confirmed with the server before Topics turns on.
      const saved = await save.mutateAsync({
        project_id: projectId,
        reading_mode: readingMode,
        ...describedBody(config, about, readingMode === "basic"),
      });
      if (saved?.reading_mode && saved.reading_mode !== readingMode)
        throw new Error("Reading mode was not confirmed. Refresh and retry.");
      await enable.mutateAsync({
        project_id: projectId,
        confirm: true,
        ...(data?.status === "done" && previewId
          ? { preview_id: previewId }
          : {}),
      });
      enqueueSnackbar(
        "Topics is on. Sorting the last 30 days; this page fills in as it goes.",
        { variant: "success" },
      );
    } catch (err) {
      setError(errorMessage(err, "Could not turn on Topics. Try again."));
      setFailedMode(readingMode);
    }
  };
  // AI-assisted was refused: one click turns Topics on with Basic.
  const turnOnBasic = () => {
    setMode("basic");
    turnOn("basic");
  };

  if (step === 0)
    return (
      <Stack
        component="section"
        aria-label="Get started with Topics"
        gap={2}
        sx={{ px: { xs: 2, sm: 3 }, py: 3, maxWidth: 1100 }}
      >
        <Box>
          <Stack direction="row" alignItems="center" gap={0.75}>
            <Typography variant="m1" component="h2">
              Topics
            </Typography>
            <InfoTip
              title={`Topics reads every ${units.one} by itself and groups them. Nobody has to write a question.`}
            />
          </Stack>
          <Typography variant="s1" color="text.secondary">
            What users want, where your AI falls short.
          </Typography>
        </Box>
        {canWrite && config.status === "off" && lastFailure && (
          <Alert
            severity="warning"
            action={
              config.paused_reason === "no_model" ? (
                <Button
                  color="inherit"
                  size="small"
                  onClick={() => {
                    setMode("basic");
                    setStep(1);
                  }}
                >
                  Turn on with Basic
                </Button>
              ) : undefined
            }
          >
            {lastFailure}
          </Alert>
        )}
        {canWrite ? (
          <Stack direction="row" alignItems="center" flexWrap="wrap" gap={1.5}>
            <Button
              variant="contained"
              color="primary"
              onClick={() => setStep(1)}
            >
              Set up Topics
            </Button>
            {Number.isFinite(perWeek) && (
              <Typography variant="s1" color="text.secondary">
                {`${estimateAsUsd(perWeek)} a week`}
              </Typography>
            )}
            {notBilled && (
              <Stack direction="row" alignItems="center" gap={0.5}>
                <Typography variant="s1" color="text.secondary">
                  Not billed on this deployment
                </Typography>
                <InfoTip title={NOT_BILLED} />
              </Stack>
            )}
          </Stack>
        ) : (
          <Typography variant="s1" color="text.secondary">
            Ask an admin to turn on Topics for this project.
          </Typography>
        )}
        {canWrite && reading && (
          <Skeleton
            variant="rounded"
            height={240}
            aria-label="Reading a sample"
          />
        )}
        {canWrite && !reading && failed && (
          <Alert
            severity="info"
            action={
              noModel ? undefined : (
                <Button color="inherit" size="small" onClick={run}>
                  Retry
                </Button>
              )
            }
          >
            {noModel
              ? `${data.error} You can still set up Topics with Basic reading.`
              : `Couldn't read a sample of your ${units.many} right now. You can still set up Topics.`}
          </Alert>
        )}
        {canWrite && !reading && !failed && data?.status === "done" && (
          <FirstScreen preview={data} units={units} />
        )}
        <HowCards preview={data} units={units} />
      </Stack>
    );

  const found = setupFound(data);
  const max = Math.max(1, ...found.map((t) => t.sessions));
  const sampled = formatCount(data?.sampled ?? SAMPLE);
  let foundText;
  if (found.length) {
    foundText = `Found ${topicCount(found.length)} in a sample of ${sampled}`;
  } else if (data?.status === "done") {
    foundText =
      (data?.sampled ?? 0) === 0
        ? `No ${selectedMany} to preview yet`
        : `No topics in a sample of ${sampled}`;
  }
  return (
    <Stack
      component="section"
      aria-label="Set up Topics"
      gap={1.5}
      sx={{ px: { xs: 2, sm: 3 }, py: 3, maxWidth: 760 }}
    >
      <Stack direction="row" alignItems="center">
        <Typography variant="m1" component="h2" sx={{ flex: 1 }}>
          Set up Topics
        </Typography>
        <Button size="small" color="inherit" onClick={() => setStep(0)}>
          Cancel
        </Button>
      </Stack>
      <Step
        n={1}
        title="What we read"
        summary={readSummary}
        state={step === 1 ? "open" : "done"}
        onEdit={() => setStep(1)}
      >
        <Stack gap={1.5}>
          <Stack direction="row" alignItems="center" gap={1.5}>
            <Box sx={{ width: 120 }}>
              <DailyBars
                values={week.daily}
                height={32}
                label={`${unitWord} a day over the last 7 days`}
              />
            </Box>
            <Typography variant="s1" sx={{ flex: 1, fontWeight: 500 }}>
              {readSummary}
            </Typography>
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              aria-expanded={changing}
              onClick={() => setChanging((open) => !open)}
            >
              Change
            </Button>
          </Stack>
          {changing && (
            <Stack direction={{ xs: "column", sm: "row" }} gap={1.5}>
              <ToggleButtonGroup
                size="small"
                exclusive
                value={unit}
                aria-label="Read"
                onChange={(_, value) => value && setUnit(value)}
              >
                {unitChoices.map((u) => (
                  <ToggleButton key={u} value={u} disabled={isVoice}>
                    {readLabel(u, config)}
                  </ToggleButton>
                ))}
              </ToggleButtonGroup>
              <TextField
                select
                size="small"
                label="Environment"
                value={environment}
                onChange={(event) => setEnvironment(event.target.value)}
                SelectProps={{ displayEmpty: true }}
                InputLabelProps={{ shrink: true }}
                sx={{ minWidth: 200 }}
              >
                <MenuItem value="">All environments</MenuItem>
                {environmentChoices.map((name) => (
                  <MenuItem key={name} value={name}>
                    {name}
                  </MenuItem>
                ))}
              </TextField>
            </Stack>
          )}
          <Box>
            <Button variant="contained" color="primary" onClick={next}>
              Next: preview topics
            </Button>
          </Box>
        </Stack>
      </Step>
      <Step
        n={2}
        title="Preview"
        summary={foundText}
        state={step === 2 ? "open" : step > 2 ? "done" : "later"}
        onEdit={() => setStep(2)}
      >
        <Stack gap={1.5}>
          {reading && (
            <Stack gap={1} role="status">
              <Typography variant="s1">
                {`Reading a sample of ${SAMPLE} ${selectedMany}…`}
              </Typography>
              <LinearProgress aria-label="Reading a sample" />
              {slow && (
                <Typography variant="s1" color="text.secondary">
                  {PREVIEW_SLOW}
                </Typography>
              )}
            </Stack>
          )}
          {!reading && failed && (
            <Alert
              severity="warning"
              action={
                noModel ? undefined : (
                  <Button color="inherit" size="small" onClick={run}>
                    Retry
                  </Button>
                )
              }
            >
              {noModel
                ? `${data.error} You can turn Topics on with Basic reading.`
                : `${startError || "The preview could not finish."} You can turn Topics on without it.`}
            </Alert>
          )}
          {!reading &&
            !failed &&
            data?.status === "done" &&
            found.length === 0 && (
              <Alert severity="info">
                {(data?.sampled ?? 0) === 0
                  ? `No ${selectedMany} from the last 30 days to preview yet. You can still turn Topics on — it will sort new ${selectedMany} as they arrive.`
                  : `No recurring topics found in this sample of ${formatCount(data.sampled)} ${selectedMany}. You can still turn Topics on to sort incoming ${selectedMany}.`}
              </Alert>
            )}
          {!reading &&
            !failed &&
            data?.status === "done" &&
            found.length > 0 && (
              <Box sx={{ ...panelSx, p: 1.5 }}>
                <Stack
                  direction="row"
                  alignItems="center"
                  gap={1}
                  sx={{ mb: 1 }}
                >
                  <Typography variant="s1" sx={{ fontWeight: 600 }}>
                    {`${topicCount(found.length)} · ${formatCount(data.sampled ?? SAMPLE)} ${selectedMany}`}
                  </Typography>
                  <Box sx={{ flex: 1 }} />
                  <OutcomeLegend topics={found} soft live />
                </Stack>
                {!previewJudged(data) && (
                  <Box sx={{ mb: 1 }}>
                    <NotJudged units={units} />
                  </Box>
                )}
                <Stack gap={0.75}>
                  {found.map((topic) => (
                    <Box
                      key={topic.name}
                      sx={{
                        display: "grid",
                        gridTemplateColumns: "150px minmax(0,1fr) 48px",
                        alignItems: "center",
                        gap: 1,
                      }}
                    >
                      <Typography variant="s1" noWrap title={topic.name}>
                        {topic.name}
                      </Typography>
                      <OutcomeBar topic={topic} max={max} soft units={units} />
                      <Typography
                        variant="s1"
                        color="text.secondary"
                        sx={{ textAlign: "right" }}
                      >
                        {formatCount(topic.sessions)}
                      </Typography>
                    </Box>
                  ))}
                </Stack>
              </Box>
            )}
          <Box>
            <Button
              variant="contained"
              color="primary"
              disabled={reading && !slow}
              onClick={() => setStep(3)}
            >
              Next: turn on
            </Button>
          </Box>
        </Stack>
      </Step>
      <Step n={3} title="Turn on" state={step === 3 ? "open" : "later"}>
        <Stack gap={1.5}>
          {showCredits && (
            <Stack direction="row" gap={3} alignItems="flex-end">
              <Box>
                <Typography variant="m1" component="p">
                  {estimateAsUsd(month)}
                </Typography>
                <Typography variant="s3" color="text.secondary">
                  to sort the last 30 days
                </Typography>
              </Box>
              <Box>
                <Typography variant="m1" component="p">
                  {estimateAsUsd(perWeek)}
                </Typography>
                <Typography variant="s3" color="text.secondary">
                  a week after that
                </Typography>
              </Box>
            </Stack>
          )}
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
          {mode === "model" && (
            <AgentDescription
              value={about}
              onChange={setAbout}
              one={units.one}
            />
          )}
          {needsConsent && (
            <FormControlLabel
              control={
                <Checkbox
                  size="small"
                  checked={consent}
                  onChange={(_, value) => setConsent(value)}
                />
              }
              label="I understand that model calls use AI credits."
            />
          )}
          <Typography variant="s1" color="text.secondary">
            {`Sorts the last 30 days of ${selectedMany}, then each new one within about 15 minutes after it ends.`}
          </Typography>
          {found.length > 0 && (
            <CountBars
              items={found.slice(0, 3).map((t) => ({
                label: t.name,
                value: t.sessions,
              }))}
            />
          )}
          <Box>
            <Button
              variant="contained"
              color="primary"
              disabled={busy || (needsConsent && !consent)}
              onClick={() => turnOn()}
            >
              Turn on
            </Button>
          </Box>
        </Stack>
      </Step>
      {error && (
        <Alert
          severity="error"
          action={
            failedMode === "model" ? (
              <Button
                color="inherit"
                size="small"
                disabled={busy}
                onClick={turnOnBasic}
              >
                Turn on with Basic
              </Button>
            ) : undefined
          }
        >
          {error}
        </Alert>
      )}
    </Stack>
  );
}

SetupTopics.propTypes = {
  projectId: PropTypes.string.isRequired,
  config: PropTypes.object.isRequired,
  canWrite: PropTypes.bool,
};
