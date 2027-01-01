import Section from "src/components/section";
import React, { useEffect, useId, useRef, useState } from "react";
import PropTypes from "prop-types";
import { enqueueSnackbar } from "notistack";
import { visuallyHidden } from "@mui/utils";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Divider,
  IconButton,
  Link,
  MenuItem,
  Radio,
  Skeleton,
  Stack,
  TextField,
  Typography,
  useMediaQuery,
  useTheme,
} from "@mui/material";
import { Link as RouterLink } from "react-router-dom";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import SideDrawer from "src/components/side-drawer";
import { paths } from "src/routes/paths";
import { useGetProjectDetails } from "src/api/project/project-detail";
import { useInsightsHub } from "src/sections/insights-hub/hubContext";
import { PROJECT_SOURCE } from "src/utils/constants";
import QuestionEditor from "../QuestionEditor";
import {
  ANSWER_TYPES,
  HUB_RUN_READS,
  MAX_QUESTIONS,
  PROJECT_KINDS,
  cleanCategories,
  readOption,
  readsFor,
  validateInstantEval,
} from "../instantEvalPayloads";
import ScopeFilterBar from "src/sections/projects/ScopeFilterBar";
import {
  VIEWER_CANT_RUN,
  useCanStartRuns,
} from "src/sections/projects/runPermission";
import {
  defaultReads,
  draftsFromQuestions,
  emptyDraft,
  formatCount,
  hubUnitMeta,
  unitMeta,
} from "../instantEvalUnits";
import { useInstantEvals } from "../useInstantEval";
import { useJevAvailability } from "../useJevAvailability";
import { CREDENTIAL_MODE } from "src/sections/develop-detail/Common/modelAccess";
import {
  examplesFor,
  presetLabels as examplePresetLabels,
} from "./askExamples";
import {
  MAX_HANDOVER,
  choiceCost,
  creditsPerAnswer,
  defaultChoice,
  maxSampleSize,
  offeredSizes,
  parseSampleSize,
  sampleSizeProblem,
  useAskScope,
  usePresetCounts,
  withSampleChoice,
} from "./askPopulation";
import {
  creditAmount,
  creditCount,
  creditWords,
  durationWords,
} from "./askFilter";
import { sourceViewTitle } from "./askLinks";
import { scopeWords } from "./askFormat";
import { inAppHref } from "./askOrigin";
import { splitWindow } from "src/sections/projects/observeScope";

const asDraft = (entry) => draftsFromQuestions([entry])[0];

// Whether a scope narrows by filters besides its date range.
const scopeHasFilters = (scope) =>
  splitWindow(scope?.filters).filters.length > 0;

// The way back a hand-off carries (`{label, href, from}`, as a topic's
// hand-offs build it), when it says where it came from and leads to a page
// of this app.
const handoffBack = (seed) => {
  const back = seed?.back;
  return back?.from && inAppHref(back.href) ? back : null;
};

// What a topic's hand-off wrote its question from, for the banner's ⓘ.
const WRITTEN_FROM = {
  root_cause:
    "The question was written from this topic’s root cause. Edit it freely.",
  resolution:
    "The question asks whether this topic’s requests were resolved. Edit it freely.",
};

const ALL = "all";
// The smallest sample the confirm drawer offers in place of every row: one
// that gives a share within a few points (about ±10 at 100).
const MIN_DRAWER_SAMPLE = 100;
// The least a size choice's skeleton fills (padding, title row and its
// one-line cost); the hidden reserve row sets the real height.
const CHOICE_CARD_HEIGHT = 64;
// A size choice's least width, and the gap between two.
const CHOICE_CARD_MIN_WIDTH = 240;
const CHOICE_GAP = 1.25;
// Side by side once the composer itself has room for two cards, stacked
// below that. Its own width, not the window's: History open beside it takes
// some, and the hidden reserve's two cards must never widen it.
const CHOICES_SIDE_BY_SIDE = `@container (min-width: ${
  2 * CHOICE_CARD_MIN_WIDTH + CHOICE_GAP * 8
}px)`;
const choiceRowSx = {
  flexDirection: "column",
  [CHOICES_SIDE_BY_SIDE]: { flexDirection: "row" },
};
const noop = () => {};
// The hidden reserve's text: as long as a big view's real cost lines, so it
// wraps like them, in words no real card shows.
const RESERVE_SAMPLE_DETAIL =
  "Reads up to 5,000 rows · about 300 points · about 20 min. Picked from the view; the same rows each time.";
const RESERVE_ALL_DETAIL =
  "Reads up to 100,000 rows · about 6,000 points · about 7 h";
const RESERVE_ALL_NOTE = "You confirm the cost here before it begins.";
// A hub row's short cost, as long as a big view's.
const RESERVE_SHORT_COST = "~$60.00 · ~7 h";
// The least a hub size row's skeleton fills.
const CHOICE_ROW_HEIGHT = 40;
const SAMPLE_PICK = "Picked at random; the same rows each time.";
// A sample size typed in rather than picked from the menu.
const CUSTOM = "custom";

// Inside the hub, what Ask reads, costs and saves is a tooltip on the button
// rather than a line under it. The span takes the hover while it's disabled.
function HubAskTip({ inHub, lines, children }) {
  if (!inHub) return children;
  return (
    <CustomTooltip
      show
      placement="top"
      describeChild
      title={lines.map((line) => (
        <Box key={line} component="span" sx={{ display: "block" }}>
          {line}
        </Box>
      ))}
    >
      <Box component="span" sx={{ display: "inline-flex" }}>
        {children}
      </Box>
    </CustomTooltip>
  );
}

HubAskTip.propTypes = {
  inHub: PropTypes.bool,
  lines: PropTypes.arrayOf(PropTypes.string).isRequired,
  children: PropTypes.node,
};

// An ⓘ in the hub composer: what a line used to say under it.
function HubInfo({ tip, name }) {
  return (
    <CustomTooltip show describeChild placement="top" title={tip}>
      <Box
        component="span"
        tabIndex={0}
        aria-label={name}
        // Inside a size choice it explains the choice; it doesn't pick it.
        onClick={(event) => event.stopPropagation()}
        sx={{
          display: "inline-flex",
          alignItems: "center",
          flexShrink: 0,
          color: "text.disabled",
          cursor: "help",
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "border.focus",
          },
        }}
      >
        <Iconify icon="solar:info-circle-linear" width={13} />
      </Box>
    </CustomTooltip>
  );
}

HubInfo.propTypes = {
  tip: PropTypes.node.isRequired,
  name: PropTypes.string.isRequired,
};

function ChoiceCard({
  selected,
  onSelect,
  title,
  detail,
  note,
  noteIsReason,
  disabled,
  aside,
  children,
  variant = "card",
  cost,
  info,
}) {
  const titleId = useId();
  // In the hub a choice is one row of the composer's panel: its short cost
  // on the title row, the full cost in the title's ⓘ, no border of its own.
  const row = variant === "row";
  // The note sits outside the radio, at full opacity: it can say why the
  // choice can't run (in full contrast) and hold the way forward (a smaller
  // sample, billing), which stays usable when the choice is not. `aside` is
  // a way forward too, so it sits outside the radio, in the card's corner.
  const radio = (
    <Box
      role="radio"
      aria-checked={selected}
      aria-disabled={disabled || undefined}
      aria-labelledby={row ? titleId : undefined}
      tabIndex={disabled ? -1 : 0}
      onClick={disabled ? undefined : onSelect}
      onKeyDown={(event) => {
        // Only keys aimed at the radio itself: the size menu inside it
        // (portalled, but still bubbling through React) handles its own.
        if (event.target !== event.currentTarget) return;
        if (!disabled && (event.key === "Enter" || event.key === " ")) {
          event.preventDefault();
          onSelect();
        }
      }}
      sx={{
        borderRadius: 1,
        cursor: disabled ? "not-allowed" : "pointer",
        opacity: disabled ? 0.55 : 1,
        "&:focus-visible": {
          outline: "2px solid",
          outlineColor: "border.focus",
          outlineOffset: 4,
        },
      }}
    >
      <Stack
        direction="row"
        spacing={1}
        alignItems="center"
        sx={{ pr: aside && !row ? 16 : 0 }}
      >
        {/* The card is the radio; the themed box only shows its state. */}
        <Box aria-hidden sx={{ display: "flex", flexShrink: 0 }}>
          <Radio
            checked={selected}
            disabled={disabled}
            tabIndex={-1}
            disableRipple
            sx={{ p: 0 }}
          />
        </Box>
        <Typography
          id={row ? titleId : undefined}
          variant="body2"
          component="div"
          fontWeight={600}
          sx={{ flex: row ? "0 1 auto" : 1 }}
        >
          {title}
        </Typography>
        {row && info && <HubInfo tip={info} name="What this choice reads" />}
        {children}
        {row && (
          <Typography
            variant="caption"
            color="text.secondary"
            component="span"
            data-testid="choice-cost"
            sx={{
              ml: "auto",
              pl: 1,
              flexShrink: 0,
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {cost}
          </Typography>
        )}
      </Stack>
      {!row && (
        <Typography
          variant="caption"
          color="text.secondary"
          component="p"
          sx={{ mt: 0.5, pl: 3.25, fontVariantNumeric: "tabular-nums" }}
        >
          {detail}
        </Typography>
      )}
    </Box>
  );
  const noteLine = note && (
    <Typography
      variant="caption"
      color={noteIsReason ? "text.primary" : "text.secondary"}
      component="p"
      sx={{ mt: noteIsReason ? 0.5 : 0, pl: 3 }}
    >
      {note}
    </Typography>
  );
  if (row)
    return (
      <Box sx={{ py: 1.25 }}>
        {radio}
        {aside && <Box sx={{ mt: 0.5, pl: 3.25 }}>{aside}</Box>}
        {noteLine}
      </Box>
    );
  return (
    <Section
      variant="panel"
      sx={{
        position: "relative",
        // Stacked, a card keeps its own height (the cell can be two cards
        // tall) and narrows with the composer; side by side, the two share
        // the row and each keeps room for its cost line.
        flex: "none",
        [CHOICES_SIDE_BY_SIDE]: { flex: 1, minWidth: CHOICE_CARD_MIN_WIDTH },
        p: 1.5,
        borderColor: selected ? "border.selected" : "divider",
      }}
    >
      {radio}
      {aside && (
        <Box sx={{ position: "absolute", top: 12, right: 12 }}>{aside}</Box>
      )}
      {noteLine}
    </Section>
  );
}

ChoiceCard.propTypes = {
  selected: PropTypes.bool,
  onSelect: PropTypes.func.isRequired,
  title: PropTypes.node.isRequired,
  detail: PropTypes.node,
  note: PropTypes.node,
  // The note says why the choice can't run, not just a hint.
  noteIsReason: PropTypes.bool,
  disabled: PropTypes.bool,
  // A link beside the choice, kept out of the radio.
  aside: PropTypes.node,
  children: PropTypes.node,
  // "card" (Observe) or "row" (the hub's panel).
  variant: PropTypes.oneOf(["card", "row"]),
  // A row's short cost ("~59 credits · ~4 min") and its title's ⓘ.
  cost: PropTypes.node,
  info: PropTypes.node,
};

// "~$0.59 · ~4 min", "<$0.01 · ~10 s", or "~4 min" where answers aren't
// billed: a hub size choice's cost, beside its title.
const shortCost = (cost) => {
  if (!cost) return "";
  const time = durationWords(cost.seconds).replace(/^about /, "~");
  if (cost.credits == null) return time;
  const amount = creditCount(cost.credits);
  const price = amount.startsWith("<") ? amount : `~${amount}`;
  return `${price} · ${time}`;
};

// "Reads 1,000 sessions · about $0.60 · about 4 min"; without cost where
// answers aren't billed.
const costLine = (cost, unit, estimate) => {
  if (!cost) return "";
  const noun = unit === "users" ? "sessions" : unitMeta(unit).plural;
  const upTo = unit === "users" ? "up to " : "";
  const perUser = estimate?.sessions_per_user
    ? ` (${estimate.sessions_per_user} per user)`
    : "";
  return [
    `Reads ${upTo}${cost.rows.toLocaleString()} ${noun}${perUser}`,
    cost.credits != null ? creditWords(cost.credits) : null,
    durationWords(cost.seconds),
  ]
    .filter(Boolean)
    .join(" · ");
};

const billingLink = (
  <Link component={RouterLink} to={paths.dashboard.settings.billing}>
    Open billing
  </Link>
);

// "This run needs about $60.00; you have $12.00 left this month.
// Read a sample of 20,000 instead", or why billing stops every run.

function CreditNote({ cost, estimate, unit, onChoose }) {
  if (cost.blocked)
    return (
      <>
        {estimate.credit_check?.message}
        <Box component="span" sx={{ display: "block", mt: 0.25 }}>
          {billingLink}
        </Box>
      </>
    );
  const left = cost.creditsLeft || 0;
  const fits = cost.fitsSize || 0;
  // What is left is a pause budget's, not the plan's: the budget is the
  // user's to raise, so billing is offered alongside a sample that fits.
  const budget = estimate.credit_check?.error_code === "BUDGET_LIMIT";
  // Sign-up and added credits: none of them come back next month.
  const usedUp =
    estimate.credit_check?.error_code === "DEVELOPER_CREDITS_EXHAUSTED";
  const some = left >= 0.05;
  const leftText = some ? creditAmount(left) : null;
  const leftProse = leftText?.startsWith("<")
    ? `under ${leftText.slice(1)}`
    : leftText;
  let have = `you have ${leftProse || "none"} left this month.`;
  if (budget)
    have = `your budget limit allows ${leftProse || "no"} more this month.`;
  if (usedUp)
    have =
      "your credits are used up. Add credits or upgrade your plan in billing to run it.";
  return (
    <>
      This run needs {creditWords(cost.credits)}; {have}
      <Box component="span" sx={{ display: "block", mt: 0.25 }}>
        {fits > 0 && (
          <Link component="button" type="button" onClick={() => onChoose(fits)}>
            Read a sample of {fits.toLocaleString()} {unitMeta(unit).plural}{" "}
            instead
          </Link>
        )}
        {fits > 0 && budget && " · "}
        {(fits <= 0 || budget) && billingLink}
      </Box>
    </>
  );
}

CreditNote.propTypes = {
  cost: PropTypes.object.isRequired,
  estimate: PropTypes.object.isRequired,
  unit: PropTypes.string.isRequired,
  onChoose: PropTypes.func.isRequired,
};

// "A sample of [1500] sessions": a sample size typed in, costed as it settles.
function SampleSizeBox({ custom, plural, lead = "A sample of" }) {
  return (
    <Stack component="span" direction="row" spacing={0.75} alignItems="center">
      <span>{lead}</span>
      <TextField
        size="small"
        variant="standard"
        type="number"
        autoFocus={custom.focus}
        value={custom.text}
        onChange={(event) => custom.onText(event.target.value)}
        error={Boolean(custom.problem)}
        inputProps={{
          min: 1,
          max: custom.max || undefined,
          step: 1,
          inputMode: "numeric",
          "aria-label": "Custom sample size",
        }}
        sx={{
          width: 96,
          "& .MuiInput-input": {
            py: 0,
            typography: "s1",
            fontWeight: 600,
            fontVariantNumeric: "tabular-nums",
          },
        }}
      />
      <span>{plural}</span>
      {custom.updating && !custom.problem && (
        <CircularProgress
          size={12}
          thickness={5}
          aria-label="Costing this sample"
        />
      )}
    </Stack>
  );
}

SampleSizeBox.propTypes = {
  custom: PropTypes.object.isRequired,
  plural: PropTypes.string.isRequired,
  lead: PropTypes.string,
};

// Why a typed size can't run, and the largest that can, one click away.
function SizeProblem({ problem, onUse }) {
  return (
    <>
      {problem.message}
      {problem.max > 0 && (
        <>
          {" "}
          <Link
            component="button"
            type="button"
            onClick={(event) => {
              event.stopPropagation();
              onUse(String(problem.max));
            }}
          >
            Use {problem.max.toLocaleString()}
          </Link>
        </>
      )}
    </>
  );
}

SizeProblem.propTypes = {
  problem: PropTypes.shape({ message: PropTypes.string, max: PropTypes.number })
    .isRequired,
  onUse: PropTypes.func.isRequired,
};

function ScopeCard({
  projectId,
  unit,
  scope,
  from,
  startedFrom,
  population,
  onScopeChange,
  notice,
  onUseView,
  choice,
  sizes,
  shownSize,
  custom,
  sizeNotice,
  onChoose,
  questions,
  empty = false,
  embedded = false,
  countPresets,
  projectName,
}) {
  // The hub names an agent's traces runs and a voice project's calls.
  const { inHub, unitWord } = useInsightsHub();
  const meta = inHub ? hubUnitMeta(unit, unitWord) : unitMeta(unit);
  const fixed = population.handedOver;
  // Every unit of a topic, counted by the server in the date range and
  // narrowed by the scope's own filters.
  const { topic } = population;
  const words = fixed ? scopeWords(from) : "";
  const { estimate } = population;
  // In the hub the choices are rows of the composer's panel, every one first.
  const variant = embedded ? "row" : "card";
  const rowsSx = embedded ? { flexDirection: "column" } : choiceRowSx;
  // Each date preset's count, read only while the date menu is open (a
  // count read before shows again from the cache). Not for filters the
  // server can't count, which no preset could either.
  const presetsCounted = Boolean(
    countPresets && !fixed && !population.fallback,
  );
  const [dateMenuOpen, setDateMenuOpen] = useState(false);
  const presetCounts = usePresetCounts({
    projectId,
    unit,
    scope,
    enabled: presetsCounted && dateMenuOpen,
  });
  const count = estimate?.population ?? 0;
  const sampled =
    choice !== ALL && !custom.coversAll && (sizes.length > 0 || custom.small);
  // The sample card shows a typed size while it is chosen, or was last.
  const typed = custom.shown;
  const sampleCost = typed
    ? custom.problem
      ? null
      : choiceCost(custom.estimate, custom.size, questions)
    : choiceCost(estimate, shownSize, questions);
  const allCost = choiceCost(estimate, null, questions);
  // A budget pause stops every choice: it is said once, beside the one
  // chosen, not under a choice that isn't.
  const noteHere = (cost, chosen) => !cost?.blocked || chosen;
  const noun = count === 1 ? meta.noun : meta.plural;
  const counted = `${formatCount(count, estimate?.population_is_lower_bound)} ${noun}`;
  const view = sourceViewTitle(unit);
  const fromWords = words ? ` from ${words}` : "";
  // In the hub a question asked about the whole project (not started from a
  // view) names the project, as the design does; one from a view names it.
  let headline =
    embedded && projectName && !startedFrom
      ? `${counted} in ${projectName}`
      : `${counted} in the ${view} view`;
  if (topic) headline = `${counted} in ${topic.name || "this topic"}`;
  else if (fixed)
    headline = `${formatCount(count)} selected ${noun}${fromWords}`;
  else if (population.fallback)
    headline = `${counted}, the newest in the ${view} view`;
  // What the count is of; the hub says it in the headline's ⓘ.
  const startedWords = startedFrom ? `, started from ${startedFrom}` : "";
  let about = `Counted with this date range and filters${startedWords}.`;
  if (topic)
    about = scopeHasFilters(scope)
      ? `Every ${meta.noun} Topics put in this topic that these filters keep, in this date range.`
      : `Every ${meta.noun} Topics put in this topic, in this date range.`;
  else if (fixed) about = "Exactly the rows handed over.";
  // Where the count stands: said in words, in the hub too.
  let status = null;
  if (population.tooMany)
    status = `Only the first ${MAX_HANDOVER.toLocaleString()} rows handed over are read.`;
  else if (population.fallback)
    status = `The server can't count these filters, so Jev reads the newest ${count.toLocaleString()} the view shows.`;
  else if (population.counting)
    status = `Still counting the ${meta.plural} these filters match; you can start now.`;
  // A count that failed. The server's refusal of a topic (Topics off, the
  // topic gone, another unit) is said in its words: asking again won't help.
  const refused = topic ? population.refusal : null;
  const countFailed = topic
    ? `The ${meta.plural} in ${topic.name || "this topic"} couldn't be counted.`
    : `The ${meta.plural} in that view couldn't be counted.`;
  const useView = fixed && onUseView && (
    <Link component="button" type="button" onClick={onUseView}>
      Use the view&apos;s filters instead
    </Link>
  );
  // The sample's words: its cost line (an ⓘ in the hub) and its title.
  const sampleLead = embedded ? "A random sample of" : "A sample of";
  const sampleDetail = sampleCost
    ? `${costLine(sampleCost, unit, typed ? custom.estimate : estimate)}. ${SAMPLE_PICK}`
    : null;
  let everyNote = null;
  if (allCost?.creditLimited) {
    if (noteHere(allCost, !sampled))
      everyNote = (
        <CreditNote
          cost={allCost}
          estimate={estimate}
          unit={unit}
          onChoose={onChoose}
        />
      );
  } else if (allCost && !allCost.allowed) {
    everyNote = `Over the ${estimate.max_rows.toLocaleString()}-row limit for one run. Read a sample, or narrow the ${topic ? "date range or filters" : "filters"}.`;
  } else if (allCost?.needsConfirm) {
    everyNote =
      allCost.credits != null
        ? "You confirm the cost before it starts."
        : "You confirm before it starts.";
  }
  // Every row: "Every one of the N" in the hub (and on a view too small to
  // sample), "All N" beside a sample on Observe.
  const everyLead = sizes.length && !embedded ? "All " : "Every one of the ";
  // A count that is only a lower bound keeps its "+", as the headline does.
  const everyTitle = `${everyLead}${formatCount(
    count,
    estimate?.population_is_lower_bound,
  )}`;
  const everyChoice = (
    <ChoiceCard
      key="every"
      variant={variant}
      selected={!sampled}
      onSelect={() => onChoose(ALL)}
      disabled={!allCost?.allowed}
      title={everyTitle}
      detail={costLine(allCost, unit, estimate)}
      cost={shortCost(allCost)}
      info={costLine(allCost, unit, estimate) || undefined}
      noteIsReason={!allCost?.allowed}
      note={everyNote}
      aside={
        count > 1 && custom.small && !custom.shown ? (
          // On a view too small for the fixed sizes, the way to a typed
          // sample sits in the card, so it adds no row once counted.
          <Link
            component="button"
            type="button"
            variant="caption"
            onClick={custom.onOpen}
          >
            Read a sample instead
          </Link>
        ) : null
      }
    />
  );
  // On a view too small for the fixed sizes, "Read a sample instead" turns
  // into a second choice beside every row, chosen, with its size box: a
  // radio like the sample at a big scope, in the same place, so one of the
  // two always reads as picked.
  const smallCostLine =
    sampleCost && !custom.problem && !custom.coversAll
      ? `${costLine(sampleCost, unit, custom.estimate)}. ${SAMPLE_PICK}`
      : null;
  let smallNote = null;
  if (custom.problem)
    smallNote = <SizeProblem problem={custom.problem} onUse={custom.onText} />;
  else if (custom.coversAll)
    smallNote = `That is every one of the ${count.toLocaleString()}, so Jev reads every one.`;
  else if (sampled && sampleCost?.creditLimited)
    smallNote = (
      <CreditNote
        cost={sampleCost}
        estimate={estimate}
        unit={unit}
        onChoose={(size) => custom.onText(String(size))}
      />
    );
  const smallSample =
    count > 1 && custom.small && custom.shown ? (
      <ChoiceCard
        key="small-sample"
        variant={variant}
        selected={sampled}
        onSelect={() => onChoose(CUSTOM)}
        title={
          <SampleSizeBox
            custom={custom}
            plural={meta.plural}
            lead={sampleLead}
          />
        }
        detail={smallCostLine}
        cost={smallCostLine ? shortCost(sampleCost) : null}
        info={smallCostLine || SAMPLE_PICK}
        noteIsReason={Boolean(
          custom.problem || (sampled && sampleCost?.creditLimited),
        )}
        note={smallNote}
        aside={
          <Link
            component="button"
            type="button"
            variant="caption"
            onClick={custom.onClose}
          >
            Read every one instead
          </Link>
        }
      />
    ) : null;
  const content = (
    <>
      <Stack direction="row" spacing={1.5} alignItems="flex-start">
        <Iconify
          icon={embedded ? "solar:widget-linear" : "solar:eye-scan-linear"}
          width={18}
          sx={{ color: "text.secondary", mt: 0.25, flexShrink: 0 }}
        />
        <Box sx={{ flex: 1, minWidth: 0 }}>
          {population.isLoading ? (
            <Typography variant="body2" component="div">
              <Skeleton variant="text" width={300} />
            </Typography>
          ) : population.isError ? (
            <Typography variant="body2" color="status.danger.fg">
              {refused || countFailed}
              {!refused && (
                <>
                  {" "}
                  <Link
                    component="button"
                    type="button"
                    onClick={() => population.refetch()}
                  >
                    Retry
                  </Link>
                </>
              )}
            </Typography>
          ) : (
            <Stack direction="row" spacing={1} alignItems="center">
              <Typography
                variant="body2"
                sx={{
                  fontWeight: 600,
                  fontVariantNumeric: "tabular-nums",
                  opacity: population.isUpdating ? 0.6 : 1,
                }}
              >
                {headline}
              </Typography>
              {embedded && <HubInfo tip={about} name="What this counts" />}
              {(population.isUpdating || population.counting) && (
                <CircularProgress
                  size={12}
                  thickness={5}
                  aria-label={`Counting the ${meta.plural}`}
                />
              )}
            </Stack>
          )}
          {embedded ? (
            (status || useView) && (
              <Typography
                variant="caption"
                color="text.secondary"
                component="p"
                role={status ? "status" : undefined}
              >
                {status}
                {status && useView && " "}
                {useView}
              </Typography>
            )
          ) : (
            <Typography variant="caption" color="text.secondary" component="p">
              {status || about}
              {useView && <> {useView}</>}
            </Typography>
          )}
          {!fixed && (
            <Box sx={{ mt: 1.25 }}>
              <ScopeFilterBar
                projectId={projectId}
                unit={unit}
                scope={scope}
                onChange={onScopeChange}
                presetCounts={presetsCounted ? presetCounts : undefined}
                onDateMenuChange={countPresets ? setDateMenuOpen : undefined}
              />
            </Box>
          )}
          {notice && (
            <Typography
              variant="caption"
              color="text.secondary"
              component="p"
              role="status"
              sx={{ mt: 0.75 }}
            >
              {notice}
            </Typography>
          )}
        </Box>
      </Stack>
      {/* The size choices' place. A hidden row of the counted cards' tallest
          usual shapes (a sample with its size menu and a cost line as long
          as a big sample's, every row with its confirm note) shares one grid
          cell with what shows: the skeleton
          while counting, nothing after a failed or empty count, the real
          cards once counted. The cell is never shorter than a counted row,
          so the question box and suggestions below never jump. In the hub a
          count settled at 0 has no choices coming, so the place goes too. */}
      <Box
        data-testid="scope-choices"
        sx={{
          display: empty ? "none" : "grid",
          mt: 1.75,
          containerType: "inline-size",
          "& > *": { gridArea: "1 / 1" },
        }}
      >
        <Stack
          spacing={embedded ? 0 : CHOICE_GAP}
          useFlexGap
          aria-hidden
          data-testid="scope-choices-reserve"
          divider={embedded ? <Divider /> : undefined}
          sx={{ ...rowsSx, visibility: "hidden" }}
        >
          <ChoiceCard
            variant={variant}
            cost={RESERVE_SHORT_COST}
            selected={false}
            onSelect={noop}
            title={"\u00a0"}
            detail={RESERVE_SAMPLE_DETAIL}
          >
            <TextField
              select
              size="small"
              variant="standard"
              value=""
              tabIndex={-1}
              SelectProps={{ displayEmpty: true, renderValue: () => "\u00a0" }}
              sx={{ minWidth: 64, "& .MuiInput-input": { typography: "s1" } }}
            />
          </ChoiceCard>
          <ChoiceCard
            variant={variant}
            cost={RESERVE_SHORT_COST}
            selected={false}
            onSelect={noop}
            title={"\u00a0"}
            detail={RESERVE_ALL_DETAIL}
            note={RESERVE_ALL_NOTE}
          />
        </Stack>
        {!(estimate && count > 0) && (
          <Stack
            spacing={CHOICE_GAP}
            useFlexGap
            sx={rowsSx}
            aria-hidden
            data-testid={
              population.isLoading && !estimate
                ? "scope-choices-loading"
                : "scope-choices-space"
            }
          >
            {population.isLoading &&
              !estimate &&
              [0, 1].map((key) => (
                <Skeleton
                  key={key}
                  variant="rounded"
                  sx={
                    embedded
                      ? { flex: "none", height: CHOICE_ROW_HEIGHT }
                      : {
                          // Stacked, two cells' worth would overflow.
                          flex: "none",
                          height: CHOICE_CARD_HEIGHT,
                          minHeight: CHOICE_CARD_HEIGHT,
                          borderRadius: "8px",
                          [CHOICES_SIDE_BY_SIDE]: {
                            flex: 1,
                            height: "100%",
                            minWidth: CHOICE_CARD_MIN_WIDTH,
                          },
                        }
                  }
                />
              ))}
          </Stack>
        )}
        {estimate && count > 0 && (
          <Stack
            spacing={embedded ? 0 : CHOICE_GAP}
            useFlexGap
            divider={embedded ? <Divider /> : undefined}
            sx={rowsSx}
            role="radiogroup"
            aria-label="How many to read"
          >
            {embedded && everyChoice}
            {sizes.length > 0 && (
              <ChoiceCard
                variant={variant}
                selected={sampled}
                onSelect={() => onChoose(typed ? CUSTOM : shownSize)}
                title={
                  typed ? (
                    <SampleSizeBox
                      custom={custom}
                      plural={meta.plural}
                      lead={sampleLead}
                    />
                  ) : (
                    <>
                      {sampleLead}{" "}
                      <Box
                        component="span"
                        sx={{ fontVariantNumeric: "tabular-nums" }}
                      >
                        {shownSize.toLocaleString()}
                      </Box>
                    </>
                  )
                }
                detail={sampleDetail}
                cost={shortCost(sampleCost)}
                info={sampleDetail || SAMPLE_PICK}
                noteIsReason={Boolean(
                  (typed && custom.problem) || sampleCost?.creditLimited,
                )}
                note={
                  typed && custom.problem ? (
                    <SizeProblem
                      problem={custom.problem}
                      onUse={custom.onText}
                    />
                  ) : sampleCost?.creditLimited &&
                    noteHere(sampleCost, sampled) ? (
                    <CreditNote
                      cost={sampleCost}
                      estimate={estimate}
                      unit={unit}
                      onChoose={onChoose}
                    />
                  ) : null
                }
              >
                <TextField
                  select
                  size="small"
                  variant="standard"
                  value={typed ? CUSTOM : shownSize}
                  onClick={(event) => event.stopPropagation()}
                  onChange={(event) =>
                    onChoose(
                      event.target.value === CUSTOM
                        ? CUSTOM
                        : Number(event.target.value),
                    )
                  }
                  SelectProps={{
                    renderValue: () => "Change",
                    inputProps: { "aria-label": "Sample size" },
                  }}
                  sx={{
                    minWidth: 64,
                    "& .MuiInput-input": { typography: "s1" },
                  }}
                >
                  {sizes.map((size) => (
                    <MenuItem key={size} value={size}>
                      {size.toLocaleString()} {meta.plural}
                    </MenuItem>
                  ))}
                  <MenuItem value={CUSTOM}>Custom…</MenuItem>
                </TextField>
              </ChoiceCard>
            )}
            {smallSample}
            {!embedded && everyChoice}
          </Stack>
        )}
      </Box>
      {sizeNotice && (
        <Typography
          variant="caption"
          color="text.secondary"
          component="p"
          role="status"
          sx={{ mt: 1 }}
        >
          {sizeNotice}
        </Typography>
      )}
    </>
  );
  // In the hub the scope is the first part of the composer's one panel.
  if (embedded) return content;
  return (
    <Section variant="panel" sx={{ p: 2 }}>
      {content}
    </Section>
  );
}

ScopeCard.propTypes = {
  projectId: PropTypes.string.isRequired,
  unit: PropTypes.string.isRequired,
  scope: PropTypes.object.isRequired,
  // Where rows handed over came from ("Past 7D").
  from: PropTypes.string,
  // Where the date and filters came from ("the Users view").
  startedFrom: PropTypes.string,
  population: PropTypes.object.isRequired,
  onScopeChange: PropTypes.func.isRequired,
  notice: PropTypes.node,
  onUseView: PropTypes.func,
  choice: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  sizes: PropTypes.arrayOf(PropTypes.number).isRequired,
  shownSize: PropTypes.number,
  // A typed sample size: {shown, small, coversAll, text, size, problem,
  // estimate, updating, max, focus, onText, onOpen, onClose}.
  custom: PropTypes.object.isRequired,
  // Why the sample size changed on its own (the view shrank below it).
  sizeNotice: PropTypes.string,
  onChoose: PropTypes.func.isRequired,
  questions: PropTypes.number.isRequired,
  // The count settled at 0 in the hub: the size choices keep no place.
  empty: PropTypes.bool,
  // The hub: the scope's content without a panel of its own, the size
  // choices as rows (every one first), and what the count is of in an ⓘ.
  embedded: PropTypes.bool,
  // Show each date preset's count in the date menu.
  countPresets: PropTypes.bool,
  // The project's name, for a hub question about the whole project.
  projectName: PropTypes.string,
};

// A run past the confirm size, in a side drawer, worded as the design words
// it: what it reads, costs and takes, that answers keep arriving if you
// leave, and a random sample instead, or every row. No button takes focus
// on opening, so a held Enter can't spend the run.
function ConfirmDrawer({
  open,
  title,
  cap,
  reads,
  sample,
  sampleSize,
  billed,
  startLabel,
  starting,
  onBack,
  onSample,
  onStart,
}) {
  const titleId = useId();
  return (
    <SideDrawer
      open={open}
      onClose={onBack}
      size="sm"
      PaperProps={{
        "aria-labelledby": titleId,
        "data-testid": "ask-confirm-drawer",
      }}
    >
      <Stack sx={{ height: "100%" }}>
        <Stack
          direction="row"
          alignItems="flex-start"
          spacing={1}
          sx={{
            px: 2.5,
            pt: 2,
            pb: 1.5,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Typography
              id={titleId}
              variant="m1"
              component="h2"
              fontWeight={600}
              sx={{ fontVariantNumeric: "tabular-nums" }}
            >
              {title}
            </Typography>
            {cap != null && (
              <Typography variant="s1" color="text.secondary" component="p">
                Above the {cap.toLocaleString()}-row cap for one question
              </Typography>
            )}
          </Box>
          <IconButton aria-label="Close" size="small" onClick={onBack}>
            <Iconify icon="solar:close-linear" width={16} />
          </IconButton>
        </Stack>
        <Stack
          spacing={1.5}
          sx={{ flex: 1, px: 2.5, py: 2, fontVariantNumeric: "tabular-nums" }}
        >
          <Typography variant="s1">{reads}</Typography>
          <Typography variant="s1" color="text.secondary">
            Answers land on the timeline as they arrive and keep coming in the
            background if you leave.{sample ? ` ${sample}` : ""}
          </Typography>
        </Stack>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            pl: 2.5,
            // Clear of the app's floating assistant buttons.
            pr: 10,
            py: 1.25,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <Typography variant="s3" color="text.secondary" sx={{ flex: 1 }}>
            {billed ? "Billed as one eval run per answer" : ""}
          </Typography>
          {onSample && (
            <Button
              size="small"
              color="inherit"
              disabled={starting}
              onClick={onSample}
            >
              Read a sample of {sampleSize.toLocaleString()}
            </Button>
          )}
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={starting}
            onClick={onStart}
          >
            {startLabel}
          </Button>
        </Stack>
      </Stack>
    </SideDrawer>
  );
}

ConfirmDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  title: PropTypes.string.isRequired,
  // The confirm size it is past, in rows.
  cap: PropTypes.number,
  // "Reads every one of the 20,000 sessions. That is about 1,000 credits
  // and takes about 1 h 7 min."
  reads: PropTypes.string.isRequired,
  // What the sample offered instead gives; none when no size fits.
  sample: PropTypes.string,
  sampleSize: PropTypes.number,
  billed: PropTypes.bool,
  startLabel: PropTypes.string.isRequired,
  starting: PropTypes.bool,
  onBack: PropTypes.func.isRequired,
  onSample: PropTypes.func,
  onStart: PropTypes.func.isRequired,
};

/**
 * A new question, full page: what Jev should answer about the rows of a view
 * (its date and filters, editable here, or the rows handed over), what it
 * reads of each, and whether to read a random sample or every row, with what
 * each costs. A run past the confirm size restates its credits before it
 * starts.
 */
export default function AskComposer({
  projectId,
  unit,
  seed,
  initialQuestions,
  onQuestionsChange,
  scope,
  onScopeChange,
  scopeNotice,
  onUseView,
  starting,
  error,
  serverConfirm,
  onServerConfirm,
  onServerConfirmCancel,
  onAsk,
}) {
  const theme = useTheme();
  const phone = useMediaQuery(theme.breakpoints.down("sm"));
  const jev = useJevAvailability();
  const canRun = useCanStartRuns();
  // Inside the Insights hub: preset counts, label presets, a confirm drawer
  // and reads worded for the project's kind. Observe keeps its composer.
  const { inHub, unitWord } = useInsightsHub();
  // The hub names an agent's traces runs and a voice project's calls.
  const meta = inHub ? hubUnitMeta(unit, unitWord) : unitMeta(unit);
  const { data: projectDetail } = useGetProjectDetails(projectId, inHub);
  const projectKind =
    inHub &&
    (projectDetail?.source === PROJECT_SOURCE.SIMULATOR || unitWord === "call")
      ? PROJECT_KINDS.VOICE
      : undefined;
  // What Jev reads, worded in the hub for the project's own unit (an
  // agent's run read whole, a session's messages, a voice call read whole).
  const hubWord = inHub ? (projectKind ? "call" : unitWord) : undefined;
  const readWords = (value) => readOption(unit, value, projectKind, hubWord);
  // The hub reads an agent's runs and a voice project's calls whole by
  // default, with their task (or input) and final answer the one other
  // choice, as the design does.
  const runReads = Boolean(
    inHub && unit === "traces" && (unitWord === "run" || hubWord === "call"),
  );
  // A sample size typed in, read before the scope's estimate is known so
  // the server can cost it too.
  const [customText, setCustomText] = useState("");
  const [picked, setPicked] = useState(null);
  const typedSize = picked === CUSTOM ? parseSampleSize(customText) : null;
  const population = useAskScope({
    projectId,
    unit,
    scope,
    sampleSize: Number.isNaN(typedSize) ? null : typedSize,
  });
  const saved = useInstantEvals(projectId, { unit });
  // The labels a new Categories question starts from: the project's newest
  // category question's, else the example labels for this unit.
  const presetLabels =
    (saved.items || []).find(
      (item) =>
        item.answerType === ANSWER_TYPES.CATEGORY && item.labels?.length >= 2,
    )?.labels || examplePresetLabels(unit, inHub ? unitWord : null);
  // The examples a question starts from: in the hub, an agent's or a voice
  // project's own for its runs or calls.
  const examples = examplesFor(unit, inHub ? unitWord : null);
  // What was typed for another unit comes along when the unit changes.
  const [questions, setQuestions] = useState(() =>
    initialQuestions?.length
      ? initialQuestions
      : seed?.questions?.length
        ? draftsFromQuestions(seed.questions)
        : [emptyDraft()],
  );
  useEffect(() => {
    onQuestionsChange?.(questions);
  }, [questions, onQuestionsChange]);
  const [reads, setReads] = useState(() =>
    runReads ? HUB_RUN_READS[0] : defaultReads(unit),
  );
  // The project's kind can arrive after the composer opens: an agent's
  // runs then start on the whole run.
  useEffect(() => {
    if (runReads) setReads(HUB_RUN_READS[0]);
  }, [runReads]);
  // A sample of 1,000 above 1,000 rows, else every row, until one is picked.
  // The last sample size picked (or CUSTOM), offered again after a turn to
  // every row.
  const [lastSample, setLastSample] = useState(null);
  // Focus the size box when Custom… is picked, not when it reappears.
  const [focusCustom, setFocusCustom] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [touched, setTouched] = useState(false);
  const errors = questions.map((question) =>
    validateInstantEval(question, meta.noun),
  );
  const readChoices = runReads ? HUB_RUN_READS : readsFor(unit);
  const estimate = population.estimate;
  // A run's "Ask on 1,000" hands its question over to be asked on a random
  // sample: once the count is in, a toast says so with the whole count, as
  // the design words it. Once per hand-over.
  const sampleNotice = inHub ? Number(seed?.sampleNotice) || null : null;
  const toldSample = useRef(false);
  const noticeTotal =
    estimate && !estimate.population_is_lower_bound
      ? estimate.population
      : null;
  useEffect(() => {
    if (!sampleNotice || toldSample.current || noticeTotal == null) return;
    toldSample.current = true;
    // A view no larger than the sample is read whole, not sampled.
    if (noticeTotal <= sampleNotice) return;
    enqueueSnackbar(
      `Same question, on a random ${sampleNotice.toLocaleString()} of all ${noticeTotal.toLocaleString()} ${noticeTotal === 1 ? meta.noun : meta.plural}. Check it and press Ask.`,
    );
  }, [sampleNotice, noticeTotal, meta.noun, meta.plural]);
  // Whether answers cost credits here; where they don't, no credit figure
  // or billing line is shown.
  const billed = creditsPerAnswer(estimate) != null;
  // Server estimate wins when it declares credential_mode; otherwise fall back
  // to the preflight availability check.
  const managedMode =
    estimate?.credential_mode === CREDENTIAL_MODE.MANAGED ||
    (estimate?.credential_mode == null && jev.mode === CREDENTIAL_MODE.MANAGED);
  const filled = Math.max(1, questions.filter((q) => q.question.trim()).length);
  const sizes = offeredSizes(estimate, filled);
  const sampling = sizes.length > 0;
  const count = estimate?.population ?? 0;
  // A view too small for the fixed sizes reads every row, with a sample of
  // any size a click away.
  const small =
    Boolean(estimate) &&
    !population.handedOver &&
    !population.fallback &&
    !sampling &&
    count > 1;
  const [smallOpen, setSmallOpen] = useState(false);
  const typing = sampling || (small && smallOpen);
  // A pick the scope's new count no longer offers falls back to the default.
  const choice =
    (picked === CUSTOM && typing) || picked === ALL || sizes.includes(picked)
      ? picked
      : defaultChoice(estimate) ?? ALL;
  const typedShown = sampling
    ? choice === CUSTOM || (choice === ALL && lastSample === CUSTOM)
    : small && smallOpen;
  const customSize = parseSampleSize(customText);
  // On a small view a sample as big as the view is simply every row.
  const coversAll =
    small &&
    choice === CUSTOM &&
    Number.isInteger(customSize) &&
    customSize >= count &&
    !estimate?.population_is_lower_bound;
  // The server has the last word on a size it costed (the view may have
  // changed since it was counted).
  const serverProblem =
    population.sample.size === customSize
      ? population.sample.estimate?.sample_error
      : null;
  const customProblem =
    typedShown && !coversAll
      ? sampleSizeProblem(customSize, estimate, meta) ||
        (serverProblem
          ? { message: serverProblem.message, max: serverProblem.sample_size }
          : null)
      : null;
  // The fixed sizes' estimate, with a typed size costed by the server.
  const customEstimate = withSampleChoice(estimate, population.sample);
  const custom = {
    shown: typedShown,
    small,
    coversAll,
    text: customText,
    size: customSize,
    problem: customProblem,
    estimate: customEstimate,
    updating: population.sample.updating,
    max: maxSampleSize(estimate),
    focus: focusCustom,
    onText: (text) => {
      setCustomText(text);
      setPicked(CUSTOM);
      setLastSample(CUSTOM);
      setSizeNotice(null);
      setConfirming(false);
    },
    onOpen: () => {
      setSmallOpen(true);
      if (!customText)
        setCustomText(String(Math.max(1, Math.min(50, count - 1))));
      setPicked(CUSTOM);
      setLastSample(CUSTOM);
      setFocusCustom(true);
      setSizeNotice(null);
      setConfirming(false);
    },
    onClose: () => {
      setSmallOpen(false);
      setPicked(ALL);
      setConfirming(false);
    },
  };
  // A size picked for a bigger view is never sent once the view holds fewer
  // rows: the choice turns to every row (or the largest size that fits).
  const exactCount =
    estimate && !estimate.population_is_lower_bound
      ? estimate.population
      : null;
  const [seenCount, setSeenCount] = useState(null);
  const [sizeNotice, setSizeNotice] = useState(null);
  if (exactCount != null && exactCount !== seenCount) {
    setSeenCount(exactCount);
    const typedKept = picked === CUSTOM || lastSample === CUSTOM;
    const kept = typedKept
      ? customSize
      : typeof picked === "number"
        ? picked
        : null;
    if (kept > exactCount) {
      const fallback =
        choiceCost(estimate, null, filled)?.allowed || !sizes.length
          ? ALL
          : Math.max(...sizes);
      setPicked(fallback);
      setLastSample(fallback === ALL ? null : fallback);
      setSizeNotice(
        `This view now holds ${exactCount.toLocaleString()} ${
          exactCount === 1 ? meta.noun : meta.plural
        }, fewer than the sample of ${kept.toLocaleString()}, so ${
          fallback === ALL
            ? "Jev reads every one."
            : `Jev reads a sample of ${fallback.toLocaleString()}.`
        }`,
      );
    }
  }
  const sampleSize =
    choice === ALL || coversAll
      ? null
      : choice === CUSTOM
        ? customSize
        : choice;
  const shownSize =
    (choice === CUSTOM ? null : sampleSize) ??
    (sizes.includes(lastSample) ? lastSample : null) ??
    defaultChoice(estimate) ??
    sizes[0];
  const cost =
    choice === CUSTOM && !coversAll
      ? customProblem
        ? null
        : choiceCost(customEstimate, customSize, filled)
      : choiceCost(estimate, sampleSize, filled);
  // What the button asks about: users, for a user question, of whom it
  // reads up to five sessions each (the cost line says so). Their sessions
  // are only an upper bound, which the button must not claim.
  const asked = cost
    ? unit === "users"
      ? Math.round(cost.rows / (estimate?.sessions_per_user || 1))
      : cost.rows
    : 0;
  // A typed size is started once the server has costed it.
  const costing = choice === CUSTOM && !coversAll && population.sample.updating;
  // A confirm restates one scope's credits; a new date or filter retracts it.
  useEffect(() => {
    setConfirming(false);
  }, [scope]);
  // The server's confirm is for the sample and reads it was asked with:
  // another sample size or read retracts it too.
  useEffect(() => {
    onServerConfirmCancel?.();
  }, [sampleSize, reads, onServerConfirmCancel]);

  const addQuestion = (entry) =>
    setQuestions((prev) => {
      const draft = asDraft(entry);
      const key = draft.question.trim().toLowerCase();
      if (prev.some((q) => q.question.trim().toLowerCase() === key))
        return prev;
      const blank = prev.findIndex((question) => !question.question.trim());
      if (blank >= 0) return prev.map((q, i) => (i === blank ? draft : q));
      if (prev.length >= MAX_QUESTIONS) return prev;
      return [...prev, draft];
    });

  // Inside the hub, Ask looks disabled until a question has words, and a
  // press says what is missing rather than doing nothing. A Viewer's Ask
  // stays reachable by keyboard too, described by why it can't run.
  const noQuestion = !questions.some((question) => question.question.trim());
  const askDimmed = inHub && (noQuestion || !canRun);
  const viewerNoteId = useId();
  const questionsRef = useRef(null);
  const hubBlocked = () => {
    if (!canRun) {
      enqueueSnackbar(VIEWER_CANT_RUN, { variant: "info" });
      return true;
    }
    if (noQuestion) {
      enqueueSnackbar("Write a question first", { variant: "info" });
      questionsRef.current?.querySelector("textarea, input")?.focus();
      return true;
    }
    const fewLabels = questions.some(
      (question) =>
        question.question.trim() &&
        question.answerType === ANSWER_TYPES.CATEGORY &&
        cleanCategories(question.categories).length < 2,
    );
    if (fewLabels) {
      setTouched(true);
      enqueueSnackbar("A Categories question needs at least 2 labels", {
        variant: "info",
      });
      return true;
    }
    return false;
  };

  // `pick` starts another size than the one chosen ({size, cost}): the
  // confirm drawer's sample. True once the run is started.
  const ask = (confirmed = false, pick = null) => {
    if (inHub && hubBlocked()) return false;
    setTouched(true);
    const runSize = pick ? pick.size : sampleSize;
    const runCost = pick ? pick.cost : cost;
    if (errors.some(Boolean) || !count || !runCost?.allowed) return false;
    if (population.isUpdating || (!pick && costing)) return false;
    if (runCost.needsConfirm && !confirmed) {
      setConfirming(true);
      return false;
    }
    setConfirming(false);
    const handedOver = population.handedOver;
    onAsk({
      questions,
      reads,
      // What the shown count is for: the scope, once settled.
      filters: population.filters,
      search: population.search,
      ids: population.ids,
      // A topic is read by the server, in the scope's window.
      topic: population.topic || undefined,
      sampleSize: runSize,
      confirm: confirmed,
      handedOver,
      window: handedOver ? null : scope.window,
      datePreset: population.datePreset,
      label: population.label,
      rows: runCost.rows,
    });
    return true;
  };

  // A run the server held to read every row is sized by the server's count
  // at the start, which can be more than the estimate's: the drawer's
  // sample is drawn from, and costed for, the rows it would read.
  const recounted =
    inHub && serverConfirm && serverConfirm.args?.sampleSize == null
      ? Math.floor(
          Number(serverConfirm.rows ?? 0) / (estimate?.sessions_per_user || 1),
        )
      : 0;
  const sizing =
    estimate && recounted > count
      ? { ...estimate, population: recounted }
      : estimate;
  const sizingCount = Math.max(count, recounted);
  // The confirm drawer's way to a smaller run: the default sample, else the
  // largest offered, that starts without a confirm.
  const quickSizes = inHub
    ? sizes.filter((size) => {
        const sized = choiceCost(sizing, size, filled);
        return sized?.allowed && !sized.needsConfirm;
      })
    : [];
  // Where none does, the largest sample of the view's rows that does:
  // within the confirm size, the run's row limit and the credits left.
  // Rows handed over by id are read as they are.
  const fitSize =
    inHub &&
    !quickSizes.length &&
    sizing &&
    !population.handedOver &&
    !population.fallback
      ? Math.min(
          Math.floor(
            (sizing.confirm_rows ?? 0) / (sizing.sessions_per_user || 1),
          ),
          maxSampleSize(sizing),
          choiceCost(sizing, null, filled)?.fitsSize ?? Infinity,
          sizingCount - 1,
        )
      : 0;
  const fitCost = fitSize >= 1 ? choiceCost(sizing, fitSize, filled) : null;
  const fits = Boolean(fitCost?.allowed && !fitCost.needsConfirm);
  const quickSize = quickSizes.includes(defaultChoice(estimate))
    ? defaultChoice(estimate)
    : quickSizes.length
      ? Math.max(...quickSizes)
      : fits
        ? fitSize
        : null;
  const quickCost = quickSize ? choiceCost(sizing, quickSize, filled) : null;
  // The drawer's sample becomes the chosen size. A size the view doesn't
  // offer is kept as a typed one.
  const chooseQuickSize = () => {
    setSizeNotice(null);
    if (sizes.includes(quickSize)) {
      setPicked(quickSize);
      setLastSample(quickSize);
      return;
    }
    setCustomText(String(quickSize));
    setSmallOpen(true);
    setPicked(CUSTOM);
    setLastSample(CUSTOM);
  };
  // A run the server held back starts the sample from the drawer; the size
  // changes only once it starts, so a sample held back too leaves the drawer
  // as it was.
  const askSample = () => {
    if (!ask(false, { size: quickSize, cost: quickCost })) return;
    onServerConfirmCancel?.();
    chooseQuickSize();
  };
  // Before a start, as the design does: the drawer closes on the sample
  // chosen instead, and Ask starts it.
  const switchToSample = () => {
    setConfirming(false);
    chooseQuickSize();
    enqueueSnackbar(
      `Switched to a random sample of ${quickSize.toLocaleString()}.`,
      { variant: "info" },
    );
  };

  // The confirm's words: the rows read (a user question reads sessions).
  const rowWords = cost
    ? `${cost.rows.toLocaleString()} ${unit === "users" ? "sessions" : meta.plural}`
    : "";
  const questionWords = `${filled} question${filled === 1 ? "" : "s"}`;
  const nothingInView =
    !population.isLoading &&
    !population.isError &&
    !population.isUpdating &&
    Boolean(estimate) &&
    !count;
  // In the hub, a count of 0 (not a first count still loading, a failed one
  // or one still climbing) has nothing to read: Ask names no count or time,
  // and the size choices keep no place. It stays so while a new date or
  // filter is counted again, so the place doesn't open and shut on each
  // edit; it opens once, if the new count finds rows.
  const nothingToRead =
    inHub &&
    Boolean(estimate) &&
    !count &&
    !population.isLoading &&
    !population.isError &&
    !population.counting;
  // The hub's Ask tooltip: what it reads, costs and takes, and what it saves.
  const askTip = canRun
    ? [
        // The size cards' words: a user question's sessions are a bound.
        nothingToRead
          ? `No ${meta.plural} to read`
          : costLine(cost, unit, estimate),
        "Saved as a reusable Jev evaluator",
        managedMode
          ? "Billed to your Future AGI credits"
          : "TypeSafe bills its tokens to your own key",
      ].filter(Boolean)
    : [VIEWER_CANT_RUN];
  // The drawer's words, as the design words them: "That is about 6,000
  // credits and takes about 40 min.", without credits where answers aren't
  // billed.
  const askedNoun = asked === 1 ? meta.noun : meta.plural;
  const spendWords = (some) =>
    some.credits != null
      ? `That is ${creditWords(some.credits)} and takes ${durationWords(some.seconds)}.`
      : `It takes ${durationWords(some.seconds)}.`;
  const eachQuestion =
    filled > 1 ? ` for each of your ${filled} questions` : "";

  // The examples stay put once a question has text, so the Ask button below
  // doesn't move; one already asked, or with no room left, is disabled.
  const askedKeys = new Set(
    questions.map((question) => question.question.trim().toLowerCase()),
  );
  const roomForExample =
    questions.length < MAX_QUESTIONS ||
    questions.some((question) => !question.question.trim());
  const recent = (saved.items || []).slice(0, 6);
  // Where a hand-off in the hub came from, with its way back.
  const cameFrom = inHub ? handoffBack(seed) : null;
  // A topic's scope keeps its topic, and its name, through a new date.
  const changeScope = (next) =>
    onScopeChange(
      scope?.topic ? { ...next, topic: scope.topic, label: scope.label } : next,
    );

  const scopeCard = (
    <ScopeCard
      projectId={projectId}
      unit={unit}
      scope={scope}
      from={seed?.label}
      startedFrom={
        seed ? seed.source || `the ${sourceViewTitle(unit)} view` : undefined
      }
      population={population}
      onScopeChange={changeScope}
      notice={scopeNotice}
      onUseView={onUseView}
      choice={choice}
      sizes={sizes}
      shownSize={shownSize}
      custom={custom}
      sizeNotice={sizeNotice}
      onChoose={(next) => {
        setSizeNotice(null);
        setPicked(next);
        if (next !== ALL) setLastSample(next);
        // Custom… starts from the size shown, ready to edit.
        if (next === CUSTOM && !customText)
          setCustomText(String(shownSize ?? 1));
        setFocusCustom(next === CUSTOM);
        setConfirming(false);
      }}
      questions={filled}
      empty={nothingToRead}
      embedded={inHub}
      countPresets={inHub}
      projectName={inHub ? projectDetail?.name : undefined}
    />
  );

  // A confirm takes Ask Jev's place: focus moves to its Back, and back to
  // Ask Jev from Back, rather than being dropped with the button pressed.
  // Back, not Start: a second Enter, or a held one, must not spend the run.
  // In the hub the confirm is a drawer over the page, and Ask Jev stays.
  const inlineConfirm = !inHub && Boolean(confirming && cost);
  const inlineServerConfirm = !inHub && Boolean(serverConfirm);
  const confirmShown = inlineConfirm || inlineServerConfirm;
  // The server's count at the start is confirmed in the hub's drawer too:
  // its rows and credits, started as the held request; a sample is offered
  // only when it reads less.
  const held = inHub ? serverConfirm : null;
  const heldSize = held?.args?.sampleSize ?? null;
  const heldRows = Number(held?.rows ?? 0).toLocaleString();
  const heldNoun =
    unit === "users"
      ? "sessions"
      : Number(held?.rows) === 1
        ? meta.noun
        : meta.plural;
  const heldWhat =
    unit === "users" ? "up to " : heldSize == null ? "all " : "a sample of ";
  // Only a sample big enough to give the same shares within a few points is
  // offered: a sample of 3 (a tiny confirm size) is not.
  const drawerSample = Boolean(
    quickCost &&
      quickSize >= MIN_DRAWER_SAMPLE &&
      (!held || heldSize == null || quickSize < heldSize),
  );
  // Before a start the design switches to the sample; a run the server held
  // back starts it from the drawer.
  const sampleFromDrawer = held ? askSample : switchToSample;
  const drawer = held
    ? {
        open: true,
        title: `Read ${heldWhat}${heldRows} ${heldNoun}?`,
        // A user question's sessions are only the most it can read.
        reads: `Reads ${unit === "users" ? "up to " : heldSize == null ? "every one of the " : ""}${heldRows} ${heldNoun}${eachQuestion}.${held.credits != null ? ` That is ${creditWords(held.credits)}.` : ""}`,
        startLabel:
          unit === "users"
            ? "Start"
            : heldSize == null
              ? `Read all ${heldRows}`
              : `Read ${heldRows}`,
        onBack: () => onServerConfirmCancel?.(),
        onStart: () => onServerConfirm?.(),
      }
    : {
        open: Boolean(confirming && cost),
        title:
          sampleSize == null
            ? `Read all ${asked.toLocaleString()} ${askedNoun}?`
            : `Read a sample of ${asked.toLocaleString()} ${askedNoun}?`,
        reads: cost
          ? `Reads ${sampleSize == null ? "every one of the " : ""}${rowWords}${eachQuestion}. ${spendWords(cost)}`
          : "",
        startLabel:
          sampleSize == null
            ? `Read all ${asked.toLocaleString()}`
            : `Read ${asked.toLocaleString()}`,
        onBack: () => setConfirming(false),
        onStart: () => ask(true),
      };
  const confirmWasShown = useRef(confirmShown);
  const askRef = useRef(null);
  const backRef = useRef(null);
  useEffect(() => {
    if (confirmShown === confirmWasShown.current) return;
    confirmWasShown.current = confirmShown;
    const active = document.activeElement;
    if (active && active !== document.body) return;
    (confirmShown ? backRef : askRef).current?.focus();
  }, [confirmShown]);

  const editors = questions.map((value, index) => (
    <QuestionEditor
      key={index}
      index={index}
      value={value}
      autoFocus={index === questions.length - 1}
      // In the hub, as the design: an example for the first question, and
      // the others are more questions about the same rows.
      placeholder={
        inHub && index > 0
          ? `Another question about the same ${meta.plural}`
          : inHub && examples[0]?.question
            ? `For example: ${examples[0].question}`
            : examples[0]?.question
      }
      error={touched ? errors[index] : null}
      onChange={(next) =>
        setQuestions((prev) => prev.map((q, i) => (i === index ? next : q)))
      }
      // The hub's first question stays; the ones added after it can go.
      onRemove={
        questions.length > 1 && (!inHub || index > 0)
          ? () => setQuestions((prev) => prev.filter((_, i) => i !== index))
          : undefined
      }
      // In the hub each question is a part of the one panel, its answer
      // type labelled; a lone question is just "Question". Its labels are
      // chips, and Categories starts from the project's latest category
      // question's labels, else the examples'.
      bare={inHub}
      answerLabel={inHub ? "Answer as" : undefined}
      label={inHub && questions.length === 1 ? "Question" : undefined}
      chips={inHub}
      presetLabels={inHub ? presetLabels : undefined}
      noun={meta.noun}
    />
  ));
  // The button's words. In the hub it is "Ask": what it reads and costs is
  // its tooltip's first line. On Observe it names the rows it reads.
  const askedSample = sampleSize ? "a sample of " : "";
  let askLabel = "Ask Jev";
  if (starting) askLabel = "Starting…";
  else if (population.isLoading || population.isUpdating)
    askLabel = `Counting the ${meta.plural}…`;
  else if (inHub) askLabel = "Ask";
  else if (cost)
    askLabel = `Ask Jev about ${askedSample}${asked.toLocaleString()} ${askedNoun}`;
  const addOne = () => setQuestions((prev) => [...prev, emptyDraft()]);
  const fullOfQuestions = questions.length >= MAX_QUESTIONS;
  const readsTitle = (value) => readWords(value).label;
  const readsMenu = readChoices.map((value) => (
    <MenuItem key={value} value={value} sx={{ display: "block" }}>
      <Typography variant="body2">{readWords(value).label}</Typography>
      <Typography
        variant="caption"
        color="text.secondary"
        component="p"
        sx={{ whiteSpace: "normal" }}
      >
        {readWords(value).hint}
      </Typography>
    </MenuItem>
  ));

  const title = (
    <Typography
      variant="m1"
      component={inHub ? "h2" : "h1"}
      sx={{ fontWeight: 600 }}
    >
      {inHub ? "Ask about these" : "Ask Jev about these"} {meta.plural}
    </Typography>
  );

  // Inside the hub, one panel holds what the question reads, the
  // questions and what Jev reads of each, with Ask under it.
  const hubPanel = inHub && (
    <Section variant="panel" sx={{ p: 2 }} data-testid="ask-composer-panel">
      {!phone && scopeCard}
      {!phone && <Divider sx={{ my: 2 }} />}
      <Stack spacing={2.5} ref={questionsRef}>
        {editors}
      </Stack>
      <CustomTooltip
        show
        placement="right"
        title={`Up to ${MAX_QUESTIONS} in one pass`}
      >
        <Box component="span" sx={{ display: "inline-flex", mt: 1.5 }}>
          <Button
            size="small"
            variant="text"
            startIcon={<Iconify icon="solar:add-linear" width={14} />}
            disabled={fullOfQuestions}
            onClick={addOne}
          >
            Add another question
          </Button>
        </Box>
      </CustomTooltip>
      {/* On a phone the count comes after the questions (see below). */}
      {phone && <Divider sx={{ my: 2 }} />}
      {phone && scopeCard}
      <Divider sx={{ my: 2 }} />
      <TextField
        select
        fullWidth
        size="small"
        // The design's tip on the label: what Jev looks at in each unit.
        label={
          <CustomTooltip
            show
            describeChild
            placement="top"
            title={`What the AI reviewer (Jev) looks at in each ${meta.noun}`}
          >
            <span>Reads</span>
          </CustomTooltip>
        }
        InputLabelProps={{ sx: { pointerEvents: "auto" } }}
        value={reads}
        onChange={(event) => setReads(event.target.value)}
        SelectProps={{
          // What it reads stays a hover away, as each option says it.
          renderValue: (value) => (
            <CustomTooltip
              show
              describeChild
              placement="top"
              title={readWords(value).hint}
            >
              <span>{readsTitle(value)}</span>
            </CustomTooltip>
          ),
        }}
      >
        {readsMenu}
      </TextField>
    </Section>
  );

  return (
    // Gaps rather than margins, so the action row's auto top margin can
    // hold it at the bottom of the pane.
    <Stack spacing={3} useFlexGap sx={{ maxWidth: 880, flexGrow: 1 }}>
      <Box>
        {inHub ? (
          <Stack direction="row" spacing={0.75} alignItems="center">
            {title}
            <HubInfo
              name="About Ask"
              tip={`Scores each ${meta.noun} with your question. Jev, Future AGI's AI reviewer, answers it for a sample or every one; first answers land in seconds. To find the reasons behind a number, use the Insights tab.`}
            />
          </Stack>
        ) : (
          title
        )}
        {!inHub && (
          <Typography variant="body2" color="text.secondary" sx={{ mt: 0.5 }}>
            Jev answers your question for each {meta.noun} it reads, a sample of
            the view or every one. The first answers come in seconds and land on
            a timeline as they arrive.
          </Typography>
        )}
      </Box>

      {cameFrom && (
        <Alert
          severity="info"
          icon={<Iconify icon="solar:widget-4-linear" width={14} />}
          action={
            <Button
              size="small"
              color="inherit"
              component={RouterLink}
              to={cameFrom.href}
            >
              {cameFrom.label || "Back"}
            </Button>
          }
        >
          <Stack direction="row" spacing={0.75} alignItems="center">
            <span>{cameFrom.from}</span>
            {WRITTEN_FROM[seed?.writtenFrom] && (
              <HubInfo
                tip={WRITTEN_FROM[seed.writtenFrom]}
                name="How the question was written"
              />
            )}
          </Stack>
        </Alert>
      )}

      {!jev.isLoading && !jev.available && (
        <Alert
          severity="info"
          action={
            jev.settingsPath && (
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                component={RouterLink}
                to={jev.settingsPath}
              >
                Open AI Providers
              </Button>
            )
          }
        >
          {jev.reason}
        </Alert>
      )}

      {hubPanel}

      {!inHub && !phone && scopeCard}

      {!inHub && (
        <Stack spacing={1.25} ref={questionsRef}>
          {editors}
          <Stack direction="row" alignItems="center" spacing={1}>
            <Button
              size="small"
              variant="outlined"
              startIcon={<Iconify icon="solar:add-linear" width={14} />}
              disabled={fullOfQuestions}
              onClick={addOne}
            >
              Add another question
            </Button>
            <Typography variant="caption" color="text.secondary">
              Up to {MAX_QUESTIONS} in one pass
            </Typography>
          </Stack>
        </Stack>
      )}

      {!inHub && (
        <Box>
          <Typography
            variant="s3"
            color="text.secondary"
            component="h2"
            fontWeight="fontWeightMedium"
            sx={{ display: "block", mb: 0.75 }}
          >
            Try one
          </Typography>
          <Stack direction="row" gap={0.75} flexWrap="wrap">
            {examples.map((example) => (
              <Chip
                key={example.question}
                size="small"
                variant="outlined"
                label={example.question}
                title={example.question}
                disabled={
                  askedKeys.has(example.question.trim().toLowerCase()) ||
                  !roomForExample
                }
                onClick={() => addQuestion(example)}
                sx={{ maxWidth: "100%" }}
              />
            ))}
          </Stack>
        </Box>
      )}

      {!inHub && recent.length > 0 && (
        <Box>
          <Typography
            variant="s3"
            color="text.secondary"
            component="h2"
            fontWeight="fontWeightMedium"
            sx={{ display: "block", mb: 0.75 }}
          >
            Recent questions
          </Typography>
          <Stack direction="row" gap={0.75} flexWrap="wrap">
            {recent.map((item) => (
              <Chip
                key={item.configId}
                size="small"
                variant="outlined"
                icon={<Iconify icon="solar:history-linear" width={13} />}
                label={item.question}
                title={item.question}
                onClick={() => {
                  addQuestion({
                    question: item.question,
                    answerType: item.answerType,
                    categories: item.labels,
                    definitions: item.definitions,
                  });
                  if (readChoices.includes(item.reads)) setReads(item.reads);
                }}
                sx={{ maxWidth: "100%" }}
              />
            ))}
          </Stack>
        </Box>
      )}

      {/* On a phone the count comes after the questions, in the page's
          order too (not only drawn there), so a count that lands, fails or
          wraps never moves the box being typed in, and Tab and screen
          readers meet things in the order they are seen. */}
      {!inHub && phone && scopeCard}

      {!inHub && (
        <Box sx={{ maxWidth: 432 }}>
          <TextField
            select
            fullWidth
            size="small"
            label="Jev reads"
            value={reads}
            onChange={(event) => setReads(event.target.value)}
            helperText={readWords(reads).hint}
            SelectProps={{ renderValue: readsTitle }}
          >
            {readsMenu}
          </TextField>
        </Box>
      )}

      {/* On Observe, pinned to the bottom of the page while the questions
          above grow (another example, a category question's definitions),
          so Ask Jev and its confirmations stay where they were. In the hub
          it sits under the composer's panel. */}
      <Stack
        spacing={1.5}
        data-testid="ask-actions"
        sx={
          inHub
            ? { py: 0.5 }
            : {
                mt: "auto",
                position: "sticky",
                bottom: 0,
                zIndex: 1,
                bgcolor: "background.paper",
                borderTop: 1,
                borderColor: "divider",
                py: 1.5,
              }
        }
      >
        {error && <Alert severity="error">{error}</Alert>}
        {nothingInView && (
          <Alert severity="info">
            {population.handedOver
              ? `None of the ${meta.plural} handed over can be read.`
              : population.topic
                ? `Topics put no ${meta.plural} in ${population.topic.name || "this topic"} in this date range. Widen the date range.`
                : `No ${meta.plural} match this date range and these filters. Widen the date range or remove a filter.`}
          </Alert>
        )}

        {inHub && (
          <ConfirmDrawer
            {...drawer}
            cap={estimate?.confirm_rows}
            sample={
              drawerSample
                ? `A random sample of ${quickSize.toLocaleString()} gives the same shares within a few points${quickCost.credits != null ? ` for ${creditWords(quickCost.credits)}` : ""}.`
                : null
            }
            sampleSize={drawerSample ? quickSize : undefined}
            billed={billed}
            starting={starting}
            onSample={drawerSample ? sampleFromDrawer : null}
          />
        )}

        {inlineConfirm && (
          <Alert
            severity="warning"
            icon={<Iconify icon="solar:wallet-money-linear" width={18} />}
            action={
              <Stack direction="row" spacing={1}>
                <Button
                  size="small"
                  variant="outlined"
                  color="inherit"
                  ref={backRef}
                  onClick={() => setConfirming(false)}
                >
                  Back
                </Button>
                <Button
                  size="small"
                  variant="contained"
                  color="primary"
                  disabled={starting}
                  onClick={() => ask(true)}
                >
                  Start
                </Button>
              </Stack>
            }
          >
            {cost.credits != null
              ? `Read ${rowWords}? That is ${creditWords(cost.credits)} for ${questionWords}, and takes ${durationWords(cost.seconds)}.`
              : `Read ${rowWords} for ${questionWords}? It takes ${durationWords(cost.seconds)}.`}{" "}
            You can pause or stop it while it runs.
          </Alert>
        )}

        {inlineServerConfirm && (
          <Alert
            severity="warning"
            icon={<Iconify icon="solar:wallet-money-linear" width={18} />}
            action={
              <Stack direction="row" spacing={1}>
                <Button
                  size="small"
                  variant="outlined"
                  color="inherit"
                  ref={backRef}
                  onClick={onServerConfirmCancel}
                >
                  Back
                </Button>
                <Button
                  size="small"
                  variant="contained"
                  color="primary"
                  disabled={starting}
                  onClick={onServerConfirm}
                >
                  Start
                </Button>
              </Stack>
            }
          >
            {/* The server's count, which can be more than the estimate here;
              a user question's sessions are the most it can read. */}
            {serverConfirm.credits != null
              ? `This reads ${unit === "users" ? "up to " : ""}${Number(serverConfirm.rows).toLocaleString()} ${unit === "users" ? "sessions" : meta.plural}: ${creditWords(serverConfirm.credits)}.`
              : `This reads ${unit === "users" ? "up to " : ""}${Number(serverConfirm.rows).toLocaleString()} ${unit === "users" ? "sessions" : meta.plural}.`}{" "}
            Start it?
          </Alert>
        )}

        <Box>
          {!confirmShown && (
            <HubAskTip inHub={inHub} lines={askTip}>
              <Button
                ref={askRef}
                size="small"
                variant="contained"
                color="primary"
                disabled={
                  (!canRun && !inHub) ||
                  !jev.available ||
                  jev.isLoading ||
                  starting ||
                  population.isLoading ||
                  population.isUpdating ||
                  costing ||
                  nothingInView ||
                  !cost?.allowed
                }
                aria-disabled={askDimmed || undefined}
                aria-describedby={inHub && !canRun ? viewerNoteId : undefined}
                onClick={() => ask(false)}
                sx={{
                  "&:focus-visible": {
                    outline: "2px solid",
                    outlineColor: "border.focus",
                    outlineOffset: 2,
                  },
                  // Pressable while dimmed, so a press can say what's missing.
                  ...(askDimmed && { opacity: 0.5 }),
                }}
                startIcon={
                  starting ? (
                    <CircularProgress size={16} color="inherit" />
                  ) : (
                    <Iconify icon="solar:magic-stick-3-linear" width={16} />
                  )
                }
              >
                {askLabel}
              </Button>
            </HubAskTip>
          )}
          {!inHub && (
            <Typography
              variant="caption"
              color="text.secondary"
              component="p"
              sx={{ mt: 1, maxWidth: 640 }}
            >
              {canRun ? (
                <>
                  Each question is saved as a Jev evaluator you can reuse or
                  edit.
                  {managedMode
                    ? billed
                      ? " Every answer is billed as one eval run plus model usage from your Future AGI credits."
                      : " Model usage is billed to your Future AGI credits."
                    : `${billed ? " Every answer is billed as one eval run;" : ""} TypeSafe bills its tokens to your own key.`}
                </>
              ) : (
                VIEWER_CANT_RUN
              )}
            </Typography>
          )}
          {inHub && !canRun && (
            <Box component="span" id={viewerNoteId} sx={visuallyHidden}>
              {VIEWER_CANT_RUN}
            </Box>
          )}
        </Box>
      </Stack>
    </Stack>
  );
}

AskComposer.propTypes = {
  projectId: PropTypes.string.isRequired,
  unit: PropTypes.oneOf(["traces", "spans", "sessions", "users"]).isRequired,
  seed: PropTypes.object,
  // Question drafts typed for another unit, to start from.
  initialQuestions: PropTypes.array,
  onQuestionsChange: PropTypes.func,
  // What the question reads (see observeScope), and its edits.
  scope: PropTypes.object.isRequired,
  onScopeChange: PropTypes.func.isRequired,
  // Why the scope changed on its own (filters a new unit can't use).
  scopeNotice: PropTypes.node,
  // Switch a selection handed over to the view's filters.
  onUseView: PropTypes.func,
  starting: PropTypes.bool,
  error: PropTypes.node,
  // The server's count at a start it held back, and that request's args.
  serverConfirm: PropTypes.shape({
    args: PropTypes.object,
    rows: PropTypes.number,
    credits: PropTypes.number,
  }),
  onServerConfirm: PropTypes.func,
  // Called again on every new sample size or read: keep it stable.
  onServerConfirmCancel: PropTypes.func,
  onAsk: PropTypes.func.isRequired,
};
