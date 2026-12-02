import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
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
import { RUN_PLAN_COPY as COPY } from "./readiness/readiness.constants";

// Rows drawn at a time; more come as the list scrolls to its end.
const PAGE = 50;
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
const label = (member) => member.name || member.scenario_key;

function ScenarioRow({
  member,
  checked,
  onToggle,
  disabled,
  locked,
  tag,
  tip,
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
        onChange={() => onToggle(member.scenario_key)}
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
          sx={{ typography: "s3", color: "text.tertiary", flexShrink: 0 }}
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
ScenarioRow.propTypes = {
  member: PropTypes.object.isRequired,
  checked: PropTypes.bool,
  onToggle: PropTypes.func,
  disabled: PropTypes.bool,
  locked: PropTypes.bool,
  tag: PropTypes.node,
  tip: PropTypes.string,
};

// A folded group of scenarios that won't run: held back, or can't run here.
function FoldedGroup({ title, note, rows, tipOf, tagOf, onFix, testId }) {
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
            width={14}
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
            endIcon={<Iconify icon="solar:arrow-up-linear" width={14} />}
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
FoldedGroup.propTypes = {
  title: PropTypes.string.isRequired,
  note: PropTypes.string,
  rows: PropTypes.array.isRequired,
  tipOf: PropTypes.func.isRequired,
  tagOf: PropTypes.func,
  onFix: PropTypes.func,
  testId: PropTypes.string,
};

/**
 * Which scenarios run, in the standard bulk selection: one header checkbox for everything that can run, the count
 * that will run, and search. What can't run never looks ticked: held back for these versions, and can't run in this
 * environment, each fold into their own group at the bottom with the reason on hover. Rows render a page at a time.
 */
export default function ScenarioChecklist({
  members,
  loading = false,
  isPicked,
  heldBack = {},
  cantRun = {},
  envLabel,
  disabled = false,
  locked = false,
  onToggle,
  onSet,
  onFixHeld,
}) {
  const [query, setQuery] = useState("");
  const [shown, setShown] = useState(PAGE);
  const listRef = useRef(null);
  const endRef = useRef(null);
  const all = members || [];
  const isHeld = (key) => key in heldBack;
  const isOut = (key) => key in cantRun;
  const runnable = all.filter(
    (one) => !isHeld(one.scenario_key) && !isOut(one.scenario_key),
  );
  const runKeys = runnable.map((one) => one.scenario_key);
  const picked = runKeys.filter(isPicked).length;
  const heldRows = all.filter((one) => isHeld(one.scenario_key));
  const outRows = all.filter(
    (one) => isOut(one.scenario_key) && !isHeld(one.scenario_key),
  );
  const heldPicked = heldRows.filter((one) =>
    isPicked(one.scenario_key),
  ).length;
  const outPicked = outRows.filter((one) => isPicked(one.scenario_key)).length;
  const asked = picked + heldPicked + outPicked;
  const q = query.trim().toLowerCase();
  const matches = q
    ? runnable.filter((one) =>
        [one.name, one.scenario_key, one.use_case].some((text) =>
          String(text || "")
            .toLowerCase()
            .includes(q),
        ),
      )
    : runnable;
  const allOn = runKeys.length > 0 && picked === runKeys.length;
  const someOn = picked > 0 && !allOn;
  const total = matches.length;

  useEffect(() => setShown(PAGE), [q]);
  useEffect(() => {
    const end = endRef.current;
    if (!end || shown >= total) return undefined;
    const watch = new IntersectionObserver(
      ([entry]) => {
        if (entry.isIntersecting) setShown((n) => n + PAGE);
      },
      { root: listRef.current, rootMargin: "120px" },
    );
    watch.observe(end);
    return () => watch.disconnect();
  }, [shown, total]);

  const cantRunCount = Object.keys(cantRun).length;
  let emptyText = COPY.nothingRuns;
  if (runKeys.length) emptyText = COPY.noMatch;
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
            disabled={disabled || locked || !runKeys.length}
            onChange={() => onSet(runKeys, !allOn)}
            inputProps={{ "aria-label": COPY.selectEvery }}
            sx={{ p: 0.5 }}
          />
          {members ? (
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
              {COPY.willRunOf(picked, asked || all.length)}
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
          <FormSearchField
            searchQuery={query}
            onChange={(event) => setQuery(event.target.value)}
            inputProps={{ "aria-label": COPY.searchScenarios }}
            sx={{
              width: 168,
              "& .MuiInputBase-input": { py: 0.5, typography: "s1" },
            }}
          />
        </Stack>
        <Box
          ref={listRef}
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
              {matches.slice(0, shown).map((member) => (
                <ScenarioRow
                  key={member.scenario_key}
                  member={member}
                  checked={isPicked(member.scenario_key)}
                  disabled={disabled}
                  locked={locked}
                  onToggle={onToggle}
                />
              ))}
              {shown < total && <Box ref={endRef} sx={{ height: 1 }} />}
              {!matches.length && (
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
                  heldPicked
                    ? COPY.heldNoteSelected(heldPicked)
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
              />
            </>
          )}
        </Box>
      </Box>
    </Stack>
  );
}

ScenarioChecklist.propTypes = {
  // The scenario version's members, in order; undefined until they load.
  members: PropTypes.arrayOf(
    PropTypes.shape({
      scenario_key: PropTypes.string.isRequired,
      name: PropTypes.string,
      use_case: PropTypes.string,
    }),
  ),
  loading: PropTypes.bool,
  isPicked: PropTypes.func.isRequired,
  // Picked scenarios readiness holds back for these versions: key → why.
  heldBack: PropTypes.objectOf(PropTypes.string),
  // Scenarios that can't run in this environment: key → why.
  cantRun: PropTypes.objectOf(PropTypes.string),
  envLabel: PropTypes.string,
  disabled: PropTypes.bool,
  // Shows the ticks without letting them change: a split runs whole.
  locked: PropTypes.bool,
  onToggle: PropTypes.func.isRequired,
  // (keys, on) ticks or unticks every one of keys.
  onSet: PropTypes.func.isRequired,
  // Opens the Ready to run line that fixes what's held back; absent when none shows.
  onFixHeld: PropTypes.func,
};
