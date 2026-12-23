import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useLocation, useNavigate, useSearchParams } from "react-router-dom";
import {
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  ListItemIcon,
  ListItemText,
  ListSubheader,
  Menu,
  MenuItem,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import { enqueueSnackbar } from "src/components/snackbar";
import { paths } from "src/routes/paths";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import {
  VIEWER_CANT_RUN,
  useCanStartRuns,
} from "src/sections/projects/runPermission";
import {
  COMPARE_BEFORE_MARKER,
  COMPARE_VIEW_PARAM,
  LANE_ICON,
  PREVIOUS_VIEW,
  RECENT_MARKER_DAYS,
  canCompareGroups,
  changeDayWindows,
  compareGroups,
  comparedDaysLabel,
  comparedMarkerId,
  comparesPreviousDays,
  customDayRange,
  customDayRequest,
  customSplitDay,
  dayRange,
  explanationRequest,
  formatWhen,
  forwardedState,
  groupKey,
  groupSides,
  groupsRequest,
  previousDaysInPlace,
  previousDaysRequest,
  previousDaysWindows,
  recentMarkers,
  shownPreviousDays,
  startExplanation,
  timeOf,
  useWhyMarkers,
} from "./whyApi";
import { subjectHint } from "./whyList";

// Compare: read the same change over the last 7 days against the 7 before
// them ("Previous 7 days"), ask it again as the days before a release
// against the days after it or across a day the user picks, or, from any
// of them, go back to the change found in the series ("When it started").
// Each item names the days either side. "Previous 7 days" on a change
// found in the series is read in place, as the design's Compare does it:
// the explanation still uses the day it started, only the numbers' two
// stretches move (the page's address keeps `?compare=previous`). Any other
// choice starts that explanation, says what it compares, and opens it. The
// releases are read only while the menu is open. The button names what the
// page compares now, "Compare When it started: Nov 25", and its tooltip
// the days on either side.

// eslint-disable-next-line react-refresh/only-export-components
export const WHEN_IT_STARTED = "When it started";
const PREVIOUS_LABEL = "Previous 7 days";
// The menu item's value for "Previous 7 days".
const PREVIOUS = "previous";
const CUSTOM_LABEL = "Custom";
// Two groups of sessions over the same days ("Spanish vs English").
const GROUPS_LABEL = "Two groups";
const NO_GROUPS = { attribute: "", a: "", b: "" };
// What the groups picker opens with: the groups compared now, else nothing.
const typedFrom = (groups) =>
  groups
    ? { attribute: groups.key.replace(/^attr:/, ""), a: groups.a, b: groups.b }
    : NO_GROUPS;

/**
 * A toolbar control's words: its name in the quiet colour, then its value,
 * "Measure Resolution rate". The space between them is real text, so the
 * control is named "Measure Resolution rate", not "MeasureResolution rate".
 */
export function SelectText({ label, value }) {
  return (
    <>
      <Box component="span" sx={{ color: "text.tertiary", flexShrink: 0 }}>
        {label}
      </Box>{" "}
      <Typography
        component="span"
        variant="s1"
        noWrap
        // The value follows its control's colour, so a disabled one reads
        // disabled.
        sx={{ color: "inherit", fontWeight: 500, ml: 0.5, minWidth: 0 }}
      >
        {value}
      </Typography>
    </>
  );
}

SelectText.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.node.isRequired,
};

const isText = (value) => typeof value === "string" && value.trim() !== "";

// The saved comparison around a release, or null.
function releaseCompare(explanation) {
  const compare = explanation?.request?.compare;
  return compare?.mode === COMPARE_BEFORE_MARKER ? compare : null;
}

// "Nov 18–Dec 1" from the explanation's window, or "". The window's end
// is exclusive, so its last day is the day of the moment before it.
function windowDays(explanation) {
  const window = explanation?.request?.window;
  const end = timeOf(window?.end);
  return dayRange(timeOf(window?.start), end === null ? null : end - 1);
}

/**
 * What the explanation compares, as the Compare button names it: "Before
 * v1.4.2" for a comparison around a release, "When it started: Nov 25" for
 * a change found in the series (the first of the after days), or the
 * window's days when nothing moved. `view` is the page address's compare
 * value: "previous" reads a found change over the last 7 days in place.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function compareValue(explanation, view = null) {
  const groups = compareGroups(explanation);
  if (groups) return `${groups.a} vs ${groups.b}`;
  if (shownPreviousDays(explanation, view)) return PREVIOUS_LABEL;
  const release = releaseCompare(explanation);
  if (release) {
    return isText(release.name) ? `Before ${release.name}` : "Before a release";
  }
  if (comparesPreviousDays(explanation)) return PREVIOUS_LABEL;
  const custom = customSplitDay(explanation);
  if (custom) return `${CUSTOM_LABEL}: ${custom}`;
  const days = comparedDaysLabel(explanation);
  if (days) return days;
  const windows = changeDayWindows(explanation);
  if (windows) return `${WHEN_IT_STARTED}: ${startedDay(explanation, windows)}`;
  if (readNormalRange(explanation)) return NORMAL_RANGE;
  return windowDays(explanation) || "The whole window";
}

// From this UTC hour on, a change counts from the next day, as the design
// names it.
const LATE_HOUR = 18;
const DAY_MS = 24 * 3600 * 1000;

/**
 * The day the change started, as "When it started" names it. A daily chart
 * steps on the first of the after days, so that day is named. An hourly
 * one names the onset's own day ("Dec 16" for a change at Dec 16, 04:00
 * UTC, as the tooltip says), or the next day for one late in the evening
 * ("Nov 25" for Nov 24, 22:00), as the design's onsetDay does.
 */
function startedDay(explanation, windows) {
  const afterFirst = windows.after.split("–")[0];
  if (explanation?.request?.window?.bucket === "day") return afterFirst;
  const onset = timeOf(explanation?.result?.change?.onset?.t);
  if (onset === null) return afterFirst;
  const late = new Date(onset).getUTCHours() >= LATE_HOUR;
  const day = formatWhen(new Date(onset + (late ? DAY_MS : 0)).toISOString());
  return day ? day.split(",")[0] : afterFirst;
}

// What a run that found no break compared the last point with.
const NORMAL_RANGE = "Normal range";

// Whether nothing moved and the run read the number's normal range, which
// the last point was compared with.
function readNormalRange(explanation) {
  const change = explanation?.result?.change;
  const band = change?.normal_band;
  return (
    Boolean(change?.is_noise) &&
    Number.isFinite(band?.lo) &&
    Number.isFinite(band?.hi)
  );
}

/**
 * The days on either side, for the Compare tooltip: "Changed Nov 24, 22:00
 * UTC · Before Nov 18–24 · After Nov 25–Dec 1", or, when nothing moved,
 * the normal range the last point was read against, or the whole window.
 * Read over the last 7 days in place, the days either side and the day the
 * explanation still starts from.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function compareTip(explanation, view = null) {
  // Two groups over the same days, as the design's tooltip writes them:
  // "English sessions, Nov 25 – Dec 1 vs Spanish sessions, Nov 25 – Dec 1".
  const sides = groupSides(explanation);
  if (sides) return `${sides.before} vs ${sides.after}`;
  const shown = shownPreviousDays(explanation, view);
  if (shown) {
    const found = changeDayWindows(explanation);
    const { before, after } = shown.windows ?? {};
    return [
      before && `Before ${before}`,
      after && `After ${after}`,
      found &&
        `Explained from when it started, ${startedDay(explanation, found)}`,
    ]
      .filter(Boolean)
      .join(" · ");
  }
  const windows = changeDayWindows(explanation);
  if (!windows) {
    const days = windowDays(explanation);
    if (readNormalRange(explanation)) {
      return days
        ? `The last point against its normal range, ${days}`
        : "The last point against its normal range";
    }
    return days ? `The whole window, ${days}` : "";
  }
  return [
    windows.from && `Changed ${windows.from}`,
    `Before ${windows.before}`,
    `After ${windows.after}`,
  ]
    .filter(Boolean)
    .join(" · ");
}

// "Before Nov 18–24 · After Nov 25–Dec 1", or "" without both.
const sidesText = (windows) =>
  windows?.before && windows?.after
    ? `Before ${windows.before} · After ${windows.after}`
    : "";

function ReleaseList({
  anchorEl,
  projectId,
  current,
  previous,
  found,
  across = "",
  previousDays,
  custom = "",
  onCustom = null,
  grouped = "",
  onGroups = null,
  onClose,
  onPick,
  onAdd,
}) {
  const query = useWhyMarkers(projectId, { recent: true });
  const markers = recentMarkers(query.data);
  const itemText = (primary, secondary) => (
    <ListItemText
      primary={primary}
      secondary={secondary}
      primaryTypographyProps={{ variant: "s1", noWrap: true }}
      secondaryTypographyProps={{ variant: "s3" }}
    />
  );
  return (
    <Menu
      open
      anchorEl={anchorEl}
      onClose={onClose}
      anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
      transformOrigin={{ vertical: "top", horizontal: "left" }}
      MenuListProps={{ "aria-label": "Compare" }}
    >
      {/* The change found in the series: what every explanation compares
          unless it was asked around a release or over the last 7 days. */}
      <MenuItem
        selected={!current && !previous && !grouped && !across}
        data-testid="why-compare-auto"
        onClick={() => onPick(null)}
      >
        {itemText(
          WHEN_IT_STARTED,
          ["Found for you", sidesText(found)].filter(Boolean).join(" · "),
        )}
      </MenuItem>
      {/* The last 7 days against the 7 before them. */}
      {previousDays && (
        <MenuItem
          selected={previous}
          data-testid="why-compare-previous"
          onClick={() => onPick(PREVIOUS)}
        >
          {itemText(PREVIOUS_LABEL, sidesText(previousDays))}
        </MenuItem>
      )}
      {/* A day the user picks: the days before it against the days from it. */}
      {onCustom && (
        <MenuItem
          selected={Boolean(custom)}
          data-testid="why-compare-custom"
          onClick={onCustom}
        >
          {itemText(
            custom ? `${CUSTOM_LABEL}: ${custom}` : CUSTOM_LABEL,
            "Pick the day to compare before and after",
          )}
        </MenuItem>
      )}
      {/* Two groups of sessions over the same days: Spanish vs English. */}
      {onGroups && (
        <MenuItem
          selected={Boolean(grouped)}
          data-testid="why-compare-groups"
          onClick={onGroups}
        >
          {itemText(
            grouped ? `${GROUPS_LABEL}: ${grouped}` : GROUPS_LABEL,
            "Compare one group with another over the same days",
          )}
        </MenuItem>
      )}
      <ListSubheader
        sx={{ typography: "s3", lineHeight: "25px", color: "text.secondary" }}
      >
        Before a release
      </ListSubheader>
      {query.isPending && <MenuItem disabled>Loading releases</MenuItem>}
      {query.isError && (
        <MenuItem disabled>Couldn&apos;t load releases</MenuItem>
      )}
      {query.isSuccess && markers.length === 0 && (
        <MenuItem disabled>
          {`No releases in the last ${RECENT_MARKER_DAYS} days`}
        </MenuItem>
      )}
      {markers.map((marker) => (
        <MenuItem
          key={marker.id}
          selected={marker.id === current}
          onClick={() => onPick(marker)}
        >
          <ListItemText
            primary={`Before ${marker.name}`}
            secondary={formatWhen(marker.at)}
            primaryTypographyProps={{ variant: "s1", noWrap: true }}
            secondaryTypographyProps={{ variant: "s3" }}
          />
        </MenuItem>
      ))}
      {query.isSuccess && markers.length === 0 && (
        <MenuItem onClick={onAdd}>
          <ListItemIcon>
            <Iconify icon={LANE_ICON.agent} width={14} />
          </ListItemIcon>
          Add a release marker
        </MenuItem>
      )}
    </Menu>
  );
}

ReleaseList.propTypes = {
  anchorEl: PropTypes.object.isRequired,
  projectId: PropTypes.string,
  current: PropTypes.string,
  /** Whether the explanation compares the last 7 days already. */
  previous: PropTypes.bool,
  /** changeDayWindows(): the days either side of the change found. */
  found: PropTypes.object,
  /** comparedDaysLabel(): the days a topic's page compared, or "". */
  across: PropTypes.string,
  /** previousDaysWindows(), or null when the window has no end. */
  previousDays: PropTypes.object,
  /** customSplitDay(): the day a custom comparison splits at, or "". */
  custom: PropTypes.string,
  /** Opens the day picker, or null where no day can be picked. */
  onCustom: PropTypes.func,
  /** The two groups compared now ("Spanish vs English"), or "". */
  grouped: PropTypes.string,
  /** Opens the groups picker, or null where groups cannot be compared. */
  onGroups: PropTypes.func,
  onClose: PropTypes.func.isRequired,
  onPick: PropTypes.func.isRequired,
  onAdd: PropTypes.func.isRequired,
};

// What a pick compares, said once the new explanation starts: the last 7
// days with the days before them, or the change found in the series. A
// release names itself on the button.
function choiceToast(choice, explanation) {
  if (choice === PREVIOUS) {
    const sides = sidesText(previousDaysWindows(explanation));
    return `Comparing the last 7 days with the 7 days before them${sides ? `: ${sides}` : ""}.`;
  }
  if (choice?.day) {
    const at = Date.parse(`${choice.day}T00:00:00Z`);
    return `Comparing the days before ${dayRange(at, at)} with the days from it.`;
  }
  if (choice?.groups) {
    const { a, b } = choice.groups;
    return `Comparing ${a.trim()} with ${b.trim()} over the same days.`;
  }
  if (!choice) return "Comparing from when it started, found in the series.";
  return "";
}

// What reading the last 7 days in place says, as the design's toast does:
// the two stretches, and that the explanation still starts from the day
// the change started; or, when the two stretches are the change's own,
// that the numbers stay the same.
function inPlaceToast(explanation) {
  const shown = shownPreviousDays(explanation, PREVIOUS_VIEW);
  const found = changeDayWindows(explanation);
  const sides = sidesText(shown?.windows);
  if (
    found &&
    shown?.windows?.before === found.before &&
    shown?.windows?.after === found.after
  ) {
    return "Previous 7 days ends the day before it started, so the numbers stay the same.";
  }
  const started = found ? startedDay(explanation, found) : "";
  return [
    `Comparing the last 7 days with the 7 before${sides ? `: ${sides}` : ""}.`,
    started && `The explanation still uses the day it started, ${started}.`,
  ]
    .filter(Boolean)
    .join(" ");
}

// The same question again: around the release `markerId` names, or with
// none (null), as the change found in the series over the saved window.
const sameQuestion = (explanation) => (markerId) =>
  markerId
    ? explanationRequest(explanation, { markerId })
    : explanationRequest(explanation);

export default function CompareMenu({
  explanation,
  projectId,
  onAddMarker,
  busy,
  setBusy,
  buildRequest = null,
  disabledReason = "",
}) {
  const navigate = useNavigate();
  const location = useLocation();
  const [params, setParams] = useSearchParams();
  const canRun = useCanStartRuns();
  const [anchorEl, setAnchorEl] = useState(null);
  const close = () => setAnchorEl(null);
  // Two groups compared now, or null; a group comparison is never read
  // over the last 7 days in place, as it times no change.
  const groups = compareGroups(explanation);
  // "Previous 7 days" read on this explanation in place, from the address.
  const inPlace = !groups && previousDaysInPlace(explanation);
  const view = params.get(COMPARE_VIEW_PARAM);
  const lastWeek = Boolean(shownPreviousDays(explanation, view));
  const setView = (next) => {
    const kept = new URLSearchParams(params);
    if (next) kept.set(COMPARE_VIEW_PARAM, next);
    else kept.delete(COMPARE_VIEW_PARAM);
    setParams(kept, { replace: true, state: location.state });
  };
  // False once the user has moved on from this explanation.
  const mountedRef = useRef(false);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);
  const build = buildRequest ?? sameQuestion(explanation);

  const previous = comparesPreviousDays(explanation);
  const custom = customSplitDay(explanation);
  // The days a topic's page set its range against ("Previous 30 days").
  const across = comparedDaysLabel(explanation);
  const days = customDayRange(explanation);
  // The day picker for Custom, open or not, and the day in it.
  const [picking, setPicking] = useState(false);
  const [day, setDay] = useState("");
  // The groups picker, open or not, and what is typed in it.
  const [grouping, setGrouping] = useState(false);
  const [typed, setTyped] = useState(NO_GROUPS);
  const typedGroups = {
    key: groupKey(typed.attribute),
    a: typed.a,
    b: typed.b,
  };
  const typedOk = Boolean(groupsRequest({}, typedGroups));
  const type = (field) => (event) =>
    setTyped((now) => ({ ...now, [field]: event.target.value }));
  const openGroups = () => {
    close();
    setTyped(typedFrom(groups));
    setGrouping(true);
  };
  // `choice` is a release, PREVIOUS for "Previous 7 days", `{ day }` for a
  // custom day, `{ groups }` for two groups, or null for "When it started".
  const pick = async (choice) => {
    close();
    // A change found in the series reads the last 7 days in place, and
    // back: no new explanation, the same answer, other numbers.
    if (choice === PREVIOUS && inPlace) {
      if (!lastWeek) {
        setView(PREVIOUS_VIEW);
        enqueueSnackbar(inPlaceToast(explanation), { variant: "info" });
      }
      return;
    }
    if (!choice && lastWeek) {
      setView(null);
      const found = changeDayWindows(explanation);
      enqueueSnackbar(
        found
          ? `Comparing from the day it started, ${startedDay(explanation, found)}.`
          : "Comparing from when it started, found in the series.",
        { variant: "info" },
      );
      return;
    }
    // What it compares already starts nothing: "When it started" unless it
    // was asked around a release, over the last 7 days, across a custom day
    // or across a topic's own days, and "Previous 7 days" once it was.
    if (
      !choice &&
      !releaseCompare(explanation) &&
      !previous &&
      !custom &&
      !across &&
      !groups
    ) {
      return;
    }
    if (choice === PREVIOUS && previous) return;
    // One start at a time, Measure's included.
    if (busy) return;
    let body;
    if (choice === PREVIOUS) body = previousDaysRequest(build(null));
    else if (choice?.day) body = customDayRequest(build(null), choice.day);
    else if (choice?.groups) body = groupsRequest(build(null), choice.groups);
    else body = build(choice?.id ?? null);
    if (!body) return;
    setBusy(true);
    const stillHere = () => mountedRef.current;
    try {
      const started = await startExplanation(body);
      if (started?.id && stillHere()) {
        // What the new explanation compares, as the design's toast says.
        const said = choiceToast(choice, explanation);
        if (said) enqueueSnackbar(said, { variant: "info" });
        // The page it opens keeps this page's way back.
        navigate(paths.dashboard.insightsHub.why(projectId, started.id), {
          state: forwardedState(location.state, subjectHint(explanation)),
        });
      }
    } catch (err) {
      if (!stillHere()) return;
      enqueueSnackbar(
        actionErrorMessage(err, {
          fallback: "Couldn't start this comparison.",
        }),
        { variant: "error" },
      );
    } finally {
      setBusy(false);
    }
  };

  // A Viewer's reason first, then why this explanation cannot be compared.
  let blocked = "";
  if (!canRun) blocked = VIEWER_CANT_RUN;
  else if (disabledReason) blocked = disabledReason;
  return (
    <>
      <Tooltip title={blocked || compareTip(explanation, view)} describeChild>
        {/* Focusable, so the reason shows from the keyboard too. */}
        <Box
          component="span"
          tabIndex={blocked ? 0 : undefined}
          sx={{ maxWidth: "100%" }}
        >
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled={Boolean(blocked) || busy}
            aria-haspopup="menu"
            aria-expanded={Boolean(anchorEl)}
            endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={13} />}
            data-testid="why-scope-compare"
            sx={{ maxWidth: "100%" }}
            onClick={(event) => setAnchorEl(event.currentTarget)}
          >
            <SelectText
              label="Compare"
              value={compareValue(explanation, view)}
            />
          </Button>
        </Box>
      </Tooltip>
      {anchorEl && (
        <ReleaseList
          anchorEl={anchorEl}
          projectId={projectId}
          current={comparedMarkerId(explanation)}
          previous={previous || lastWeek}
          found={
            !comparedMarkerId(explanation) && !previous && !groups && !across
              ? changeDayWindows(explanation)
              : null
          }
          across={across}
          previousDays={previousDaysWindows(explanation)}
          custom={custom}
          onCustom={
            days
              ? () => {
                  close();
                  setDay(days.max);
                  setPicking(true);
                }
              : null
          }
          grouped={groups ? `${groups.a} vs ${groups.b}` : ""}
          onGroups={canCompareGroups(explanation) ? openGroups : null}
          onClose={close}
          onPick={pick}
          onAdd={() => {
            close();
            onAddMarker?.();
          }}
        />
      )}
      {days && (
        <ClosableDialog
          open={picking}
          onClose={() => setPicking(false)}
          aria-labelledby="why-compare-custom-title"
          fullWidth
          maxWidth="xs"
        >
          <DialogTitle id="why-compare-custom-title">
            Compare before and after a day
          </DialogTitle>
          <DialogContent>
            <TextField
              type="date"
              size="small"
              fullWidth
              label="Changed on"
              value={day}
              onChange={(event) => setDay(event.target.value)}
              helperText="The days before it, against the days from it, over the same window. UTC."
              inputProps={{
                min: days.min,
                max: days.max,
                "data-testid": "why-compare-custom-day",
              }}
              sx={{ mt: 1 }}
            />
          </DialogContent>
          <DialogActions>
            <Button color="inherit" onClick={() => setPicking(false)}>
              Cancel
            </Button>
            <Button
              variant="contained"
              color="primary"
              disabled={!day || day < days.min || day > days.max}
              onClick={() => {
                setPicking(false);
                pick({ day });
              }}
            >
              Compare
            </Button>
          </DialogActions>
        </ClosableDialog>
      )}
      <ClosableDialog
        open={grouping}
        onClose={() => setGrouping(false)}
        aria-labelledby="why-compare-groups-title"
        fullWidth
        maxWidth="xs"
      >
        <DialogTitle id="why-compare-groups-title">
          Compare two groups
        </DialogTitle>
        <DialogContent>
          <TextField
            size="small"
            fullWidth
            label="Attribute"
            value={typed.attribute}
            onChange={type("attribute")}
            helperText="What the groups differ by, such as language"
            inputProps={{ "data-testid": "why-compare-groups-key" }}
            sx={{ mt: 1 }}
          />
          <TextField
            size="small"
            fullWidth
            label="Group"
            value={typed.a}
            onChange={type("a")}
            helperText="The group to explain, such as Spanish"
            inputProps={{ "data-testid": "why-compare-groups-a" }}
            sx={{ mt: 2 }}
          />
          <TextField
            size="small"
            fullWidth
            label="Against"
            value={typed.b}
            onChange={type("b")}
            helperText="The group to hold it against, over the same days"
            inputProps={{ "data-testid": "why-compare-groups-b" }}
            sx={{ mt: 2 }}
          />
        </DialogContent>
        <DialogActions>
          <Button color="inherit" onClick={() => setGrouping(false)}>
            Cancel
          </Button>
          <Button
            variant="contained"
            color="primary"
            disabled={!typedOk}
            data-testid="why-compare-groups-go"
            onClick={() => {
              setGrouping(false);
              pick({ groups: typedGroups });
            }}
          >
            Compare
          </Button>
        </DialogActions>
      </ClosableDialog>
    </>
  );
}

CompareMenu.propTypes = {
  /** The saved explanation whose question is asked again. */
  explanation: PropTypes.object.isRequired,
  projectId: PropTypes.string,
  /** Opens the "Add a release marker" drawer. */
  onAddMarker: PropTypes.func,
  /** Whether a start from Measure or Compare is still answering. */
  busy: PropTypes.bool.isRequired,
  setBusy: PropTypes.func.isRequired,
  /**
   * The body that asks the question again, given a release's id or null
   * for "When it started"; explanationRequest by default.
   */
  buildRequest: PropTypes.func,
  /** Why this explanation cannot be compared; the control is off. */
  disabledReason: PropTypes.string,
};
