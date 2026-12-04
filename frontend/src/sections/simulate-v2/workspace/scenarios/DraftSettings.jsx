import PropTypes from "prop-types";
import { useState } from "react";
import {
  Alert,
  Autocomplete,
  Box,
  Button,
  ButtonBase,
  Link,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { focusRing } from "../../components/clickable";
import {
  GOALS,
  MAX_IMPORT_CASES,
  MAX_TAGS,
  SETTINGS_COPY,
  STARTING_DATA,
  SUITE_CHARS,
  TAG_CHARS,
  batchCount,
  draftCount,
  splitTags,
} from "../../_mock/importCopy";
import { PanelFooter } from "./ImportPanelBits";
import { SHOW_TAGS } from "./scenarioOrgFlags";

const SHOWN_IDS = 6;
const MONO = "ui-monospace, Menlo, monospace";

/**
 * Draft settings — the step every Add scenarios import ends in (the real
 * build, PR #5137): what was picked, what to draft, the starting data, where
 * the drafts go, and what drafting costs, before anything is created. Its
 * environment is the drawer's: never asked. Create sits in the drawer's
 * pinned footer.
 */
export default function DraftSettings({
  env,
  kind,
  picks,
  onBack,
  onCreate,
  footer,
  onTagProduction = null,
  inferKind = false,
  suites = [],
}) {
  const isDataset = kind === "dataset";
  const [goal, setGoal] = useState(picks.defaultGoal || "reproduce");
  const [startingData, setStartingData] = useState("synthetic");
  const [suite, setSuite] = useState("");
  const [tags, setTags] = useState("");

  /* A dataset row is a request, not a recording: one scenario each, no goal. */
  /* Production traces: one draft per trace, its kind inferred (a failing
     trace reproduces the failure, a good one is kept as a regression) and
     changed in the review — so no kind is asked for here. */
  const asksKind = !isDataset && !inferKind;
  const goalOption = asksKind ? GOALS.find((g) => g.id === goal) : null;
  const drafts = draftCount(picks.count, asksKind ? goal : null);
  const batches = batchCount(drafts);
  const tagList = splitTags(tags);
  const tagsInvalid =
    tagList.length > MAX_TAGS || tagList.some((t) => t.length > TAG_CHARS);
  const overCap = drafts > MAX_IMPORT_CASES;

  const submit = () =>
    onCreate({
      goal: asksKind ? goal : null,
      startingData,
      suite: suite.trim(),
      tags: SHOW_TAGS ? tagList : [],
    });

  return (
    <Stack sx={{ minHeight: 0 }}>
      <Stack spacing={2} sx={{ px: 2, py: 2 }}>
        <Selection kind={kind} picks={picks} onBack={onBack} />
        {asksKind ? (
          <GoalCards value={goal} onChange={setGoal} sources={picks.count} />
        ) : null}
        <Box>
          <Heading>{SETTINGS_COPY.startingHeading}</Heading>
          <TextField
            select
            size="small"
            fullWidth
            label={SETTINGS_COPY.startingLabel}
            value={startingData}
            onChange={(e) => setStartingData(e.target.value)}
            helperText={STARTING_DATA[startingData].detail}
          >
            {Object.keys(STARTING_DATA).map((key) => (
              <MenuItem key={key} value={key}>
                {STARTING_DATA[key].label}
              </MenuItem>
            ))}
          </TextField>
        </Box>
        <Box>
          <Heading>{SETTINGS_COPY.whereHeading}</Heading>
          <Typography sx={{ typography: "s1", color: "text.secondary", mb: 1 }}>
            {SETTINGS_COPY.into(env?.name)}
          </Typography>
          <Stack direction="row" spacing={1.5}>
            {/* Optional: pick one of this environment's suites, or type a
                new name (a new suite is made if it doesn't exist). */}
            <Autocomplete
              freeSolo
              size="small"
              options={suites}
              inputValue={suite}
              onInputChange={(_, v) => setSuite(v.slice(0, SUITE_CHARS))}
              sx={{ flex: 1 }}
              renderInput={(params) => (
                <TextField
                  {...params}
                  label={SETTINGS_COPY.suite}
                  placeholder={SETTINGS_COPY.suitePlaceholder}
                  helperText={SETTINGS_COPY.suiteHelp}
                />
              )}
            />
            {/* Optional, next to Suite: tags describe and filter; the suite
                is where the drafts go. Applied when the drafts are added. */}
            {SHOW_TAGS && (
              <TextField
                size="small"
                label={SETTINGS_COPY.tags}
                placeholder={SETTINGS_COPY.tagsPlaceholder}
                error={tagsInvalid}
                value={tags}
                onChange={(e) => setTags(e.target.value)}
                sx={{ flex: 1 }}
              />
            )}
          </Stack>
        </Box>
        {isDataset ? (
          <ProductionLine
            isProduction={!!picks.isProduction}
            datasetName={picks.datasetName}
            onTag={onTagProduction}
          />
        ) : null}
      </Stack>

      <Box
        sx={{ px: 2, py: 1.5, borderTop: "1px solid", borderColor: "divider" }}
      >
        {overCap ? (
          <Alert severity="error">{SETTINGS_COPY.overCap}</Alert>
        ) : batches > 1 ? (
          <Alert severity="warning">
            {SETTINGS_COPY.batches(kind, picks.count, drafts, batches)}
          </Alert>
        ) : (
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {SETTINGS_COPY.batches(kind, picks.count, drafts, batches)}
          </Typography>
        )}
      </Box>
      <PanelFooter slot={footer}>
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={overCap || tagsInvalid || picks.count === 0}
          onClick={submit}
          startIcon={<Iconify icon="solar:add-circle-linear" width={16} />}
        >
          {SETTINGS_COPY.create(drafts, goalOption)}
        </Button>
      </PanelFooter>
    </Stack>
  );
}
DraftSettings.propTypes = {
  env: PropTypes.object,
  /* trace | session | call | transcript | dataset */
  kind: PropTypes.string.isRequired,
  /* { count, ids?, names?, projectName?, simulated?, everyMatching?,
       datasetName?, isProduction?, defaultGoal? } */
  picks: PropTypes.object.isRequired,
  onBack: PropTypes.func,
  /* ({ goal, startingData, suite, tags }) */
  onCreate: PropTypes.func.isRequired,
  footer: PropTypes.any,
  onTagProduction: PropTypes.func,
  /* Production traces: no kind is asked for; each trace's kind is inferred. */
  inferKind: PropTypes.bool,
  /* Names of the suites this environment already has. */
  suites: PropTypes.arrayOf(PropTypes.string),
};

function Heading({ children }) {
  return (
    <Typography sx={{ typography: "s1", fontWeight: 600, mb: 0.75 }}>
      {children}
    </Typography>
  );
}
Heading.propTypes = { children: PropTypes.node };

/* What was picked, with a way back to the picks. */
function Selection({ kind, picks, onBack }) {
  /* A dataset row's id means nothing to a person: its count and dataset say it. */
  const ids =
    kind === "transcript"
      ? picks.names || []
      : kind === "dataset"
        ? []
        : picks.ids || [];
  const scope =
    kind === "transcript" || kind === "dataset"
      ? null
      : SETTINGS_COPY.observeScope({
          projectName: picks.projectName,
          kind,
          everyMatching: !!picks.everyMatching,
          simulated: !!picks.simulated,
        });
  const more = picks.count - Math.min(ids.length, SHOWN_IDS);
  return (
    <Box
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        px: 1.5,
        py: 1,
      }}
    >
      <Stack direction="row" alignItems="baseline" spacing={1}>
        <Typography sx={{ typography: "s1", fontWeight: 600, flex: 1 }}>
          {SETTINGS_COPY.selection(kind, picks.count, picks.datasetName)}
        </Typography>
        {onBack ? (
          <Link
            component="button"
            type="button"
            variant="body2"
            onClick={onBack}
          >
            {SETTINGS_COPY.changeSelection}
          </Link>
        ) : null}
      </Stack>
      {ids.length ? (
        <Typography
          sx={{
            typography: "s3",
            fontFamily: MONO,
            color: "text.secondary",
            mt: 0.25,
            wordBreak: "break-all",
          }}
        >
          {ids.slice(0, SHOWN_IDS).join(", ")}
          {more > 0 ? ` ${SETTINGS_COPY.moreIds(more)}` : ""}
        </Typography>
      ) : null}
      {scope ? (
        <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.25 }}>
          {scope}
        </Typography>
      ) : null}
    </Box>
  );
}
Selection.propTypes = {
  kind: PropTypes.string,
  picks: PropTypes.object,
  onBack: PropTypes.func,
};

function GoalCards({ value, onChange, sources }) {
  return (
    <Box>
      <Heading>{SETTINGS_COPY.goalHeading}</Heading>
      <Stack
        spacing={0.75}
        role="radiogroup"
        aria-label={SETTINGS_COPY.goalHeading}
      >
        {GOALS.map((g) => {
          const off = (g.min || 1) > sources;
          const checked = value === g.id;
          return (
            <ButtonBase
              key={g.id}
              role="radio"
              aria-checked={checked}
              aria-disabled={off}
              aria-label={g.label}
              disabled={off}
              onClick={() => onChange(g.id)}
              sx={{
                display: "block",
                textAlign: "left",
                border: "1px solid",
                borderColor: checked ? "text.primary" : "divider",
                borderRadius: 1,
                px: 1.5,
                py: 1,
                opacity: off ? 0.5 : 1,
                ...focusRing,
              }}
            >
              <Typography sx={{ typography: "s1", fontWeight: 600 }}>
                {g.label}
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                {SETTINGS_COPY.keepsMakes(g)}
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                {off ? `Needs ${g.min} or more` : SETTINGS_COPY.needs(g)}
              </Typography>
            </ButtonBase>
          );
        })}
      </Stack>
    </Box>
  );
}
GoalCards.propTypes = {
  value: PropTypes.string,
  onChange: PropTypes.func,
  sources: PropTypes.number,
};

/* A dataset's production tag decides regression tests. */
function ProductionLine({ isProduction, datasetName, onTag }) {
  const [tagged, setTagged] = useState(isProduction);
  if (tagged)
    return (
      <Typography sx={{ typography: "s1", color: "text.secondary" }}>
        {SETTINGS_COPY.production}
      </Typography>
    );
  return (
    <Stack direction="row" spacing={1} alignItems="baseline">
      <Typography sx={{ typography: "s1", color: "text.secondary" }}>
        {SETTINGS_COPY.notProduction}
      </Typography>
      {onTag ? (
        <Link
          component="button"
          type="button"
          variant="body2"
          onClick={() => {
            onTag();
            setTagged(true);
          }}
        >
          {SETTINGS_COPY.tagProduction(datasetName)}
        </Link>
      ) : null}
    </Stack>
  );
}
ProductionLine.propTypes = {
  isProduction: PropTypes.bool,
  datasetName: PropTypes.string,
  onTag: PropTypes.func,
};
