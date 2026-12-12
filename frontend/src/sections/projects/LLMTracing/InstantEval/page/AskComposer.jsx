import PageHeader from "src/components/page-header";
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
import { paths } from "src/routes/paths";
import { useGetProjectDetails } from "src/api/project/project-detail";
import { useInsightsHub } from "src/sections/insights-hub/hubContext";
import SideDrawer from "src/sections/simulate/environments/components/SideDrawer";
import { PROJECT_SOURCE } from "src/utils/constants";
import QuestionEditor from "../QuestionEditor";
import {
  ANSWER_TYPES,
  MAX_QUESTIONS,
  PROJECT_KINDS,
  cleanCategories,
  readOption,
  readsFor,
  validateInstantEval,
} from "../instantEvalPayloads";
import ScopeFilterBar from "src/sections/projects/ScopeFilterBar";
import { WhyAskChip } from "src/sections/insights-hub/why/WhyAskEntry";
import {
  VIEWER_CANT_RUN,
  useCanStartRuns,
} from "src/sections/projects/runPermission";
import {
  defaultReads,
  draftsFromQuestions,
  emptyDraft,
  formatCount,
  unitMeta,
} from "../instantEvalUnits";
import { useInstantEvals } from "../useInstantEval";
import { useJevAvailability } from "../useJevAvailability";
import { EXAMPLES, presetLabels } from "./askExamples";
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
import { creditAmount, creditWords, durationWords } from "./askFilter";
import { sourceViewTitle } from "./askLinks";
import { scopeWords } from "./askFormat";
import { seedSplit, splitWords } from "./askScope";
import { isWhySeed } from "src/sections/projects/observeHandoff";
import FromExplanation from "src/sections/insights-hub/why/FromExplanation";
import { useWhyExplainerFlag } from "src/sections/insights-hub/why/whyExplainerFlag";

const asDraft = (entry) => draftsFromQuestions([entry])[0];

const ALL = "all";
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
}) {
  const { inHub } = useInsightsHub();
  // The note sits outside the radio, at full opacity: it can say why the
  // choice can't run (in full contrast) and hold the way forward (a smaller
  // sample, billing), which stays usable when the choice is not. `aside` is
  // a way forward too, so it sits outside the radio, in the card's corner.
  return (
    <Section
      variant={inHub ? "plain" : "panel"}
      sx={{
        position: "relative",
        // Stacked, a card keeps its own height (the cell can be two cards
        // tall) and narrows with the composer; side by side, the two share
        // the row and each keeps room for its cost line.
        flex: "none",
        [CHOICES_SIDE_BY_SIDE]: { flex: 1, minWidth: CHOICE_CARD_MIN_WIDTH },
        p: 1.5,
        borderColor: selected ? "border.selected" : "divider",
        ...(inHub && {
          flex: "none",
          minWidth: 0,
          py: 1.5,
          px: 0,
          borderTop: 1,
          borderColor: "divider",
          [CHOICES_SIDE_BY_SIDE]: { flex: "none", minWidth: 0 },
        }),
      }}
    >
      <Box
        role="radio"
        aria-checked={selected}
        aria-disabled={disabled || undefined}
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
          ...(inHub && {
            display: "flex",
            flexWrap: "wrap",
            alignItems: "center",
            columnGap: 1.5,
            rowGap: 0.5,
            justifyContent: "space-between",
          }),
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
          useFlexGap
          flexWrap="wrap"
          sx={{ pr: !inHub && aside ? 16 : 0, minWidth: 0 }}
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
            variant="body2"
            component="div"
            fontWeight={600}
            sx={{ flex: 1 }}
          >
            {title}
          </Typography>
          {children}
        </Stack>
        <Typography
          variant="caption"
          color="text.secondary"
          component="p"
          sx={{
            mt: inHub ? 0 : 0.5,
            pl: inHub ? 0 : 3.25,
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {detail}
        </Typography>
      </Box>
      {aside && (
        <Box
          sx={
            inHub
              ? { pt: 0.5, pl: 3.25 }
              : { position: "absolute", top: 12, right: 12 }
          }
        >
          {aside}
        </Box>
      )}
      {note && (
        <Typography
          variant="caption"
          color={noteIsReason ? "text.primary" : "text.secondary"}
          component="p"
          sx={{ mt: noteIsReason ? 0.5 : 0, pl: 3 }}
        >
          {note}
        </Typography>
      )}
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
};

// "Reads 1,000 sessions · about 60 credits · about 4 min"; without credits
// where answers aren't billed.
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

// "This run needs about 6,000 credits; you have 1,200 left this month.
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
  const some = left >= 0.05;
  return (
    <>
      This run needs {creditWords(cost.credits)};{" "}
      {budget
        ? `your budget limit allows ${some ? creditAmount(left) : "no"} more`
        : `you have ${some ? creditAmount(left) : "none"} left`}{" "}
      this month.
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
function SampleSizeBox({ custom, plural }) {
  return (
    <Stack
      component="span"
      direction="row"
      spacing={0.75}
      alignItems="center"
      useFlexGap
      flexWrap="wrap"
    >
      <span>A sample of</span>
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
  back,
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
  countPresets,
}) {
  const { inHub } = useInsightsHub();
  const meta = unitMeta(unit);
  const fixed = population.handedOver;
  const words = fixed ? scopeWords(from) : "";
  const { estimate } = population;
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
  const headline = fixed
    ? `${formatCount(count)} selected ${noun}${words ? ` from ${words}` : ""}`
    : population.fallback
      ? `${counted}, the newest in the ${sourceViewTitle(unit)} view`
      : `${counted} in the ${sourceViewTitle(unit)} view`;
  // In the Insights hub, where a handed-over question came from, with the
  // way back, in place of the caption.
  const backLine = back ? (
    <>
      {back.from}{" "}
      <Link component={RouterLink} to={back.href}>
        {back.label}
      </Link>
    </>
  ) : null;
  return (
    <Section variant={inHub ? "plain" : "panel"} sx={{ p: inHub ? 0 : 2 }}>
      <Stack direction="row" spacing={1.5} alignItems="flex-start">
        <Iconify
          icon="solar:eye-scan-linear"
          width={20}
          sx={{ color: "text.secondary", mt: 0.25, flexShrink: 0 }}
        />
        <Box sx={{ flex: 1, minWidth: 0 }}>
          {population.isLoading ? (
            <Skeleton variant="text" width="min(100%, 300px)" height={18} />
          ) : population.isError ? (
            <Typography variant="body2" color="status.danger.fg">
              The {meta.plural} in that view couldn&apos;t be counted.{" "}
              <Link
                component="button"
                type="button"
                onClick={() => population.refetch()}
              >
                Retry
              </Link>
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
              {(population.isUpdating || population.counting) && (
                <CircularProgress
                  size={12}
                  thickness={5}
                  aria-label={`Counting the ${meta.plural}`}
                />
              )}
            </Stack>
          )}
          <Typography variant="caption" color="text.secondary" component="p">
            {population.tooMany
              ? `Only the first ${MAX_HANDOVER.toLocaleString()} rows handed over are read.`
              : population.fallback
                ? `The server can't count these filters, so Jev reads the newest ${count.toLocaleString()} the view shows.`
                : population.counting
                  ? `Still counting the ${meta.plural} these filters match; you can start now.`
                  : back
                    ? backLine
                    : fixed
                      ? "Exactly the rows handed over."
                      : inHub && !startedFrom
                        ? null
                        : `Counted with the date range and filters above${
                            startedFrom ? `, started from ${startedFrom}` : ""
                          }.`}
            {fixed && onUseView && (
              <>
                {" "}
                <Link component="button" type="button" onClick={onUseView}>
                  Use the view&apos;s filters instead
                </Link>
              </>
            )}
          </Typography>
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
          so the question box and suggestions below never jump. */}
      <Box
        data-testid="scope-choices"
        sx={{
          display: "grid",
          mt: 1.75,
          containerType: "inline-size",
          "& > *": { gridArea: "1 / 1" },
        }}
      >
        {!inHub && (
          <Stack
            spacing={CHOICE_GAP}
            useFlexGap
            aria-hidden
            data-testid="scope-choices-reserve"
            sx={{ ...choiceRowSx, visibility: "hidden" }}
          >
            <ChoiceCard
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
                SelectProps={{
                  displayEmpty: true,
                  renderValue: () => "\u00a0",
                }}
                sx={{ minWidth: 64, "& .MuiInput-input": { typography: "s1" } }}
              />
            </ChoiceCard>
            <ChoiceCard
              selected={false}
              onSelect={noop}
              title={"\u00a0"}
              detail={RESERVE_ALL_DETAIL}
              note={RESERVE_ALL_NOTE}
            />
          </Stack>
        )}
        {!(estimate && count > 0) && (
          <Stack
            spacing={CHOICE_GAP}
            useFlexGap
            sx={choiceRowSx}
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
                  sx={{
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
                  }}
                />
              ))}
          </Stack>
        )}
        {estimate && count > 0 && (
          <Stack
            spacing={inHub ? 0 : CHOICE_GAP}
            useFlexGap
            sx={inHub ? { flexDirection: "column" } : choiceRowSx}
            role="radiogroup"
            aria-label="How many to read"
          >
            {sizes.length > 0 && (
              <ChoiceCard
                selected={sampled}
                onSelect={() => onChoose(typed ? CUSTOM : shownSize)}
                title={
                  typed ? (
                    <SampleSizeBox custom={custom} plural={meta.plural} />
                  ) : (
                    <>
                      {inHub ? "A random sample of " : "A sample of "}
                      <Box
                        component="span"
                        sx={{ fontVariantNumeric: "tabular-nums" }}
                      >
                        {shownSize.toLocaleString()}
                      </Box>
                    </>
                  )
                }
                detail={
                  sampleCost
                    ? inHub
                      ? costLine(
                          sampleCost,
                          unit,
                          typed ? custom.estimate : estimate,
                        )
                      : `${costLine(sampleCost, unit, typed ? custom.estimate : estimate)}. Picked at random; the same rows each time.`
                    : null
                }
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
            <ChoiceCard
              selected={!sampled}
              onSelect={() => onChoose(ALL)}
              disabled={!allCost?.allowed}
              title={`${sizes.length ? "All " : "Every one of the "}${count.toLocaleString()}`}
              detail={costLine(allCost, unit, estimate)}
              noteIsReason={!allCost?.allowed}
              note={
                allCost?.creditLimited && noteHere(allCost, !sampled) ? (
                  <CreditNote
                    cost={allCost}
                    estimate={estimate}
                    unit={unit}
                    onChoose={onChoose}
                  />
                ) : allCost?.creditLimited ? null : !allCost?.allowed ? (
                  `Over the ${estimate.max_rows.toLocaleString()}-row limit for one run. Read a sample, or narrow the filters.`
                ) : allCost.needsConfirm ? (
                  allCost.credits != null ? (
                    "You confirm the credits before it starts."
                  ) : (
                    "You confirm before it starts."
                  )
                ) : null
              }
              aside={
                count > 1 && custom.small && !custom.shown ? (
                  // On a view too small for the fixed sizes, the way to a
                  // typed sample sits in the card, so it adds no row once
                  // counted.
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
          </Stack>
        )}
      </Box>
      {estimate && count > 1 && custom.small && custom.shown && (
        <Box sx={{ mt: 1.25, pl: 0.5 }}>
          <Stack
            direction="row"
            spacing={1.5}
            alignItems="center"
            flexWrap="wrap"
            useFlexGap
          >
            <Typography variant="body2" component="div" fontWeight={600}>
              <SampleSizeBox custom={custom} plural={meta.plural} />
            </Typography>
            <Link
              component="button"
              type="button"
              variant="caption"
              onClick={custom.onClose}
            >
              Read every one instead
            </Link>
          </Stack>
          <Typography
            variant="caption"
            color={custom.problem ? "text.primary" : "text.secondary"}
            component="p"
            sx={{ mt: 0.5, fontVariantNumeric: "tabular-nums" }}
          >
            {custom.problem ? (
              <SizeProblem problem={custom.problem} onUse={custom.onText} />
            ) : custom.coversAll ? (
              `That is every one of the ${count.toLocaleString()}, so Jev reads every one.`
            ) : sampleCost ? (
              `${costLine(sampleCost, unit, custom.estimate)}. Picked at random; the same rows each time.`
            ) : null}
          </Typography>
          {sampled && sampleCost?.creditLimited && (
            <Typography
              variant="caption"
              color="text.primary"
              component="p"
              sx={{ mt: 0.5 }}
            >
              <CreditNote
                cost={sampleCost}
                estimate={estimate}
                unit={unit}
                onChoose={(size) => custom.onText(String(size))}
              />
            </Typography>
          )}
        </Box>
      )}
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
  // The hand-over's way back, in the Insights hub (observeHandoff.handoffBack).
  back: PropTypes.shape({
    label: PropTypes.string.isRequired,
    href: PropTypes.string.isRequired,
    from: PropTypes.string,
  }),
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
  // Show each date preset's count in the date menu.
  countPresets: PropTypes.bool,
};

// A run past the confirm size, in a side drawer: what it costs, what a
// sample would, and either one started from here. No button takes focus on
// opening, so a held Enter can't spend the run.
function ConfirmDrawer({
  open,
  title,
  cost,
  sample,
  startLabel,
  starting,
  onBack,
  onSample,
  onStart,
}) {
  const titleId = useId();
  return (
    // Its close button sits in the header, inside the dialog it names.
    <SideDrawer open={open} onClose={onBack} width={480} hideClose>
      <Stack
        role="dialog"
        aria-labelledby={titleId}
        sx={{ height: "100%" }}
        data-testid="ask-confirm-drawer"
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1.5,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Typography
            id={titleId}
            variant="m1"
            component="h2"
            sx={{ flex: 1, fontVariantNumeric: "tabular-nums" }}
          >
            {title}
          </Typography>
          <IconButton aria-label="Close" size="small" onClick={onBack}>
            <Iconify icon="solar:close-linear" width={18} />
          </IconButton>
        </Stack>
        <Stack
          spacing={0.5}
          sx={{ flex: 1, px: 2.5, py: 2, fontVariantNumeric: "tabular-nums" }}
        >
          <Typography variant="body2">{cost}</Typography>
          <Typography variant="body2" color="text.secondary">
            {sample ? `${sample}. ` : ""}You can pause or stop it while it runs.
          </Typography>
        </Stack>
        <Stack
          direction="row"
          spacing={1}
          justifyContent="flex-end"
          sx={{
            pl: 2.5,
            // Clear of the app's floating assistant buttons.
            pr: 10,
            py: 1.25,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <Button color="inherit" onClick={onBack}>
            Back
          </Button>
          {onSample && (
            <Button variant="outlined" disabled={starting} onClick={onSample}>
              Read a sample
            </Button>
          )}
          <Button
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
  // "about 6,000 credits · about 40 min · 2 questions"
  cost: PropTypes.string.isRequired,
  // The sample offered instead, with its cost; none when no size fits.
  sample: PropTypes.string,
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
  back,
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
  const meta = unitMeta(unit);
  const theme = useTheme();
  const phone = useMediaQuery(theme.breakpoints.down("sm"));
  const jev = useJevAvailability();
  const canRun = useCanStartRuns();
  // Inside the Insights hub: preset counts, label presets, a confirm drawer
  // and reads worded for the project's kind. Observe keeps its composer.
  const { inHub } = useInsightsHub();
  const { data: projectDetail } = useGetProjectDetails(projectId, inHub);
  const projectKind =
    inHub && projectDetail?.source === PROJECT_SOURCE.SIMULATOR
      ? PROJECT_KINDS.VOICE
      : undefined;
  // Opened from a change explanation: say so, with the split, and go back.
  const whyFlag = useWhyExplainerFlag();
  const fromWhy = whyFlag.enabled && isWhySeed(seed);
  const fromWhyText = fromWhy
    ? [
        seed.title
          ? `From the explanation: ${seed.title}`
          : "From the explanation",
        splitWords(seedSplit(seed)),
      ]
        .filter(Boolean)
        .join(" · ")
    : "";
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
  const [reads, setReads] = useState(() => defaultReads(unit));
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
  const readChoices = readsFor(unit);
  const estimate = population.estimate;
  // Whether answers cost credits here; where they don't, no credit figure
  // or billing line is shown.
  const billed = creditsPerAnswer(estimate) != null;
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
  // The size changes only once the sample starts, so a run held back
  // leaves the drawer as it was. A size the view doesn't offer is kept as
  // a typed one.
  const askSample = () => {
    if (!ask(false, { size: quickSize, cost: quickCost })) return;
    onServerConfirmCancel?.();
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

  // The confirm's words: the rows read (a user question reads sessions).
  const rowWords = cost
    ? `${cost.rows.toLocaleString()} ${unit === "users" ? "sessions" : meta.plural}`
    : "";
  const questionWords = `${filled} question${filled === 1 ? "" : "s"}`;
  // The hub's Ask tooltip: what it reads, costs and takes, and what it saves.
  const askTip = canRun
    ? [
        // The size cards' words: a user question's sessions are a bound.
        costLine(cost, unit, estimate),
        "Saved as a reusable Jev evaluator",
        "TypeSafe bills its tokens to your own key",
      ].filter(Boolean)
    : [VIEWER_CANT_RUN];
  // The drawer's words: "about 6,000 credits · about 40 min", without
  // credits where answers aren't billed.
  const askedNoun = asked === 1 ? meta.noun : meta.plural;
  const costWords = (some) =>
    [
      some.credits != null ? creditWords(some.credits) : null,
      durationWords(some.seconds),
    ]
      .filter(Boolean)
      .join(" · ");

  // The examples stay put once a question has text, so the Ask button below
  // doesn't move; one already asked, or with no room left, is disabled.
  const askedKeys = new Set(
    questions.map((question) => question.question.trim().toLowerCase()),
  );
  const roomForExample =
    questions.length < MAX_QUESTIONS ||
    questions.some((question) => !question.question.trim());
  const recent = (saved.items || []).slice(0, 6);
  const nothingInView =
    !population.isLoading &&
    !population.isError &&
    !population.isUpdating &&
    Boolean(estimate) &&
    !count;

  const scopeCard = (
    <ScopeCard
      projectId={projectId}
      unit={unit}
      scope={scope}
      from={seed?.label}
      startedFrom={
        seed ? seed.source || `the ${sourceViewTitle(unit)} view` : undefined
      }
      back={back || undefined}
      population={population}
      onScopeChange={onScopeChange}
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
      countPresets={inHub}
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
  const drawerSample = Boolean(
    quickCost && (!held || heldSize == null || quickSize < heldSize),
  );
  const drawer = held
    ? {
        open: true,
        title: `Read ${heldWhat}${heldRows} ${heldNoun}?`,
        cost: [
          held.credits != null ? creditWords(held.credits) : null,
          filled > 1 ? questionWords : null,
        ]
          .filter(Boolean)
          .join(" · "),
        // A user question's sessions are only the most it can read.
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
        cost: cost
          ? `${costWords(cost)}${filled > 1 ? ` · ${questionWords}` : ""}`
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

  return (
    // Gaps rather than margins, so the action row's auto top margin can
    // hold it at the bottom of the pane.
    <Stack
      spacing={inHub ? 2 : 3}
      useFlexGap
      sx={{ maxWidth: inHub ? "100%" : 880, flexGrow: 1 }}
    >
      {inHub ? (
        <PageHeader
          title={`Ask about these ${meta.plural}`}
          info={`Jev answers once per ${meta.noun}. Results appear on the timeline as they arrive.`}
          sx={{ mb: 0 }}
        />
      ) : (
        <Box>
          <Typography variant="m1" component="h1" sx={{ fontWeight: 600 }}>
            Ask Jev about these {meta.plural}
          </Typography>
          <Typography variant="body2" color="text.secondary" sx={{ mt: 0.5 }}>
            Jev answers your question for each {meta.noun} it reads, a sample of
            the view or every one. The first answers come in seconds and land on
            a timeline as they arrive.
          </Typography>
        </Box>
      )}

      {fromWhy && (
        <FromExplanation seed={seed} projectId={projectId} text={fromWhyText} />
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

      <Stack
        spacing={inHub ? 2 : 3}
        useFlexGap
        sx={
          inHub
            ? {
                border: 1,
                borderColor: "divider",
                borderRadius: "8px",
                p: { xs: 1.5, sm: 2.5 },
                minWidth: 0,
                bgcolor: "background.paper",
              }
            : { display: "contents" }
        }
      >
        {!phone && scopeCard}

        <Stack
          spacing={1.25}
          ref={questionsRef}
          sx={
            inHub ? { borderTop: 1, borderColor: "divider", pt: 2 } : undefined
          }
        >
          {questions.map((value, index) => (
            <QuestionEditor
              key={index}
              index={index}
              compact={inHub}
              value={value}
              autoFocus={index === questions.length - 1}
              placeholder={EXAMPLES[unit]?.[0]?.question}
              presetLabels={inHub ? presetLabels(unit) : undefined}
              error={touched ? errors[index] : null}
              onChange={(next) =>
                setQuestions((prev) =>
                  prev.map((q, i) => (i === index ? next : q)),
                )
              }
              onRemove={
                questions.length > 1
                  ? () =>
                      setQuestions((prev) => prev.filter((_, i) => i !== index))
                  : undefined
              }
            />
          ))}
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            useFlexGap
            flexWrap="wrap"
          >
            <Button
              size="small"
              variant={inHub ? "text" : "outlined"}
              color="inherit"
              startIcon={<Iconify icon="solar:add-linear" width={16} />}
              disabled={questions.length >= MAX_QUESTIONS}
              onClick={() => setQuestions((prev) => [...prev, emptyDraft()])}
            >
              Add another question
            </Button>
            {(!inHub || questions.length > 1) && (
              <Typography variant="caption" color="text.secondary">
                Up to {MAX_QUESTIONS} in one pass
              </Typography>
            )}
          </Stack>
        </Stack>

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
            {(EXAMPLES[unit] || EXAMPLES.traces).map((example) => (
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
            {/* In the Insights hub, with the whyExplainer flag on. */}
            <WhyAskChip />
          </Stack>
        </Box>

        {recent.length > 0 && (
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
                  icon={<Iconify icon="solar:history-linear" width={14} />}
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
        {phone && scopeCard}

        <Box
          sx={
            inHub
              ? { pt: 2, borderTop: 1, borderColor: "divider" }
              : { maxWidth: 432 }
          }
        >
          <TextField
            select
            fullWidth
            size="small"
            label="Jev reads"
            value={reads}
            onChange={(event) => setReads(event.target.value)}
            helperText={
              inHub ? undefined : readOption(unit, reads, projectKind).hint
            }
            SelectProps={{
              renderValue: (value) =>
                readOption(unit, value, projectKind).label,
            }}
          >
            {readChoices.map((value) => (
              <MenuItem key={value} value={value} sx={{ display: "block" }}>
                <Typography variant="body2">
                  {readOption(unit, value, projectKind).label}
                </Typography>
                <Typography
                  variant="caption"
                  color="text.secondary"
                  component="p"
                  sx={{ whiteSpace: "normal" }}
                >
                  {readOption(unit, value, projectKind).hint}
                </Typography>
              </MenuItem>
            ))}
          </TextField>
        </Box>
      </Stack>

      {/* Pinned to the bottom of the page while the questions above grow
          (another example, a category question's definitions), so Ask Jev
          and its confirmations stay where they were. */}
      <Stack
        spacing={1.5}
        data-testid="ask-actions"
        sx={{
          mt: inHub ? 0 : "auto",
          position: "sticky",
          bottom: 0,
          zIndex: 1,
          bgcolor: "background.paper",
          borderTop: inHub ? 0 : 1,
          borderColor: "divider",
          py: inHub ? 0.75 : 1.5,
        }}
      >
        {error && <Alert severity="error">{error}</Alert>}
        {nothingInView && (
          <Alert severity="info">
            {population.handedOver
              ? `None of the ${meta.plural} handed over can be read.`
              : `No ${meta.plural} match this date range and these filters. Widen the date range or remove a filter.`}
          </Alert>
        )}

        {inHub && (
          <ConfirmDrawer
            {...drawer}
            sample={
              drawerSample
                ? `A sample of ${quickSize.toLocaleString()}: ${costWords(quickCost)}`
                : null
            }
            starting={starting}
            onSample={drawerSample ? askSample : null}
          />
        )}

        {inlineConfirm && (
          <Alert
            severity="warning"
            icon={<Iconify icon="solar:wallet-money-linear" width={20} />}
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
            icon={<Iconify icon="solar:wallet-money-linear" width={20} />}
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
                    <Iconify icon="solar:magic-stick-3-linear" width={18} />
                  )
                }
              >
                {starting
                  ? "Starting…"
                  : population.isLoading || population.isUpdating
                    ? `Counting the ${meta.plural}…`
                    : cost
                      ? `Ask Jev about ${sampleSize ? "a sample of " : ""}${asked.toLocaleString()} ${
                          asked === 1 ? meta.noun : meta.plural
                        }`
                      : `Ask Jev`}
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
                  {billed
                    ? " Every answer is billed as one eval run;"
                    : ""}{" "}
                  TypeSafe bills its tokens to your own key.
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
  // In the Insights hub, where the hand-over came from and the way back.
  back: PropTypes.shape({
    label: PropTypes.string.isRequired,
    href: PropTypes.string.isRequired,
    from: PropTypes.string,
  }),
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
