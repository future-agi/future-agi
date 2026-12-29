import { useRef, useState } from "react";
import type { ChangeEvent, ReactNode, UIEvent } from "react";
import {
  Box,
  Button,
  ButtonBase,
  Checkbox,
  Collapse,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import {
  READY_TO_RUN_COPY,
  RUN_PLAN_COPY as COPY,
} from "./readiness/readiness.constants";
import { RUN_DIALOG_COPY } from "../workspace.constants";
import useSearchDraft from "../scenarios/useSearchDraft";
import { KEYS_SETTLE_MS } from "./useRunPick";

type Member = {
  scenario_key: string;
  name?: string;
  use_case?: string;
};
type BlockedTool = {
  tool: string;
  scenarios: { key: string }[];
};

const ROW_H = 32;
const ROW_SX = {
  display: "flex",
  alignItems: "center",
  gap: 1,
  minHeight: ROW_H,
  pl: 0.75,
  pr: 1.5,
  borderTop: "1px solid",
  borderColor: "divider",
};
// Loading rows: a checkbox and a name, each a little shorter, as a list looks.
const SKELETON_WIDTHS = ["52%", "44%", "48%", "38%"];
// The design system's skeleton tone, which reads on the drawer in both themes.
const SKELETON_SX = { "& .MuiSkeleton-root": { bgcolor: "divider" } };
const label = (member: Member) => member.name || member.scenario_key;

function ScenarioRow({
  member,
  checked,
  onToggle,
  disabled,
  locked,
  tag,
  tip,
}: {
  member: Member;
  checked?: boolean;
  onToggle?: (key: string) => void;
  disabled?: boolean;
  locked?: boolean;
  tag?: ReactNode;
  tip?: string;
}) {
  // Locked keeps the tick and the words as they are; disabled is a scenario that can't run.
  const still = disabled || locked;
  const row = (
    <Box
      component={still ? "div" : "label"}
      sx={{
        ...ROW_SX,
        cursor: still ? "default" : "pointer",
        "&:hover": still ? undefined : { bgcolor: "action.hover" },
      }}
    >
      <Checkbox
        size="small"
        disabled={still}
        checked={!disabled && checked}
        onChange={() => onToggle!(member.scenario_key)}
        inputProps={{ "aria-label": label(member) }}
        sx={{ p: 0.5 }}
      />
      <Typography
        noWrap
        sx={{
          typography: "s1",
          flex: 1,
          minWidth: 0,
          color: disabled ? "text.disabled" : "text.primary",
        }}
      >
        {label(member)}
        {member.use_case && (
          <Box
            component="span"
            sx={{ color: disabled ? "text.disabled" : "text.tertiary" }}
          >
            {` · ${member.use_case}`}
          </Box>
        )}
      </Typography>
      {tag && (
        <Typography
          noWrap
          // A long reason shares the row with the name and cuts off; the whole of it is in the tooltip.
          sx={{
            typography: "s3",
            color: "text.tertiary",
            flexShrink: 1,
            minWidth: 0,
            maxWidth: "55%",
          }}
        >
          {tag}
        </Typography>
      )}
    </Box>
  );
  return tip ? (
    <Tooltip arrow placement="left" title={tip}>
      {row}
    </Tooltip>
  ) : (
    row
  );
}

// A folded group of scenarios that won't run: held back, or can't run here.
function FoldedGroup({
  title,
  note,
  rows,
  tipOf,
  tagOf,
  onFix,
  testId,
}: {
  title: string;
  note?: string;
  rows: Member[];
  tipOf: (key: string) => string | undefined;
  tagOf?: (key: string) => ReactNode;
  onFix?: () => void;
  testId?: string;
}) {
  const [open, setOpen] = useState(false);
  if (!rows.length) return null;
  return (
    <Box data-testid={testId}>
      <Box sx={{ ...ROW_SX, bgcolor: "background.neutral", pl: 1.5, pr: 1 }}>
        <ButtonBase
          onClick={() => setOpen((shown) => !shown)}
          aria-expanded={open}
          sx={{
            flex: 1,
            minWidth: 0,
            minHeight: ROW_H - 1,
            gap: 1,
            justifyContent: "flex-start",
            textAlign: "left",
          }}
        >
          <Iconify
            icon="solar:alt-arrow-down-linear"
            width={13}
            sx={{
              color: "text.secondary",
              flexShrink: 0,
              transition: (theme) => theme.transitions.create("transform"),
              transform: open ? "none" : "rotate(-90deg)",
            }}
          />
          <Typography
            noWrap
            sx={{ typography: "s1", fontWeight: "fontWeightMedium" }}
          >
            {title}
            <Box
              component="span"
              sx={{ fontWeight: "fontWeightRegular", color: "text.secondary" }}
            >
              {` · ${rows.length}`}
            </Box>
          </Typography>
          <Typography
            noWrap
            sx={{ typography: "s3", color: "text.tertiary", minWidth: 0 }}
          >
            {note}
          </Typography>
        </ButtonBase>
        {onFix && (
          <Button
            size="small"
            color="inherit"
            onClick={onFix}
            endIcon={<Iconify icon="solar:arrow-up-linear" width={13} />}
            sx={{
              flexShrink: 0,
              px: 1,
            }}
          >
            {COPY.howToFix}
          </Button>
        )}
      </Box>
      <Collapse in={open} unmountOnExit>
        {rows.map((member) => (
          <ScenarioRow
            key={member.scenario_key}
            member={member}
            disabled
            tip={tipOf(member.scenario_key)}
            tag={tagOf ? tagOf(member.scenario_key) : null}
          />
        ))}
      </Collapse>
    </Box>
  );
}

function ChecklistSearch({
  query,
  onQueryChange,
}: {
  query: string;
  onQueryChange: (query: string) => void;
}) {
  const search = useSearchDraft(query, onQueryChange, KEYS_SETTLE_MS);
  return (
    <FormSearchField
      searchQuery={search.text}
      onChange={(event: ChangeEvent<HTMLInputElement>) =>
        search.type(event.target.value)
      }
      // The server reads at most 200 characters of a search.
      inputProps={{ "aria-label": COPY.searchScenarios, maxLength: 200 }}
      sx={{
        width: 168,
        "& .MuiInputBase-input": { py: 0.5, typography: "s1" },
      }}
    />
  );
}

/**
 * Which scenarios run, in the standard bulk selection: one header checkbox for the whole suite, the count that will
 * run, and search. The server searches and sends the list a page at a time; more load as it scrolls. What can't run
 * never looks ticked: held back for these versions, and can't run in this environment, each fold into their own
 * group at the bottom with the reason on hover.
 */
export default function ScenarioChecklist({
  members,
  total = null,
  picked = null,
  asked = null,
  allState = "none",
  query = "",
  onQueryChange,
  hasMore = false,
  loadingMore = false,
  onLoadMore,
  loading = false,
  isPicked,
  heldBack = {},
  blockedTools = [],
  runRefused = false,
  envLabel,
  disabled = false,
  locked = false,
  onToggle,
  onAll,
  onFixHeld,
}: {
  // The loaded pages of the scenario version's scenarios matching the search, in order; undefined until one loads.
  members?: Member[];
  // Every scenario matching the search, loaded or not.
  total?: number | null;
  // How many of the picked will run, and how many are picked; null until known.
  picked?: number | null;
  asked?: number | null;
  // The header checkbox: the whole suite picked, some, or none.
  allState?: "all" | "some" | "none";
  // The search the list shows; what is still being typed stays in the box.
  query?: string;
  onQueryChange: (query: string) => void;
  hasMore?: boolean;
  loadingMore?: boolean;
  onLoadMore?: () => void;
  loading?: boolean;
  isPicked: (key: string) => boolean;
  // Picked scenarios readiness holds back for these versions: key → why.
  heldBack?: Record<string, string>;
  // The plan's tools that reach production, each with the picked scenarios that use them.
  blockedTools?: BlockedTool[];
  // The backend refuses the run (every pick needs a blocked tool): only then are they listed as can't run.
  runRefused?: boolean;
  envLabel?: string;
  disabled?: boolean;
  // Shows the ticks without letting them change: a split runs whole.
  locked?: boolean;
  onToggle: (key: string) => void;
  // (on) picks the whole suite, or none.
  onAll: (on: boolean) => void;
  // Opens the Ready to run line that fixes what's held back; absent when none shows.
  onFixHeld?: () => void;
}) {
  const listRef = useRef<HTMLDivElement>(null);
  const all = members || [];
  // Each picked scenario's tools that reach production. A runnable plan still runs those scenarios and only blocks
  // the tools' calls, so they stay in the list with a note; only a run the backend refuses lists them as can't run.
  const toolsOf: Record<string, string[]> = {};
  blockedTools.forEach((entry) =>
    entry.scenarios.forEach((one) => {
      toolsOf[one.key] = [...(toolsOf[one.key] || []), entry.tool];
    }),
  );
  const cantRun: Record<string, string> = runRefused
    ? Object.fromEntries(
        Object.entries(toolsOf).map(([key, tools]) => [
          key,
          RUN_DIALOG_COPY.blockedTool(tools.join(", ")),
        ]),
      )
    : {};
  const callNote = (key: string) =>
    !runRefused && toolsOf[key] ? COPY.callsBlocked(toolsOf[key]) : null;
  const isHeld = (key: string) => key in heldBack;
  const isOut = (key: string) => key in cantRun;
  const runnable = all.filter(
    (one) => !isHeld(one.scenario_key) && !isOut(one.scenario_key),
  );
  // Held and can't-run scenarios come by key from the server; a row not loaded yet shows its key. A search narrows
  // them to its matches, as it does the list.
  const byKey = new Map(all.map((one) => [one.scenario_key, one]));
  const rowOf = (key: string): Member =>
    byKey.get(key) || { scenario_key: key };
  const searching = Boolean(query.trim());
  const heldRows = searching
    ? all.filter((one) => isHeld(one.scenario_key))
    : Object.keys(heldBack).map(rowOf);
  const outRows = (
    searching
      ? all.filter((one) => isOut(one.scenario_key))
      : Object.keys(cantRun).map(rowOf)
  ).filter((one) => !isHeld(one.scenario_key));
  // The header counts every held-back pick; the folded group, the ones it lists.
  const heldPicked = Object.keys(heldBack).filter(isPicked).length;
  const heldListedPicked = heldRows.filter((one) =>
    isPicked(one.scenario_key),
  ).length;
  const allOn = allState === "all";
  const someOn = allState === "some";

  // The next page loads when the user scrolls near the list's end, never on its own: a mostly held-back suite would
  // otherwise page through every scenario with nothing new to show.
  const loadOnScroll = (event: UIEvent<HTMLDivElement>) => {
    const box = event.currentTarget;
    if (!hasMore || loadingMore) return;
    if (box.scrollTop + box.clientHeight >= box.scrollHeight - 120)
      onLoadMore?.();
  };

  // As the group below lists them: held-back ones count as held back, not here.
  const cantRunCount = Object.keys(cantRun).filter(
    (key) => !isHeld(key),
  ).length;
  let emptyText = COPY.nothingRuns;
  if (searching)
    emptyText =
      heldRows.length || outRows.length ? COPY.matchesHeld : COPY.noMatch;
  else if (heldRows.length) emptyText = COPY.nothingUntilFixed;

  return (
    <Stack spacing={1} data-testid="run-scenarios" sx={{ mt: 0.5 }}>
      <Stack direction="row" alignItems="center" spacing={1}>
        <Typography sx={{ typography: "s1", fontWeight: "fontWeightSemiBold" }}>
          {COPY.scenariosTitle}
        </Typography>
        {cantRunCount > 0 && (
          <Typography sx={{ typography: "s1", color: "text.tertiary" }}>
            {`· ${COPY.cantRunHere(cantRunCount)}`}
          </Typography>
        )}
      </Stack>
      <Box
        sx={{
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
          overflow: "hidden",
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{ pl: 0.75, pr: 1, minHeight: 40 }}
        >
          <Checkbox
            size="small"
            checked={allOn}
            indeterminate={someOn}
            disabled={disabled || locked || !total}
            onChange={() => onAll(!allOn)}
            inputProps={{ "aria-label": COPY.selectEvery }}
            sx={{ p: 0.5 }}
          />
          {members && asked != null ? (
            <Typography
              noWrap
              data-testid="run-scenarios-count"
              sx={{
                typography: "s1",
                fontWeight: "fontWeightMedium",
                flex: 1,
                minWidth: 0,
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {/* Of the picked; with none picked, of every one listed. */}
              {READY_TO_RUN_COPY.summary.willRunOf(picked ?? asked, asked)}
              {heldPicked > 0 && (
                <Box
                  component="span"
                  sx={{
                    fontWeight: "fontWeightRegular",
                    color: "text.tertiary",
                  }}
                >
                  {` · ${COPY.heldCount(heldPicked)}`}
                </Box>
              )}
            </Typography>
          ) : (
            // No count until the list is read: "0 of 0" would be wrong.
            <Box sx={{ flex: 1, ...SKELETON_SX }}>
              <Skeleton variant="rounded" width={140} height={12} />
            </Box>
          )}
          <ChecklistSearch query={query} onQueryChange={onQueryChange} />
        </Stack>
        <Box
          ref={listRef}
          onScroll={loadOnScroll}
          sx={{ maxHeight: "min(60vh, 520px)", overflowY: "auto" }}
        >
          {loading && !members ? (
            <Box
              role="progressbar"
              aria-busy="true"
              aria-label={COPY.scenariosTitle}
              sx={SKELETON_SX}
            >
              {SKELETON_WIDTHS.map((width) => (
                <Box key={width} sx={ROW_SX}>
                  <Skeleton
                    variant="rounded"
                    width={16}
                    height={16}
                    sx={{ m: 0.5 }}
                  />
                  <Skeleton variant="rounded" width={width} height={12} />
                </Box>
              ))}
            </Box>
          ) : (
            <>
              {runnable.map((member) => (
                <ScenarioRow
                  key={member.scenario_key}
                  member={member}
                  checked={isPicked(member.scenario_key)}
                  disabled={disabled}
                  locked={locked}
                  tag={callNote(member.scenario_key)}
                  onToggle={onToggle}
                />
              ))}
              {loadingMore && (
                <Box
                  role="progressbar"
                  aria-busy="true"
                  aria-label={COPY.scenariosTitle}
                  sx={{ ...ROW_SX, ...SKELETON_SX }}
                >
                  <Skeleton
                    variant="rounded"
                    width={16}
                    height={16}
                    sx={{ m: 0.5 }}
                  />
                  <Skeleton variant="rounded" width="44%" height={12} />
                </Box>
              )}
              {!runnable.length && !hasMore && (
                <Typography
                  sx={{
                    ...ROW_SX,
                    typography: "s3",
                    color: "text.tertiary",
                    px: 1.5,
                  }}
                >
                  {emptyText}
                </Typography>
              )}
              <FoldedGroup
                testId="run-scenarios-held"
                title={COPY.heldTitle}
                note={
                  heldListedPicked
                    ? COPY.heldNoteSelected(heldListedPicked)
                    : COPY.heldNoteNone
                }
                rows={heldRows}
                tipOf={(key) => heldBack[key]}
                tagOf={(key) => (isPicked(key) ? COPY.selectedTag : null)}
                onFix={onFixHeld}
              />
              <FoldedGroup
                testId="run-scenarios-cant-run"
                title={COPY.cantRunTitle(envLabel)}
                note={COPY.cantRunNote}
                rows={outRows}
                tipOf={(key) => cantRun[key]}
                // Shown on the row too: the tooltip can't be reached by keyboard or touch.
                tagOf={(key) => cantRun[key]}
              />
            </>
          )}
        </Box>
      </Box>
    </Stack>
  );
}
