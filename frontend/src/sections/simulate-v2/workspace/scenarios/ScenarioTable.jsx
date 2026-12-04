import PropTypes from "prop-types";
import { SHOW_TAGS } from "./scenarioOrgFlags";
import {
  Fragment,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  Box,
  Stack,
  Typography,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  IconButton,
  Tooltip,
  Popover,
  Checkbox,
  alpha,
  Menu,
  MenuItem,
  ListItemIcon,
  ListItemText,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { subGoalsOfScenario } from "../../_mock/envModel";
import { admissionOf } from "../../_mock/coverage";
import {
  versionNumber,
  currentAgentVersion,
  currentEnvVersion,
} from "../../_mock/versions";
import { ScenarioRowContext } from "./scenarioRowContext";
import MustPassBadge from "./MustPassBadge";
import SplitCell from "./SplitCell";
import {
  anyScenarioRan,
  currentVersionOf,
  recentDotsOf,
} from "../../_mock/scenarioRunHistory";
import SourceBadge from "./SourceBadge";
import {
  StateChip,
  ArchivePopover,
  TextAction,
  ProposedBadge,
} from "./ScenarioStateBits";
import {
  stateActionOf,
  STATE_ACTION_LABEL,
  archivedOf,
} from "../../_mock/scenarioStates";
import { subGoalResultsOf } from "../../_mock/scenarioSubGoals";
import { callerCastOf, subActorsOf, withLineOf } from "../../_mock/subActors";
import { envLabelOf } from "../../_mock/envVersionKinds";
import { clickable, focusRing } from "../../components/clickable";
import { scenarioTitle } from "../../_mock/scenarios";
import { asSentence, parseBrief } from "../../_mock/scenarioBrief";

/* Neutral white-on-selected checkbox — no primary colour, keeps the
   table's monochrome treatment. */
const selectableCheckboxSx = {
  p: 0,
  color: "text.disabled",
  "&.Mui-checked": { color: "text.primary" },
  "&.MuiCheckbox-indeterminate": { color: "text.primary" },
};

const PASS = "status.success.solid";
const FAIL = "status.danger.solid";
const FLAKY = "status.warning.solid";
const STATUS_KEY = { passed: "success", failed: "danger", flaky: "warning" };

/* Shown on row hover only — so thirty rows of icons don't shout. */

/**
 * Scenarios as a table — one calm line each.
 *
 * The row answers "which scenario is this, who calls, can I trust it, and how
 * has it been doing": its name, the caller, its state when it needs
 * attention, whether it's must-pass, and its last runs.
 * Everything else — the situation, sub-goals, tools, ideal outcome, proof —
 * is one click away in the scenario itself. Edit, archive and delete sit on
 * the row's hover.
 */
/* A scenario a later rebuild added is not part of an older pinned version. */
const laterThanPinned = (row, envVersion) =>
  !!(
    row?.addedInEnv &&
    envVersion &&
    versionNumber(row.addedInEnv) > versionNumber(envVersion)
  );

/* Pre-grouped rows (section-header rows between them), or one flat section. */
const sectionsOf = (g, r) =>
  g?.length ? g : [{ id: "all", label: null, rows: r || [] }];

/* The identity columns stay put while the rest scrolls sideways. */
const PIN_LEFT = { select: 0, "#": 40, scenario: 80 };
const PINNED_SX = {
  "& td.scn-pin, & th.scn-pin": {
    position: "sticky",
    bgcolor: "background.paper",
    zIndex: 2,
  },
  "& td.scn-pin-0": { left: 0 },
  "& td.scn-pin-1": { left: 40 },
  "& td.scn-pin-2": { left: 80 },
  /* The row's hover and selection tint carry into the pinned cells. */
  "& tr:hover > td.scn-pin": {
    backgroundImage: (t) =>
      `linear-gradient(${t.palette.action.hover}, ${t.palette.action.hover})`,
  },
  "& tr.Mui-selected > td.scn-pin, & tr.scn-selected > td.scn-pin": {
    backgroundImage: (t) =>
      `linear-gradient(${t.palette.action.selected}, ${t.palette.action.selected})`,
  },
  "& .scn-pin-last": { boxShadow: (t) => `1px 0 0 ${t.palette.divider}` },
};

/* The brief's opening, without the "Your details: …" block the caller carries. */
const briefLineOf = (row) => {
  const text = row.task || row.situation || "";
  const b = parseBrief(text);
  return (b.intro || text).trim();
};

const COLUMNS = [
  { id: "select", w: 40 },
  { id: "#", label: "#", w: 40 },
  {
    id: "scenario",
    label: "Scenario",
    w: 380,
    tip: "A status shows only when the scenario needs something",
  },
  {
    id: "split",
    label: "Split",
    w: 72,
    tip: "Train or test, for RL training",
  },
  ...(SHOW_TAGS
    ? [
        {
          id: "tags",
          label: "Tags",
          w: 150,
          tip: "Filters only · not part of a run",
        },
      ]
    : []),
  {
    id: "org",
    label: "Suites",
    w: SHOW_TAGS ? 92 : 140,
    tip: "Suites it is in",
  },
  { id: "persona", label: "Actor", w: 170 },
  {
    id: "subgoals",
    label: "Sub-goals",
    w: 88,
    align: "right",
    tip: "Sub-goals met in the scenario's latest run, of all it's graded on",
  },
  {
    id: "mustPass",
    label: "Must pass",
    w: 84,
    align: "center",
    tip: "Must pass: reported on its own in every run, and an Epoch can't ship a change that breaks it. A run never fails or stops because of it. Optional scenarios show nothing.",
  },
  {
    id: "runs",
    label: "Recent runs",
    w: 116,
    tip: "Last three runs, oldest to latest. Outlined: another agent or environment version.",
  },
  /* What the scenario is about — the same words as the drawer. After the
     status columns, so how it's doing stays in view in a narrow pane. */
  { id: "brief", label: "Brief", w: 340, tip: "What the caller is told to do" },
  {
    id: "passes",
    label: "Passes when",
    w: 260,
    tip: "What the agent has to do for the scenario to pass",
  },
  { id: "actions", w: 48 },
];

/*
  The state only when it asks for something — a column of "Valid" is noise.
  Its action is the first item in the row's ⋯ menu.
*/
function StatusCell({ state }) {
  if (state?.back && (state.id === "valid" || state.id === "active"))
    return <BackMark back={state.back} />;
  /* Active is the normal case — no mark; only states that ask for something. */
  if (!state || state.id === "valid" || state.id === "active") return null;
  return <StateChip state={state} iconOnly />;
}

/* Blocked on an earlier agent version; its tool is back (T21). */
function BackMark({ back }) {
  return (
    <Tooltip
      arrow
      title={
        <Stack spacing={0.375} sx={{ py: 0.25, maxWidth: 300 }}>
          <Typography
            sx={{ typography: "s3", fontWeight: 600, color: "inherit" }}
          >
            {`Back — ${back.capability} returned in ${back.backIn}`}
          </Typography>
          <Typography sx={{ typography: "s3", color: "inherit" }}>
            {`Blocked on ${back.droppedIn}, which didn't have ${back.capability}. Same scenario, same name, past results kept.`}
          </Typography>
        </Stack>
      }
    >
      <Box
        role="img"
        aria-label="Back"
        sx={{ display: "inline-flex", flexShrink: 0 }}
      >
        <Iconify
          icon="solar:history-linear"
          width={16}
          sx={{ color: "text.secondary" }}
        />
      </Box>
    </Tooltip>
  );
}
BackMark.propTypes = { back: PropTypes.object };
StatusCell.propTypes = { state: PropTypes.object };

/* Every row action in one ⋯ menu: the state's fix first, then edit,
   archive or restore, remove. */
function RowMenu({
  row,
  state,
  archived,
  locked,
  onEdit,
  onStateAction,
  onRemove,
}) {
  const [menuEl, setMenuEl] = useState(null);
  const [archiveEl, setArchiveEl] = useState(null);
  const fix = state && state.id !== "valid" ? stateActionOf(state) : null;
  const close = () => setMenuEl(null);
  const item = (key, icon, label, onClick, disabled) => (
    <MenuItem
      key={key}
      disabled={disabled}
      onClick={() => {
        close();
        onClick();
      }}
      sx={{ typography: "s2" }}
    >
      <ListItemIcon sx={{ minWidth: 28 }}>
        <Iconify icon={icon} width={16} />
      </ListItemIcon>
      <ListItemText
        primary={label}
        primaryTypographyProps={{ sx: { typography: "s2" } }}
      />
    </MenuItem>
  );
  return (
    <>
      <IconButton
        size="small"
        aria-label="Row actions"
        onClick={(e) => setMenuEl(e.currentTarget)}
        sx={{ color: "text.subtitle" }}
      >
        <Iconify icon="solar:menu-dots-bold" width={16} />
      </IconButton>
      <Menu anchorEl={menuEl} open={!!menuEl} onClose={close}>
        {fix &&
          fix !== "restore" &&
          onStateAction &&
          item(
            "fix",
            "solar:refresh-linear",
            STATE_ACTION_LABEL[fix],
            () => onStateAction(fix, row),
            locked,
          )}
        {!archived &&
          onStateAction &&
          item(
            "blocker",
            "solar:shield-check-linear",
            row.critical ? "Remove must pass" : "Mark must pass",
            () => onStateAction("blocker", row, !row.critical),
            locked,
          )}
        {item(
          "edit",
          "solar:pen-new-square-linear",
          "Edit scenario",
          () => onEdit(row),
          locked,
        )}
        {archived
          ? item(
              "restore",
              "solar:restart-linear",
              "Restore",
              () => onStateAction?.("restore", row),
              locked,
            )
          : item(
              "archive",
              "solar:archive-linear",
              "Archive…",
              () => setArchiveEl(menuEl),
              locked,
            )}
        {item(
          "remove",
          "solar:trash-bin-trash-linear",
          "Remove from environment",
          () => onRemove(row.id),
          locked,
        )}
      </Menu>
      <ArchivePopover
        anchorEl={archiveEl}
        onClose={() => setArchiveEl(null)}
        onArchive={(note) => onStateAction?.("archive", row, note)}
      />
    </>
  );
}
RowMenu.propTypes = {
  row: PropTypes.object.isRequired,
  state: PropTypes.object,
  archived: PropTypes.bool,
  locked: PropTypes.bool,
  onEdit: PropTypes.func,
  onStateAction: PropTypes.func,
  onRemove: PropTypes.func,
};

/* A proposed scenario waits for someone to add it — the review step. */
function ProposedTag({ row }) {
  if (!row.proposed) return null;
  return (
    <Box sx={{ display: "flex", flexShrink: 0 }}>
      <ProposedBadge />
    </Box>
  );
}
ProposedTag.propTypes = { row: PropTypes.object.isRequired };

/* Add sits with the row's other actions, at the end of the row. */
function AddAction({ row, onAction, locked }) {
  if (!row.proposed || !onAction || locked) return null;
  return (
    <TextAction
      onClick={(e) => {
        e.stopPropagation();
        onAction("approve", row);
      }}
    >
      Add
    </TextAction>
  );
}
AddAction.propTypes = {
  row: PropTypes.object.isRequired,
  onAction: PropTypes.func,
  locked: PropTypes.bool,
};

/* "2/3" — sub-goals met in the latest run the scenario was in, each one on
   hover. No run yet: just how many it has. */
function SubGoalsCell({ total, latest, env, envState }) {
  const results = latest
    ? subGoalResultsOf(latest.task, env, envState).items
    : [];
  /* Never run: just how many it's graded on — "–/3" read as empty. */
  if (!latest && total) {
    return (
      <Tooltip
        arrow
        title={`Graded on ${total} sub-goal${total === 1 ? "" : "s"} · how many were met shows after the first run`}
      >
        <Typography
          sx={{
            typography: "s2",
            color: "text.secondary",
            fontVariantNumeric: "tabular-nums",
            cursor: "default",
          }}
        >
          {`— of ${total}`}
        </Typography>
      </Tooltip>
    );
  }
  if (!results.length) {
    return (
      <Tooltip
        arrow
        title={total ? `${total} sub-goals · not scored in a recent run` : ""}
      >
        <Typography
          sx={{
            typography: "s2",
            color: "text.tertiary",
            fontVariantNumeric: "tabular-nums",
            cursor: "default",
          }}
        >
          {total ? `–/${total}` : "—"}
        </Typography>
      </Tooltip>
    );
  }
  const met = results.filter((g) => g.status === "met").length;
  const title = (
    <Stack spacing={0.25} sx={{ py: 0.25 }}>
      <Typography
        sx={{ typography: "s3", fontWeight: 600, color: "inherit" }}
      >{`${latest.name} · met in every trial: ${met} of ${results.length}`}</Typography>
      {results.map((g) => (
        <Typography
          key={g.key || g.text}
          sx={{ typography: "s3", color: "inherit" }}
        >
          {`${g.status === "met" ? "✓" : g.status === "inconclusive" ? "?" : "✗"} ${g.text || g.label}`}
        </Typography>
      ))}
    </Stack>
  );
  return (
    <Tooltip arrow title={title}>
      <Typography
        sx={{
          typography: "s2",
          fontVariantNumeric: "tabular-nums",
          cursor: "default",
          color: "text.secondary",
        }}
      >
        <Box
          component="span"
          sx={{
            color: met < results.length ? "text.primary" : "text.secondary",
            fontWeight: met < results.length ? 600 : 400,
          }}
        >
          {met}
        </Box>
        <Box
          component="span"
          sx={{ color: "text.tertiary" }}
        >{`/${results.length}`}</Box>
      </Typography>
    </Tooltip>
  );
}
SubGoalsCell.propTypes = {
  total: PropTypes.number,
  latest: PropTypes.object,
  env: PropTypes.object,
  envState: PropTypes.object,
};

/* "Run 2" when a must-pass row failed or was flaky in its latest run. */
const failingInOf = (row, latestOf) => {
  const latest = row?.critical && latestOf ? latestOf(row) : null;
  const t = latest?.task;
  return t && !t.pulled && (t.status === "failed" || t.status === "flaky")
    ? latest.name
    : null;
};

/* The last three runs as dots, oldest to latest: green passed, red failed,
   amber flaky. Hollow when that run played an earlier version of the
   scenario. A scenario that never ran shows nothing. */
function RunDots({ history, version, current, envLabel }) {
  /* A run on a non-comparable version of the scenario says nothing about
     it now: no dot, and a blank column when none of its runs compare. */
  const dots = recentDotsOf(
    history,
    version,
    undefined,
    current,
    envLabel,
  ).filter((d) => d.comparable);
  if (!dots.length) return null;
  return (
    <Stack direction="row" spacing={0.5} alignItems="center">
      {dots.map((d) => {
        const color = d.comparable
          ? { passed: PASS, failed: FAIL, flaky: FLAKY }[d.status]
          : null;
        return (
          <Tooltip key={d.runId} arrow title={d.title}>
            <Box
              role="img"
              aria-label={d.title}
              sx={{
                width: 8,
                height: 8,
                borderRadius: "50%",
                flexShrink: 0,
                bgcolor: !color
                  ? "transparent"
                  : d.otherAgent
                    ? (t) =>
                        alpha(
                          t.palette.status[STATUS_KEY[d.status]].solid,
                          0.25,
                        )
                    : color,
                border: color
                  ? d.otherAgent
                    ? "1.5px solid"
                    : "none"
                  : "1px solid",
                borderColor: color && d.otherAgent ? color : "text.disabled",
                boxSizing: "border-box",
              }}
            />
          </Tooltip>
        );
      })}
    </Stack>
  );
}
RunDots.propTypes = {
  history: PropTypes.array,
  version: PropTypes.string,
  current: PropTypes.object,
  envLabel: PropTypes.func,
};

export default function ScenarioTable({
  rows,
  groups,
  /* Several additions under one header: [{ id, header, open, rows, groups,
     inProposal }]. Each batch's headline is a row spanning the table, its
     scenarios follow under the same columns — one header for the list. */
  batches = null,
  env,
  envState,
  envVersion,
  onEdit,
  onRemove,
  selectedIds,
  onSelectionChange,
  locked = false,
  /* Inside a batch of proposals: its header already says where they came
     from and that they're proposed, so the rows don't repeat it. */
  inProposal = false,
  /* Read-only result mode (an epoch's per-scenario results): the same
     columns, plus one result column after Scenario — no selection, no row
     menu, nothing to edit. `result` = { id, label, tip, w, render(row),
     sort: "asc" | "desc", onSort }. */
  result = null,
  /* Opens a row; wins over the Scenarios tab's own onOpen. */
  onOpenRow,
  /* RL environments: the split model (null elsewhere, and the column goes). */
  split = null,
}) {
  const readOnly = !!result;
  /* Stored env labels read as major.minor ("v3" → "v2.1"). */
  const vl = (label) => (envState ? envLabelOf(env, envState, label) : label);
  /* Caller-side cast: a scenario that includes one reads "With <Name>". */
  const callers = useMemo(() => callerCastOf(env, envState), [env, envState]);
  /* The agent and environment version a dot is compared against. */
  const currentRunVersions = {
    agent: envState ? currentAgentVersion(envState)?.label || null : null,
    env:
      envVersion ||
      (env && envState ? currentEnvVersion(env, envState)?.label : null) ||
      null,
  };
  const { stateOf, onStateAction, onOpen, historyOf, latestOf, validatingIds } =
    useContext(ScenarioRowContext);
  /*
    Two shapes come in: pre-grouped (list view mirror) or a flat rows
    array (fallback). If groups are given, render section-header rows
    between them so the table reads the same use-case story as the
    list; if not, fall back to a flat table.
  */
  /* One table, one header: a lone set of rows is a single headless batch. */
  const parts = useMemo(
    () =>
      batches
        ? batches.map((b) => ({ ...b, sections: sectionsOf(b.groups, b.rows) }))
        : [
            {
              id: "all",
              header: null,
              open: true,
              inProposal,
              sections: sectionsOf(groups, rows),
            },
          ],
    [batches, groups, rows, inProposal],
  );

  /* Select-all covers the rows on show — a folded batch's rows aren't. */
  const allIds = useMemo(
    () =>
      parts
        .filter((b) => b.open !== false)
        .flatMap((b) => b.sections)
        .flatMap((s) => (s.rows || []).map((r) => r.id))
        .filter(Boolean),
    [parts],
  );

  /* A batch's headline stays on screen while the columns scroll sideways:
     pinned left at the pane's width. */
  const [paneW, setPaneW] = useState(null);
  const paneObserver = useRef(null);
  const paneRef = useCallback((el) => {
    paneObserver.current?.disconnect();
    if (!el || typeof ResizeObserver === "undefined") return;
    paneObserver.current = new ResizeObserver(() => setPaneW(el.clientWidth));
    paneObserver.current.observe(el);
  }, []);

  /*
    Selection is a bulk-action affordance, not a run gate — every scenario in
    the table runs on the next simulation regardless. Controlled from the
    parent so the SelectionBar and the workspace chat stay in sync; falls
    back to internal state when unwired.
  */
  const [internalSelected, setInternalSelected] = useState(() => new Set());
  const isControlled = Array.isArray(selectedIds);
  const selected = isControlled ? new Set(selectedIds) : internalSelected;

  const commit = (next) => {
    if (!isControlled) setInternalSelected(next);
    onSelectionChange?.(Array.from(next));
  };

  /* Uncontrolled only: drop ids for rows that are gone. Controlled tables
     leave pruning to the parent. */
  useEffect(() => {
    if (isControlled) return;
    const cleaned = Array.from(selected).filter((id) => allIds.includes(id));
    if (cleaned.length !== selected.size) commit(new Set(cleaned));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [allIds.join("|")]);

  const toggle = (id) => {
    const next = new Set(selected);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    commit(next);
  };
  /* Select-all affects only the rows this table shows. */
  const hereSelected = allIds.filter((id) => selected.has(id)).length;
  const toggleAll = () => {
    const next = new Set(selected);
    if (hereSelected === allIds.length && allIds.length > 0)
      allIds.forEach((id) => next.delete(id));
    else allIds.forEach((id) => next.add(id));
    commit(next);
  };
  const allChecked = allIds.length > 0 && hereSelected === allIds.length;
  const someChecked = hereSelected > 0 && hereSelected < allIds.length;
  let counter = 0;

  const cellSx = {
    py: 0,
    height: 48,
    verticalAlign: "middle",
    borderColor: "divider",
  };
  /* No scenario has run yet: the runs column would be empty on every row — leave it out. */
  const allRows = parts
    .filter((b) => b.open !== false)
    .flatMap((b) => b.sections)
    .flatMap((g) => g.rows || []);
  const runsShown = !!historyOf && anyScenarioRan(allRows, historyOf);
  const columns = (runsShown ? COLUMNS : COLUMNS.filter((c) => c.id !== "runs"))
    .filter((c) => c.id !== "split" || (split && !readOnly))
    /* Read-only: no selection and no row menu. */
    .filter((c) => !readOnly || (c.id !== "select" && c.id !== "actions"))
    .flatMap((c) =>
      readOnly && c.id === "scenario"
        ? [
            c,
            {
              id: "result",
              label: result.label,
              w: result.w || 190,
              tip: result.tip,
            },
          ]
        : [
            readOnly && c.id === "subgoals"
              ? { ...c, tip: "Sub-goals this scenario is graded on" }
              : c,
          ],
    );
  /* Without the checkbox column the pinned # and Scenario move left. */
  const pinShift = readOnly ? 40 : 0;
  const pinLeft = (id) =>
    PIN_LEFT[id] != null ? PIN_LEFT[id] - pinShift : null;
  const labelOf = (c) => c.label;

  /* A batch's group label rows and scenario rows, under the shared header.
     Inside a batch of proposals the header already says where they came
     from and that they're proposed, so the rows don't repeat it. */
  const bodyOf = (secs, inProp) =>
    secs.map((section) => (
      <Fragment key={section.id}>
        {section.label && (
          <TableRow>
            <TableCell
              colSpan={columns.length}
              sx={{
                borderBottom: "1px solid",
                borderColor: "divider",
                py: 1,
                px: 2,
              }}
            >
              {/* Pinned like the identity columns, so a heading never scrolls out of view. */}
              <Stack
                direction="row"
                alignItems="center"
                spacing={1}
                sx={{
                  position: "sticky",
                  left: 16,
                  width: "fit-content",
                  maxWidth: 960,
                }}
              >
                <Typography
                  noWrap
                  sx={{ typography: "s2", fontWeight: 600, minWidth: 0 }}
                >
                  {section.label}
                </Typography>
                <Typography
                  sx={{
                    typography: "s3",
                    fontWeight: 600,
                    color: "text.tertiary",
                    fontVariantNumeric: "tabular-nums",
                    flexShrink: 0,
                  }}
                >
                  {section.rows.length}
                </Typography>
              </Stack>
            </TableCell>
          </TableRow>
        )}

        {section.rows.map((row) => {
          counter += 1;
          const idx = counter;
          const p = row.persona;
          const archived = !!archivedOf(row);
          /* The sub-goals it's graded on — a stored list (a generated or edited
                   scenario) wins, the same list a run scores, so the count before a
                   run is the denominator after it. */
          const goals =
            (row.subTasks?.length
              ? row.subTasks
              : subGoalsOfScenario(row, env, envState)) || [];
          const headline = row.summary || scenarioTitle(row.title) || row.name;
          const adm = admissionOf(row, env);
          const personaMeta = [p?.ageGroup, !p?.ageGroup && p?.role]
            .filter(Boolean)
            .join(" · ");
          const withLine = withLineOf(subActorsOf(row, callers, env));
          const opener = onOpenRow || onOpen;
          const open = opener ? () => opener(row) : undefined;
          const stop = (e) => e.stopPropagation();
          return (
            <TableRow
              key={row.id}
              hover
              className={selected.has(row.id) ? "scn-selected" : undefined}
              {...clickable(open, { role: "row" })}
              sx={{
                ...focusRing,
                cursor: open ? "pointer" : "default",
                ...(selected.has(row.id) && {
                  bgcolor: "action.selected",
                }),
                /* Archived rows stay listed, dimmed; the state and the actions keep full strength. */
                /* On the cell's content, so a pinned cell keeps its solid background. */
                ...(archived && { "& .scn-dim > *": { opacity: 0.45 } }),
              }}
            >
              {!readOnly && (
                <TableCell
                  padding="checkbox"
                  className="scn-pin scn-pin-0"
                  sx={{ ...cellSx, pl: 1.5 }}
                  onClick={stop}
                >
                  <Checkbox
                    size="small"
                    checked={selected.has(row.id)}
                    onChange={() => toggle(row.id)}
                    disabled={locked}
                    sx={selectableCheckboxSx}
                  />
                </TableCell>
              )}
              <TableCell
                className={`scn-pin ${readOnly ? "scn-pin-0" : "scn-pin-1"}`}
                sx={{
                  ...cellSx,
                  px: 1,
                  typography: "s3",
                  color: "text.tertiary",
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {idx}
              </TableCell>

              {/* SCENARIO — what it is, in words, and how many sub-goals
                        grade it. The id-style name is on hover and inside. */}
              <TableCell
                className={`scn-dim scn-pin ${readOnly ? "scn-pin-1" : "scn-pin-2"} scn-pin-last`}
                sx={cellSx}
              >
                <Stack
                  direction="row"
                  alignItems="center"
                  spacing={0.75}
                  sx={{ minWidth: 0 }}
                >
                  <Tooltip
                    arrow
                    enterDelay={400}
                    title={row.name && row.name !== headline ? row.name : ""}
                  >
                    <Typography
                      noWrap
                      sx={{
                        typography: "s2",
                        fontWeight: 500,
                        minWidth: 120,
                        flexShrink: 1,
                      }}
                    >
                      {headline}
                    </Typography>
                  </Tooltip>
                  {row.newTool && (
                    <Tooltip
                      arrow
                      title={
                        laterThanPinned(row, envVersion)
                          ? `Added when environment ${vl(row.addedInEnv)} learned ${row.newTool}. Runs on ${vl(envVersion)} leave it out.`
                          : `Added when environment ${vl(row.addedInEnv)} learned ${row.newTool}`
                      }
                    >
                      <Typography
                        noWrap
                        sx={{
                          typography: "s3",
                          color: "text.secondary",
                          flexShrink: 0,
                          px: 0.5,
                          border: "1px solid",
                          borderColor: "divider",
                          borderRadius: "4px",
                        }}
                      >
                        {laterThanPinned(row, envVersion)
                          ? `Needs environment ${vl(row.addedInEnv)}`
                          : "New"}
                      </Typography>
                    </Tooltip>
                  )}
                  {/* Where it came from — links back when there is somewhere to go. */}
                  {!(inProp && row.proposed) && (
                    <>
                      <SourceBadge
                        scenario={row}
                        env={env}
                        envState={envState}
                      />
                      <ProposedTag row={row} />
                    </>
                  )}
                  {!adm.admitted && (
                    <Tooltip arrow title={`Set aside — ${adm.reason}`}>
                      <Box sx={{ display: "flex", flexShrink: 0 }}>
                        <Iconify
                          icon="solar:shield-cross-bold"
                          width={14}
                          sx={{ color: "status.danger.fg" }}
                        />
                      </Box>
                    </Tooltip>
                  )}
                  {/* Not proved is a given for a proposal — it's
                            proved when it's added. */}
                  {stateOf &&
                    !row.proposed &&
                    (validatingIds?.has(row.id) ? (
                      <Tooltip
                        arrow
                        title="Validate is proving this scenario again — its state updates when it finishes"
                      >
                        <Typography
                          noWrap
                          sx={{
                            typography: "s3",
                            color: "text.tertiary",
                            flexShrink: 0,
                          }}
                        >
                          Validating
                        </Typography>
                      </Tooltip>
                    ) : (
                      <Box
                        onClick={stop}
                        sx={{ display: "inline-flex", flexShrink: 0 }}
                      >
                        <StatusCell state={stateOf(row)} />
                      </Box>
                    ))}
                </Stack>
                {/* Someone on the caller's side comes in (TH-8651). */}
                {withLine && (
                  <Typography
                    noWrap
                    title={withLine}
                    sx={{ typography: "s3", color: "text.tertiary" }}
                  >
                    {withLine}
                  </Typography>
                )}
              </TableCell>

              {/* SPLIT — train or test, RL environments only. */}
              {split && !readOnly && (
                <TableCell sx={cellSx}>
                  <SplitCell
                    side={archived ? null : split.of(row.id)}
                    lockTip={split.lockTip}
                    notIn={archived ? null : split.notIn}
                  />
                </TableCell>
              )}

              {/* RESULT — read-only mode's one extra column. */}
              {readOnly && (
                <TableCell sx={cellSx}>{result.render(row)}</TableCell>
              )}

              {/* TAGS — small quiet chips; the drawer edits them. */}
              {SHOW_TAGS && (
                <TableCell sx={cellSx}>
                  <TagChips
                    tags={(envState?.scenarioTags || []).filter((t) =>
                      (row.tagIds || []).includes(t.id),
                    )}
                  />
                </TableCell>
              )}

              {/* SUITES — a count chip that opens the list. */}
              <TableCell sx={cellSx} onClick={stop}>
                <SuiteCount
                  groups={(envState?.scenarioGroups || []).filter((g) =>
                    g.ids.includes(row.id),
                  )}
                  asList={!SHOW_TAGS}
                />
              </TableCell>

              {/* PERSONA — who calls, in one line. */}
              <TableCell className="scn-dim" sx={cellSx}>
                <Stack
                  direction="row"
                  alignItems="center"
                  spacing={0.5}
                  sx={{ minWidth: 0 }}
                >
                  {p?.libraryId != null && (
                    <Tooltip
                      arrow
                      title={
                        p.edited
                          ? "From the persona library, edited here"
                          : "From the persona library"
                      }
                    >
                      <Box sx={{ display: "flex", flexShrink: 0 }}>
                        <Iconify
                          icon="solar:users-group-rounded-linear"
                          width={14}
                          sx={{ color: "text.tertiary" }}
                        />
                      </Box>
                    </Tooltip>
                  )}
                  <Typography
                    noWrap
                    sx={{
                      typography: "s2",
                      color: "text.secondary",
                      minWidth: 0,
                    }}
                  >
                    {p?.name || "—"}
                    {personaMeta && (
                      <Box
                        component="span"
                        sx={{ color: "text.tertiary" }}
                      >{` · ${personaMeta}`}</Box>
                    )}
                  </Typography>
                </Stack>
              </TableCell>

              {/* SUB-GOALS — met in the latest run, of all. */}
              <TableCell align="right" sx={cellSx}>
                <SubGoalsCell
                  total={goals.length}
                  latest={latestOf ? latestOf(row) : null}
                  env={env}
                  envState={envState}
                />
              </TableCell>

              {/* REQUIREMENT — the must-pass badge; optional rows show nothing. */}
              <TableCell align="center" sx={cellSx} onClick={stop}>
                <MustPassBadge
                  row={row}
                  failingIn={failingInOf(row, latestOf)}
                  locked={locked || !!row.archived}
                  onToggle={
                    onStateAction && !readOnly
                      ? () => onStateAction("blocker", row, !row.critical)
                      : undefined
                  }
                />
              </TableCell>

              {/* LAST RUNS — how it's been doing (once there are runs). */}
              {runsShown && (
                <TableCell sx={cellSx}>
                  <RunDots
                    history={historyOf ? historyOf(row) : null}
                    version={currentVersionOf(row)}
                    current={currentRunVersions}
                    envLabel={vl}
                  />
                </TableCell>
              )}

              {/* BRIEF and PASSES WHEN — one line each, the whole text on hover. */}
              <TableCell className="scn-dim" sx={cellSx}>
                <OneLine text={briefLineOf(row)} />
              </TableCell>
              <TableCell className="scn-dim" sx={cellSx}>
                <OneLine
                  text={
                    row.expected || row.outcome
                      ? asSentence(row.expected || row.outcome)
                      : ""
                  }
                />
              </TableCell>

              {/* Every row action, in the ⋯ menu. */}
              {!readOnly && (
                <TableCell
                  align="right"
                  sx={{ ...cellSx, whiteSpace: "nowrap", pr: 1 }}
                  onClick={stop}
                >
                  <AddAction
                    row={row}
                    onAction={onStateAction}
                    locked={locked}
                  />
                  <RowMenu
                    row={row}
                    state={stateOf ? stateOf(row) : null}
                    archived={archived}
                    locked={locked}
                    onEdit={onEdit}
                    onStateAction={onStateAction}
                    onRemove={onRemove}
                  />
                </TableCell>
              )}
            </TableRow>
          );
        })}
      </Fragment>
    ));

  return (
    <Box
      ref={paneRef}
      sx={{
        overflow: "auto",
        /* Its own scroll area, so the header row can stay fixed above the rows. */
        maxHeight: "calc(100vh - 240px)",
        minHeight: 160,
      }}
    >
      {/* Wider than most panes, so it scrolls sideways; the checkbox, #
          and Scenario stay pinned so a row never loses its name. */}
      <Table
        size="small"
        sx={{
          minWidth: readOnly ? 1600 : 1580,
          tableLayout: "fixed",
          ...PINNED_SX,
        }}
      >
        <colgroup>
          {columns.map((c) => (
            <col key={c.id} style={c.w ? { width: c.w } : undefined} />
          ))}
        </colgroup>
        <TableHead>
          <TableRow>
            {columns.map((c) => (
              <TableCell
                key={c.id}
                align={c.align || (c.id === "actions" ? "right" : "left")}
                padding={c.id === "select" ? "checkbox" : "normal"}
                sx={{
                  typography: "s3",
                  fontWeight: 600,
                  color: "text.tertiary",
                  whiteSpace: "nowrap",
                  bgcolor: "background.paper",
                  borderBottom: "1px solid",
                  borderColor: "divider",
                  py: 1,
                  /* Fixed while the rows scroll; solid so nothing shows through. */
                  position: "sticky",
                  top: 0,
                  zIndex: 4,
                  ...(c.id === "select" && { pl: 1.5 }),
                  ...(c.id === "#" && { px: 1 }),
                  ...(pinLeft(c.id) != null && {
                    left: pinLeft(c.id),
                    zIndex: 5,
                  }),
                  ...(c.id === "result" &&
                    result.sort && { color: "text.primary" }),
                }}
                className={
                  pinLeft(c.id) != null
                    ? `scn-pin${c.id === "scenario" ? " scn-pin-last" : ""}`
                    : undefined
                }
              >
                {c.id === "select" ? (
                  <Checkbox
                    size="small"
                    checked={allChecked}
                    indeterminate={someChecked}
                    onChange={toggleAll}
                    disabled={locked}
                    sx={selectableCheckboxSx}
                  />
                ) : c.id === "result" && result.onSort ? (
                  /* The result column sorts: Broke first, or the reverse. */
                  <Tooltip arrow title={c.tip || ""}>
                    <Box
                      component="button"
                      type="button"
                      onClick={result.onSort}
                      aria-label={`Sort by ${c.label}`}
                      sx={{
                        ...focusRing,
                        display: "inline-flex",
                        alignItems: "center",
                        gap: 0.5,
                        p: 0,
                        border: 0,
                        bgcolor: "transparent",
                        font: "inherit",
                        color: "inherit",
                        cursor: "pointer",
                      }}
                    >
                      {labelOf(c)}
                      <Iconify
                        icon={
                          result.sort === "desc"
                            ? "solar:arrow-up-linear"
                            : "solar:arrow-down-linear"
                        }
                        width={12}
                      />
                    </Box>
                  </Tooltip>
                ) : c.tip ? (
                  <Tooltip arrow title={c.tip}>
                    <span>{labelOf(c)}</span>
                  </Tooltip>
                ) : (
                  labelOf(c)
                )}
              </TableCell>
            ))}
          </TableRow>
        </TableHead>

        <TableBody>
          {parts.map((part, partIdx) => (
            <Fragment key={part.id}>
              {part.header && (
                <TableRow>
                  <TableCell
                    colSpan={columns.length}
                    padding="none"
                    sx={{
                      p: 0,
                      borderBottom: "1px solid",
                      borderColor: "divider",
                      ...(partIdx > 0 && {
                        borderTop: "1px solid",
                        borderTopColor: "divider",
                      }),
                    }}
                  >
                    <Box
                      sx={{
                        position: "sticky",
                        left: 0,
                        width: paneW || "100%",
                        maxWidth: "100%",
                      }}
                    >
                      {part.header}
                    </Box>
                  </TableCell>
                </TableRow>
              )}
              {part.open !== false && bodyOf(part.sections, part.inProposal)}
            </Fragment>
          ))}
        </TableBody>
      </Table>
    </Box>
  );
}

ScenarioTable.propTypes = {
  inProposal: PropTypes.bool,
  batches: PropTypes.array,
  rows: PropTypes.array,
  rowHeight: PropTypes.string,
  groups: PropTypes.array,
  env: PropTypes.object,
  envState: PropTypes.object,
  envVersion: PropTypes.string,
  onEdit: PropTypes.func,
  onRemove: PropTypes.func,
  onHideGroup: PropTypes.func,
  selectedIds: PropTypes.array,
  onSelectionChange: PropTypes.func,
  locked: PropTypes.bool,
  result: PropTypes.object,
  onOpenRow: PropTypes.func,
  split: PropTypes.object,
};

/* A cell's text on one line; the whole of it on hover. */
/* Tags as small chips: the first two, then "+N". */
function TagChips({ tags }) {
  if (!tags.length)
    return (
      <Typography sx={{ typography: "s2", color: "text.disabled" }}>
        —
      </Typography>
    );
  return (
    <Tooltip
      arrow
      enterDelay={400}
      title={
        <Box sx={{ maxWidth: 420 }}>{tags.map((t) => t.name).join(", ")}</Box>
      }
    >
      <Stack
        direction="row"
        spacing={0.5}
        sx={{ minWidth: 0, overflow: "hidden" }}
      >
        {tags.slice(0, 1).map((t) => (
          <Box
            key={t.id}
            sx={{
              display: "inline-flex",
              alignItems: "center",
              gap: 0.5,
              px: 0.75,
              height: 20,
              borderRadius: "4px",
              border: "1px solid",
              borderColor: "divider",
              typography: "s3",
              color: "text.secondary",
              whiteSpace: "nowrap",
              minWidth: 0,
              maxWidth: 104,
              overflow: "hidden",
              textOverflow: "ellipsis",
            }}
          >
            <Box
              sx={{
                width: 6,
                height: 6,
                borderRadius: "50%",
                bgcolor: t.color,
                flexShrink: 0,
              }}
            />
            {t.name}
          </Box>
        ))}
        {tags.length > 1 && (
          <Typography
            sx={{
              typography: "s3",
              color: "text.tertiary",
              alignSelf: "center",
            }}
          >{`+${tags.length - 1}`}</Typography>
        )}
      </Stack>
    </Tooltip>
  );
}
TagChips.propTypes = { tags: PropTypes.array.isRequired };

/* "3 suites" as a chip; its popover lists them with their versions. */
function SuiteCount({ groups, asList }) {
  const [anchor, setAnchor] = useState(null);
  if (!groups.length)
    return (
      <Typography sx={{ typography: "s2", color: "text.disabled" }}>
        —
      </Typography>
    );
  if (asList)
    return <OneLine text={groups.map((g) => `▸ ${g.name}`).join(" · ")} />;
  return (
    <>
      <Box
        component="button"
        type="button"
        onClick={(e) => setAnchor(e.currentTarget)}
        sx={{
          all: "unset",
          cursor: "pointer",
          display: "inline-flex",
          alignItems: "center",
          gap: 0.5,
          px: 0.75,
          height: 20,
          borderRadius: "4px",
          border: "1px solid",
          borderColor: "divider",
          typography: "s3",
          color: "text.secondary",
          whiteSpace: "nowrap",
          "&:hover": { bgcolor: "action.hover" },
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "primary.main",
          },
        }}
      >
        <Iconify icon="solar:folder-2-linear" width={12} />
        {`${groups.length} suite${groups.length === 1 ? "" : "s"}`}
      </Box>
      <Popover
        open={!!anchor}
        anchorEl={anchor}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        slotProps={{ paper: { sx: { p: 1, minWidth: 200, mt: 0.5 } } }}
      >
        {groups.map((g) => (
          <Stack key={g.id} direction="row" spacing={2} sx={{ py: 0.25 }}>
            <Typography sx={{ typography: "s2", flex: 1 }}>{g.name}</Typography>
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {`v${g.version || 1}`}
            </Typography>
          </Stack>
        ))}
      </Popover>
    </>
  );
}
SuiteCount.propTypes = {
  groups: PropTypes.array.isRequired,
  asList: PropTypes.bool,
};

function OneLine({ text }) {
  if (!text)
    return (
      <Typography sx={{ typography: "s2", color: "text.disabled" }}>
        —
      </Typography>
    );
  return (
    <Tooltip
      arrow
      enterDelay={400}
      title={<Box sx={{ maxWidth: 420 }}>{text}</Box>}
    >
      <Typography
        noWrap
        sx={{ typography: "s2", color: "text.secondary", minWidth: 0 }}
      >
        {text}
      </Typography>
    </Tooltip>
  );
}
OneLine.propTypes = { text: PropTypes.string };
