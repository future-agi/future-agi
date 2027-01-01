import React, {
  useCallback,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import IconButton from "@mui/material/IconButton";
import LinearProgress from "@mui/material/LinearProgress";
import Link from "@mui/material/Link";
import ListItemIcon from "@mui/material/ListItemIcon";
import Menu from "@mui/material/Menu";
import MenuItem from "@mui/material/MenuItem";
import Skeleton from "@mui/material/Skeleton";
import Stack from "@mui/material/Stack";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import { enqueueSnackbar } from "notistack";
import { useSearchParams } from "react-router-dom";

import Iconify from "src/components/iconify";
import MetricStrip from "src/components/metric-strip";
import Section from "src/components/section";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import {
  moneySign,
  subtractMoneyValues,
} from "src/sections/common/format/money";
import { getInlineActionErrorMessage } from "src/utils/errorUtils";

import { useAnalyticsOverview } from "../analytics/hooks/useAnalyticsOverview";
import {
  GatewayEmptyState,
  GatewayGrid,
  GatewayPageFrame,
  GatewayStatusChip,
  InfoHint,
} from "../components/frame";
import ConfirmDialog from "../components/ConfirmDialog";
import EventTime from "../components/EventTime";
import { EVENT_TIME_CELL_STYLE } from "../utils/eventTime";
import GatewayAdminOnly from "../components/GatewayAdminOnly";
import { useGatewayContext } from "../context/useGatewayContext";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import {
  useGatewayConfig,
  useRemoveBudget,
} from "../providers/hooks/useGatewayConfig";
import CostTotal from "../components/CostTotal";
import {
  cleanCost,
  formatCost,
  formatCount,
  formatCostUpperBound,
  formatDateTime,
  roundAverageCost,
} from "../utils/formatters";
import { overviewCost, val } from "../utils/analyticsHelpers";
import useCardLayout from "../components/useCardLayout";
import StackedCardsSkeleton from "../components/StackedCardsSkeleton";
import BudgetCards from "./BudgetCards";
import BudgetEnforcementCard from "./BudgetEnforcementCard";
import {
  PERIOD_LABEL,
  PERIOD_RESET,
  budgetNextReset,
  budgetRows,
  budgetsEnabled,
  orgBudgetPeriod,
  savedAtMs,
  spendPeriods,
  tagBudgetWaits,
  waitingTagWords,
  modelLimitsIdle,
} from "./budgetLevels";
import {
  formatAbsoluteReset,
  formatResetCountdown,
} from "../utils/resetWindow";
import { useBudgetSpend } from "./hooks/useBudgetSpend";
import SetBudgetDialog from "./SetBudgetDialog";
import BudgetCapDeepLink from "./BudgetCapDeepLink";

// How much of a limit the period's spend has used, whole percent down, so
// a limit is never shown as reached before it is.
function usedText(spend, limit) {
  const used = (spend / limit) * 100;
  if (spend > 0 && used < 1) return "Under 1% used";
  return `${Math.floor(used)}% used`;
}

// Spend past a limit that blocks or throttles: the gateway checks each
// request against the spend recorded before it and adds the request's own
// spend after it completes, so the request that crosses the limit still runs
// and the ones after it are stopped.
function pastLimitText(row) {
  if (!row?.budgetsOn || row.overriddenBy || row.group !== "org") return null;
  if (typeof row.spend !== "number" || !(row.limit > 0)) return null;
  if (row.spend <= row.limit) return null;
  const later =
    row.action === "block"
      ? "blocked"
      : row.action === "throttle"
        ? "throttled"
        : null;
  if (!later) return null;
  return `Spend is checked before each request, so the one that crossed the limit still ran. Later ones are ${later}.`;
}

// Exact amount spend is past the limit (e.g. "$240.50 over"), computed with
// decimal subtraction so binary floats never leak noise digits.
function overLimitText(spend, limit) {
  if (typeof spend !== "number" || !(limit > 0) || spend <= limit) return null;
  const over = subtractMoneyValues(cleanCost(spend), cleanCost(limit));
  if (!over || moneySign(over) !== 1) return null;
  const formatted = formatCost(over);
  return formatted && formatted !== "—" ? `${formatted} over` : null;
}

// An active organization budget whose spend exceeds its limit: switched-off
// and overridden budgets do not show the over amount, warn-only budgets do.
const isOverLimit = (row) =>
  Boolean(row?.budgetsOn) &&
  !row?.overriddenBy &&
  row?.group === "org" &&
  Boolean(overLimitText(row.spend, row.limit));

// A tag budget from before the gateway counted every request with its tag. Only
// who can save it reads how to change that.
function waitingTagText(row) {
  if (!row?.waitsForSave) return null;
  if (modelLimitsIdle(row.entry)) {
    const idle =
      "Its model limits do not apply yet, because it has no limit of its own.";
    return row.canEdit ? `${idle} Let them apply in Org config.` : idle;
  }
  const { holdsNow, hold, held } = waitingTagWords(row.name, row.action);
  return row.canEdit
    ? `${holdsNow}. Let it ${hold} all in Org config.`
    : `${holdsNow}, and not ${held} yet.`;
}

// The average is as well known as the total it comes from: unknown when no
// request had a price, a floor when some had none, marked when estimated.
function AverageCost({ overview }) {
  const { value, requests, ...pricing } = overviewCost(overview);
  const count = Number(requests);
  const priced = count - (Number(pricing.unpriced) || 0);
  if (value == null || !(priced > 0)) {
    return <CostTotal value={null} requests={requests} {...pricing} />;
  }
  return (
    <CostTotal
      value={roundAverageCost(Number(value) / priced)}
      requests={requests}
      of="average"
      {...pricing}
    />
  );
}
AverageCost.propTypes = { overview: PropTypes.object.isRequired };

const HIDDEN_SPEND = "Only an Owner or Admin sees the spend";

const levelCount = (n) => `${n} ${n === 1 ? "level" : "levels"}`;

// A level that is not in force gets a taller row, so its warning wraps and
// shows in full; so does one whose spend is past its limit, for the line
// saying why.
// A pair of amounts that wrapped to two lines adds one more line (s2 is 16px).
const AMOUNTS_LINE = 16;
// The "$X over" line under the bar (s3 at 1.3 line height plus the gap).
const OVER_LIMIT_LINE = 20;
// What a waiting tag budget does (waitingTagText): up to five lines.
const WAITING_LINES = 76;
const BASE_ROW = ROW_HEIGHT.twoLine;
// The "Save it again" advice of a level that was never enforced wraps once more.
const SAVE_AGAIN_LINES = 32;
const rowHeightOf = (row) =>
  (row?.overriddenBy || row?.keyNotFound ? BASE_ROW + 20 : BASE_ROW) +
  (row?.saveAgain ? SAVE_AGAIN_LINES : 0) +
  (isOverLimit(row) ? OVER_LIMIT_LINE : 0) +
  (row?.inFlightHoldUsd > 0 ? OVER_LIMIT_LINE : 0) +
  (row?.waitsForSave ? WAITING_LINES : 0) +
  (pastLimitText(row) && !row.waitsForSave ? 48 : 0) +
  (row?.amountsWrapped ? AMOUNTS_LINE : 0);

// The organization's budget period (the period a Set budget save counts
// over) and when it starts again.
function orgPeriodText(period) {
  const label = PERIOD_LABEL[period] || period;
  const reset = PERIOD_RESET[period];
  return reset
    ? `Organization period: ${label}. ${reset}.`
    : `Organization period: ${label}.`;
}

// How long until a period starts again, with the viewer's own local time on
// hover. Nothing for a total, which never resets.
function ResetCountdown({ period, resetsAt = null }) {
  const next = resetsAt || budgetNextReset(period);
  const countdown = formatResetCountdown(next);
  if (!countdown) return null;
  return (
    <Tooltip title={formatAbsoluteReset(next)}>
      <Box component="span" data-testid="budget-reset-countdown">
        {countdown}
      </Box>
    </Tooltip>
  );
}
ResetCountdown.propTypes = {
  period: PropTypes.string,
  resetsAt: PropTypes.string,
};

// What the gateway does at a level's limit (agentcc-gateway plugins/budget):
// block with a 429, log a warning, or past the limit allow only the set
// number of requests a minute, counted on each gateway replica.
function actionChip(row) {
  if (row.waitsForSave && modelLimitsIdle(row.entry))
    return { tone: "neutral", label: "Does not apply yet" };
  const part = row.waitsForSave && waitingTagWords(row.name, row.action).chip;
  if (row.action === "block") return { tone: "error", label: part || "Blocks" };
  if (row.action === "throttle")
    return { tone: "warning", label: part || "Throttles" };
  return { tone: "neutral", label: "Warns" };
}

function throttleText(row) {
  const rpm = row.throttleRpm ?? 1;
  return `${rpm} ${rpm === 1 ? "request" : "requests"} a minute per gateway replica past the limit`;
}

// Of the Organization and Hard Limit budgets, the gateway enforces the one
// saved last (budgetLevels.orgEntryInForce); the other says so. A key budget
// whose key was deleted or renamed holds nothing either.
function notInForceText(row) {
  if (row.keyNotFound) return "Not in force: no key has this name or ID.";
  if (!row.overriddenBy) return null;
  if (row.saveAgain) {
    return `Not in force: the ${row.overriddenBy} budget is enforced instead. Save it again to enforce this one.`;
  }
  return row.laterSave
    ? `Not in force: the later ${row.overriddenBy} save is enforced instead.`
    : `Not in force: the ${row.overriddenBy} budget is enforced instead.`;
}

// AG Grid cells are block boxes; custom cells centre their content.
const Cell = ({ children }) => (
  <Box sx={{ display: "flex", alignItems: "center", height: 1, minWidth: 0 }}>
    {children}
  </Box>
);
Cell.propTypes = { children: PropTypes.node };

function BudgetCell({ data }) {
  const notInForce = notInForceText(data);
  return (
    <Stack
      justifyContent="center"
      data-testid={`budget-row-${data.id}`}
      sx={{ lineHeight: 1.2, height: 1, minWidth: 0 }}
    >
      <Typography typography="s1" noWrap>
        {data.label}
      </Typography>
      {notInForce ? (
        // Grid cells do not wrap by default; this warning wraps in its
        // taller row.
        <Typography
          typography="s3"
          color="status.warning.fg"
          sx={{ whiteSpace: "normal" }}
        >
          {notInForce}
        </Typography>
      ) : (
        data.entry?.description && (
          <Typography typography="s3" color="text.secondary" noWrap>
            {data.entry.description}
          </Typography>
        )
      )}
    </Stack>
  );
}
BudgetCell.propTypes = { data: PropTypes.object };

const AlertAtCell = ({ value }) => (
  <Cell>{value == null ? "—" : `${value}%`}</Cell>
);
AlertAtCell.propTypes = { value: PropTypes.number };

// The level's period and when it starts again (UTC).
function PeriodCell({ data }) {
  const reset = PERIOD_RESET[data.period];
  return (
    <Stack justifyContent="center" sx={{ height: 1, minWidth: 0 }}>
      <Stack direction="row" alignItems="baseline" gap={0.75}>
        <Typography typography="s2" noWrap>
          {PERIOD_LABEL[data.period] || data.period}
        </Typography>
        <Typography typography="s3" color="text.secondary" noWrap>
          <ResetCountdown period={data.period} resetsAt={data.resetsAt} />
        </Typography>
      </Stack>
      {reset && (
        <Typography typography="s3" color="text.secondary" noWrap title={reset}>
          {reset}
        </Typography>
      )}
    </Stack>
  );
}
PeriodCell.propTypes = { data: PropTypes.object };

// When the Set budget dialog last saved the level (its saved_at), as a ruled
// event time in the viewer's zone.
// Levels set in Org config carry no save time.
function SavedCell({ data }) {
  if (data.savedAtMs == null) {
    return (
      <Cell>
        <Typography typography="s2" color="text.secondary">
          —
        </Typography>
      </Cell>
    );
  }
  return (
    <Cell>
      <Typography typography="s2">
        <EventTime value={data.savedAtMs} />
      </Typography>
    </Cell>
  );
}
SavedCell.propTypes = { data: PropTypes.object };

// The "spent / limit" pair. It wraps at the separator, never inside an
// amount, and says to the grid (onWrap) when it took two lines so the row can
// grow to hold them.
function AmountsPair({ id, spentText, limitText, onWrap }) {
  const ref = useRef(null);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el || !onWrap) return undefined;
    const measure = () => {
      const lineHeight = parseFloat(getComputedStyle(el).lineHeight) || 16;
      onWrap(id, el.getBoundingClientRect().height > lineHeight * 1.5);
    };
    measure();
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, [id, onWrap, spentText, limitText]);
  return (
    <Typography
      ref={ref}
      typography="s2"
      title={`${spentText} / ${limitText}`}
      sx={{ whiteSpace: "normal" }}
    >
      <Box component="span" sx={{ whiteSpace: "nowrap" }}>
        {spentText}
      </Box>
      {" / "}
      <Box component="span" sx={{ whiteSpace: "nowrap" }}>
        {limitText}
      </Box>
    </Typography>
  );
}
AmountsPair.propTypes = {
  id: PropTypes.string,
  spentText: PropTypes.string,
  limitText: PropTypes.string,
  onWrap: PropTypes.func,
};

// An organization-level row: the org's spend for the level's period from
// the request logs (GET /agentcc/spend-summary/) against its limit. A tag's
// spend is the gateway's own count. A team, user or key level is counted by
// the gateway only, and so is a tag whose spend is not known.
function UsedCell({ data, context }) {
  const limitText =
    data.limit > 0 ? formatCostUpperBound(data.limit) : "No limit";
  const waiting = waitingTagText(data);
  if (
    data.spendHidden ||
    (data.group !== "org" && typeof data.spend !== "number")
  ) {
    // A gateway without a shared store counts from its own start on.
    const counted = data.countsSince
      ? `Counted by the gateway since ${formatDateTime(data.countsSince)}, when it started`
      : "Counted by the gateway";
    const who = data.spendHidden ? HIDDEN_SPEND : counted;
    return (
      <Cell>
        <Typography
          typography="s2"
          color="text.secondary"
          sx={{ whiteSpace: "normal" }}
        >
          {data.limit > 0 ? `${who} · limit ${limitText}` : `${who} · No limit`}
          {waiting && ` · ${waiting}`}
        </Typography>
      </Cell>
    );
  }
  if (data.spendLoading) {
    return (
      <Cell>
        <Skeleton width={120} />
      </Cell>
    );
  }
  const known = typeof data.spend === "number";
  const spentText = known
    ? formatCost(data.spend)
    : data.spendFailed
      ? "Spend unavailable"
      : "—";
  const used = known && data.limit > 0 ? (data.spend / data.limit) * 100 : 0;
  const pastLimit = pastLimitText(data);
  const overText = isOverLimit(data)
    ? overLimitText(data.spend, data.limit)
    : null;
  // The amounts get the cell's whole width (a sub-cent pair is long) and wrap
  // at the separator when they do not fit; the share used sits beside the bar.
  return (
    <Stack justifyContent="center" gap={0.5} sx={{ height: 1, minWidth: 0 }}>
      <AmountsPair
        id={data.id}
        spentText={spentText}
        limitText={limitText}
        onWrap={context?.onAmountsWrap}
      />
      <Stack direction="row" alignItems="center" gap={1} sx={{ minWidth: 0 }}>
        <LinearProgress
          variant="determinate"
          value={Math.max(0, Math.min(used, 100))}
          // Neutral until the spend nears the limit: colour means status.
          color={used >= 90 ? "error" : used >= 70 ? "warning" : "inherit"}
          sx={{
            flex: 1,
            minWidth: 0,
            height: 6,
            borderRadius: 3,
            ...(used < 70 && { color: "text.secondary" }),
          }}
          aria-label={known ? `${used.toFixed(1)}% used` : "Spend not known"}
        />
        {known && data.limit > 0 && (
          <Typography
            typography="s3"
            color="text.secondary"
            noWrap
            sx={{ flexShrink: 0 }}
          >
            {usedText(data.spend, data.limit)}
          </Typography>
        )}
      </Stack>
      {data.inFlightHoldUsd > 0 && (
        <Typography typography="s3" color="text.secondary" noWrap>
          {`+$${data.inFlightHoldUsd.toFixed(4)} held in flight`}
        </Typography>
      )}
      {overText && (
        <Typography
          typography="s3"
          color="status.danger.fg"
          sx={{ whiteSpace: "normal", lineHeight: 1.3 }}
        >
          {overText}
        </Typography>
      )}
      {(pastLimit || waiting) && (
        <Typography
          typography="s3"
          color="text.secondary"
          sx={{ whiteSpace: "normal", lineHeight: 1.3 }}
        >
          {pastLimit || waiting}
        </Typography>
      )}
    </Stack>
  );
}
UsedCell.propTypes = { data: PropTypes.object, context: PropTypes.object };

function ActionCell({ data }) {
  const chip = actionChip(data);
  return (
    <Stack justifyContent="center" gap={0.25} sx={{ height: 1, minWidth: 0 }}>
      <Box sx={{ overflow: "hidden" }} title={chip.label}>
        <GatewayStatusChip tone={chip.tone} label={chip.label} />
      </Box>
      {data.action === "throttle" && (
        <Typography
          typography="s3"
          color="text.secondary"
          noWrap
          title={throttleText(data)}
        >
          {throttleText(data)}
        </Typography>
      )}
    </Stack>
  );
}
ActionCell.propTypes = { data: PropTypes.object };

// Setting and removing a budget are Owner or Admin only: for anyone else
// the controls show disabled and say why. Team, user, key and tag levels
// are edited in Org config > Budgets.
function RowActions({ data, context }) {
  if (data.group !== "org") {
    return (
      <Cell>
        <Link
          color="text.link"
          component={RouterLink}
          href={context.budgetEditorHref}
          typography="s2"
          underline="hover"
          sx={{ whiteSpace: "nowrap" }}
        >
          {context.canEdit ? "Edit in Org config" : "View in Org config"}
        </Link>
      </Cell>
    );
  }
  return <RowMenu data={data} context={context} />;
}

// An organization level's ⋯ menu: Edit and Remove, disabled (not hidden)
// when they don't apply. For anyone but an Owner or Admin the menu button is
// disabled and says why.
function RowMenu({ data, context }) {
  const [anchor, setAnchor] = useState(null);
  const { canEdit } = context;
  const canEditLevel =
    data.level === "org_limit" || data.level === "hard_limit";
  const run = (onClick) => {
    setAnchor(null);
    onClick(data);
  };
  return (
    <Stack direction="row" alignItems="center" sx={{ height: 1 }}>
      <GatewayAdminOnly allowed={canEdit}>
        <IconButton
          size="small"
          aria-label={`Actions for budget ${data.level}`}
          aria-haspopup="menu"
          disabled={!canEdit}
          onClick={(event) => setAnchor(event.currentTarget)}
        >
          <Iconify icon="solar:menu-dots-bold" width={16} />
        </IconButton>
      </GatewayAdminOnly>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        <MenuItem
          aria-label={`Edit budget ${data.level}`}
          disabled={!canEditLevel}
          onClick={() => run(context.onEdit)}
        >
          <ListItemIcon>
            <Iconify icon="solar:pen-linear" width={16} />
          </ListItemIcon>
          Edit
        </MenuItem>
        <MenuItem
          aria-label={`Remove budget ${data.level}`}
          disabled={!data.removable}
          onClick={() => run(context.onRemove)}
        >
          <ListItemIcon>
            <Iconify icon="solar:trash-bin-trash-linear" width={16} />
          </ListItemIcon>
          Remove
        </MenuItem>
      </Menu>
    </Stack>
  );
}
RowMenu.propTypes = { data: PropTypes.object, context: PropTypes.object };
RowActions.propTypes = { data: PropTypes.object, context: PropTypes.object };

// One card's lines below 640px: the not-in-force warning, the period, the
// spent / limit with its bar, then when the level was last saved.
function BudgetCardMeta({ data }) {
  const notInForce = notInForceText(data);
  const reset = PERIOD_RESET[data.period];
  return (
    <>
      {notInForce && (
        <Typography
          typography="s3"
          color="status.warning.fg"
          sx={{ whiteSpace: "normal" }}
        >
          {notInForce}
        </Typography>
      )}
      <Typography typography="s3" color="text.secondary">
        {`${PERIOD_LABEL[data.period] || data.period}${reset ? ` · ${reset}` : ""}`}
      </Typography>
      <Typography typography="s3" color="text.secondary">
        <ResetCountdown period={data.period} resetsAt={data.resetsAt} />
      </Typography>
      <UsedCell data={data} />
      {data.action === "throttle" && (
        <Typography typography="s3" color="text.secondary">
          {throttleText(data)}
        </Typography>
      )}
      {data.savedAtMs != null && (
        <Typography typography="s3" color="text.secondary">
          Last saved <EventTime value={data.savedAtMs} />
        </Typography>
      )}
    </>
  );
}
BudgetCardMeta.propTypes = { data: PropTypes.object };

const COLUMNS = [
  {
    field: "label",
    headerName: "Budget",
    minWidth: 160,
    flex: 1.5,
    cellRenderer: BudgetCell,
  },
  {
    field: "period",
    headerName: "Period",
    minWidth: 185,
    flex: 1,
    cellRenderer: PeriodCell,
  },
  {
    colId: "used",
    headerName: "Spent / limit",
    // Wider shares than the Budget name needs: an amount pair can be long.
    minWidth: 170,
    flex: 1.5,
    sortable: false,
    cellRenderer: UsedCell,
  },
  {
    field: "action",
    headerName: "At the limit",
    minWidth: 130,
    flex: 0.9,
    cellRenderer: ActionCell,
  },
  {
    field: "alertThreshold",
    headerName: "Alert at",
    minWidth: 80,
    flex: 0.4,
    cellRenderer: AlertAtCell,
  },
  {
    field: "savedAtMs",
    headerName: "Last saved",
    headerTooltip:
      "When Set budget last saved this level. Levels set in Org config show a dash.",
    minWidth: 130,
    flex: 0.7,
    // The ruled time breaks over two lines when it must, never an ellipsis.
    cellStyle: EVENT_TIME_CELL_STYLE,
    cellRenderer: SavedCell,
  },
  {
    colId: "actions",
    headerName: "",
    // A fixed width: a pinned column with flex takes a share of the whole
    // grid, which pushed the other columns into a sideways scroll at 1280.
    // Wide enough for "Edit in Org config" on one line.
    width: 136,
    minWidth: 136,
    // The ⋯ menu stays in view when the columns scroll sideways.
    pinned: "right",
    sortable: false,
    resizable: false,
    cellRenderer: RowActions,
  },
];

// Budgets: every spending limit the organization set (the organization, its
// teams, users, keys and tags), what each organization-level budget has
// spent in its period, and what the gateway does at the limit. The budgets
// switch, and whether this gateway enforces budgets at all, come first
// (BudgetEnforcementCard); then the levels with their period, the notes on
// where their spend comes from, and last the organization's spend of the
// last 30 days.
export default function BudgetRBACSection() {
  const { canEdit } = useGatewayAdmin();
  const { gatewayId } = useGatewayContext();
  const [searchParams] = useSearchParams();
  // Keep any org/gateway context in the URL; the existing providers remain
  // authoritative. Opening the editor never changes the selected workspace.
  const budgetEditorParams = new URLSearchParams(searchParams);
  budgetEditorParams.set("tab", "org-config");
  budgetEditorParams.set("section", "budgets");
  const budgetEditorHref = `${paths.dashboard.gateway.settings}?${budgetEditorParams}`;
  const {
    data: config,
    isLoading,
    error,
    refetch,
  } = useGatewayConfig(gatewayId, { meta: { errorHandled: true } });
  const removeBudget = useRemoveBudget();
  const [dialog, setDialog] = useState(null);
  // The budget a row's Remove asked to remove, until the user confirms.
  const [removeTarget, setRemoveTarget] = useState(null);
  const [removeOpen, setRemoveOpen] = useState(false);
  const [removeError, setRemoveError] = useState("");
  const removeWarning = removeBudget.error?.savedButNotApplied
    ? removeBudget.error.message
    : "";
  const askRemove = (target) => {
    setRemoveTarget(target);
    setRemoveOpen(true);
  };
  const [removedLevels, setRemovedLevels] = useState(() => new Set());

  const storedBudgets = config?.budgets;
  const effectiveOrgBudget = config?.effective_org_budget;
  const waitingTags = config?.waiting_tag_budgets;
  const keyMatches = config?.budget_key_matches;
  const rows = useMemo(
    () =>
      budgetRows(storedBudgets, { effectiveOrgBudget }).filter(
        (r) => !removedLevels.has(r.level),
      ),
    [storedBudgets, effectiveOrgBudget, removedLevels],
  );
  const periods = useMemo(
    () => spendPeriods(rows, { withTags: canEdit }),
    [rows, canEdit],
  );
  const spend = useBudgetSpend(periods);

  // The last 30 days of the org's requests (start only: the overview read
  // takes no gateway id).
  const monthAgo = useMemo(
    () => new Date(Date.now() - 30 * 24 * 60 * 60 * 1000).toISOString(),
    [],
  );
  const {
    data: month,
    isLoading: monthLoading,
    isError: monthFailed,
    isFetching: monthFetching,
    refetch: refetchMonth,
  } = useAnalyticsOverview(
    { start: monthAgo },
    { meta: { errorHandled: true } },
  );
  const monthFigure = (read) => {
    if (month) return read(month);
    return monthLoading ? <Skeleton width={64} /> : "—";
  };

  // The rows whose spent / limit pair wrapped to two lines, as the cells
  // measure them; state only changes when a row's answer does.
  const [wrappedRows, setWrappedRows] = useState(() => new Set());
  const onAmountsWrap = useCallback((rowId, wrapped) => {
    setWrappedRows((prev) => {
      if (prev.has(rowId) === wrapped) return prev;
      const next = new Set(prev);
      if (wrapped) next.add(rowId);
      else next.delete(rowId);
      return next;
    });
  }, []);

  const budgetsOn = budgetsEnabled(storedBudgets);
  const gridRows = useMemo(
    () =>
      rows.map((row) => {
        const read = spend.data?.[row.period];
        const spentBy = {
          org: canEdit ? read?.total_spend : read?.organization_spend,
          tags: read?.tag_spend?.[row.name],
        };
        const spent = spentBy[row.group];
        const keyMatch = row.group === "keys" ? keyMatches?.[row.name] : null;
        return {
          ...row,
          label:
            keyMatch?.matched && keyMatch.key_name
              ? `Key ${keyMatch.key_name}`
              : row.label,
          spend: typeof spent === "number" ? spent : null,
          // Only from a server that reports the gateway's live figures.
          resetsAt: read?.resets_at || null,
          inFlightHoldUsd:
            row.group === "org" ? Number(read?.in_flight_hold_usd) || 0 : 0,
          // A member's answer without the organization's spend: never a zero.
          spendHidden:
            row.group === "org" &&
            !canEdit &&
            Boolean(read) &&
            typeof spent !== "number",
          countsSince:
            row.group === "tags" ? read?.tag_spend_since?.[row.name] : null,
          waitsForSave:
            row.group === "tags" &&
            tagBudgetWaits(row.name, row.entry, waitingTags),
          keyNotFound: keyMatch?.matched === false,
          // The flags cover every period; a period that answered is neither.
          spendLoading: row.group === "org" && spend.isLoading && !read,
          spendFailed: row.group === "org" && spend.isError && !read,
          canEdit,
          amountsWrapped: wrappedRows.has(row.id),
          savedAtMs: savedAtMs(row.entry),
          budgetsOn,
        };
      }),
    [
      rows,
      spend.data,
      spend.isLoading,
      spend.isError,
      budgetsOn,
      canEdit,
      wrappedRows,
      waitingTags,
      keyMatches,
    ],
  );
  const spendHidden = gridRows.some((row) => row.spendHidden);
  const showsOrgSpend = gridRows.some(
    (row) => row.group === "org" && !row.spendHidden,
  );
  const showsTagSpend = gridRows.some(
    (row) => row.group === "tags" && row.spend !== null,
  );
  const hasOtherLevel = rows.some((row) => row.group !== "org");
  const hasBlockingLevel = rows.some((row) => row.action === "block");
  const orgPeriod = orgBudgetPeriod(storedBudgets);

  // Optimistic: the row goes at once and comes back if the remove fails.
  const remove = (row) => {
    setRemoveError("");
    setRemovedLevels((prev) => new Set([...prev, row.level]));
    removeBudget.mutate(
      { gatewayId, level: row.level },
      {
        onSuccess: () =>
          enqueueSnackbar(`${row.label} budget removed`, {
            variant: "success",
          }),
        onError: (failure) => {
          setRemoveError(
            getInlineActionErrorMessage(
              failure,
              `Couldn't remove the ${row.label} budget. Try again.`,
              { allowPermissionDenied: true },
            ),
          );
          // useRemoveBudget toasts the failure with the server's reason.
        },
        // The write hook awaits its config refresh before settling. Never
        // keep a level excluded after that mutation: it may be created again.
        onSettled: () => {
          setRemovedLevels((prev) => {
            const next = new Set(prev);
            next.delete(row.level);
            return next;
          });
        },
      },
    );
  };

  // The dialog edits an Organization or Hard Limit budget with its stored
  // entry, so a save keeps its threshold, action and throttle rate.
  const edit = (row) =>
    setDialog({
      budget: {
        ...(row.entry || {}),
        level: row.level,
        limit: row.limit,
        alert_threshold: row.alertThreshold,
        on_exceed: row.action,
      },
    });

  // D2: while the list is empty the action lives in the empty tile.
  const listEmpty = !isLoading && !error && gridRows.length === 0;
  const frame = (content) => (
    <GatewayPageFrame
      adminNotice
      title="Budgets"
      description="Spending limits and what the gateway does when one is reached."
      actions={
        listEmpty ? undefined : (
          <GatewayAdminOnly allowed={canEdit}>
            <Button
              variant="contained"
              color="primary"
              onClick={() => setDialog({ budget: null })}
              disabled={!canEdit || !gatewayId}
            >
              Set budget
            </Button>
          </GatewayAdminOnly>
        )
      }
    >
      <BudgetCapDeepLink />
      {content}
      <SetBudgetDialog
        open={dialog !== null}
        onClose={() => setDialog(null)}
        gatewayId={gatewayId}
        budget={dialog?.budget || null}
        period={orgPeriod}
        storedBudgets={storedBudgets}
        budgetEditorHref={budgetEditorHref}
        canEdit={canEdit}
      />
      <ConfirmDialog
        open={removeOpen && Boolean(removeTarget)}
        onClose={() => setRemoveOpen(false)}
        onExited={() => setRemoveTarget(null)}
        showClose
        title={
          removeTarget
            ? `Remove the ${removeTarget.label} budget?`
            : "Remove budget"
        }
        message="The gateway stops applying this limit to the organization's requests."
        confirmLabel="Remove budget"
        confirmColor="error"
        isLoading={removeOpen && removeBudget.isPending}
        onConfirm={() => {
          if (!canEdit || !removeTarget) return;
          const target = removeTarget;
          setRemoveOpen(false);
          remove(target);
        }}
      />
    </GatewayPageFrame>
  );

  const stacked = useCardLayout();

  if (isLoading) {
    return frame(
      <Stack spacing={2} data-testid="budgets-loading">
        <Skeleton variant="rounded" height={120} />
        {stacked ? (
          <StackedCardsSkeleton />
        ) : (
          <Skeleton variant="rounded" height={240} />
        )}
      </Stack>,
    );
  }

  if (error) {
    return frame(
      <GatewayEmptyState
        variant="error"
        icon="budgets"
        title="Couldn't load your budgets"
        description={error.message || "The config request failed."}
        actionLabel="Try again"
        onAction={() => refetch?.()}
      />,
    );
  }

  return frame(
    <>
      <BudgetEnforcementCard
        gatewayId={gatewayId}
        budgets={storedBudgets}
        sectionsEnforced={config?.org_sections_enforced}
      />

      <Section
        component="section"
        aria-labelledby="budget-levels-title"
        title={<span id="budget-levels-title">Budget levels</span>}
        data-testid="budget-levels"
        description={
          <>
            <Box component="span" sx={{ display: "block" }}>
              <Box component="span" data-testid="budget-levels-count">
                {levelCount(rows.length)}
              </Box>
              {" · "}
              <Box component="span">
                Periods and team, user, API key and tag budgets open in Org
                config.
              </Box>
            </Box>
            <Box component="span" sx={{ display: "block" }}>
              {orgPeriodText(orgPeriod)} <ResetCountdown period={orgPeriod} />
            </Box>
          </>
        }
        actions={
          <Button
            component={RouterLink}
            href={budgetEditorHref}
            variant="outlined"
            size="small"
          >
            Open in Org config
          </Button>
        }
      >
        {(removeError || removeWarning) && (
          <Alert
            severity={removeError ? "error" : "warning"}
            aria-label={removeError ? "Removal failed" : "Removal status"}
            sx={{ mb: 1.5 }}
          >
            {removeError || removeWarning}
          </Alert>
        )}
        {stacked && gridRows.length > 0 ? (
          <BudgetCards
            rows={gridRows}
            renderTitle={(row) => (
              <span data-testid={`budget-row-${row.id}`}>{row.label}</span>
            )}
            renderMeta={(row) => <BudgetCardMeta data={row} />}
            renderStatus={(row) => {
              const chip = actionChip(row);
              return (
                <GatewayStatusChip
                  tone={chip.tone}
                  label={chip.label}
                  showIcon={false}
                />
              );
            }}
            canEdit={canEdit}
            onEdit={edit}
            onRemove={askRemove}
            budgetEditorHref={budgetEditorHref}
          />
        ) : (
          <GatewayGrid
            rowData={gridRows}
            columnDefs={COLUMNS}
            stateKey="gateway-budgets"
            getRowId={(params) => params.data.id}
            height={
              (gridRows.reduce((sum, row) => sum + rowHeightOf(row), 0) ||
                BASE_ROW) +
              TABLE_HEADER_HEIGHT.default +
              2
            }
            rowHeight={BASE_ROW}
            getRowHeight={(params) => rowHeightOf(params.data)}
            // A row keeps its node when its data changes (stable ids), so the
            // heights are asked for again when the spend arrives, and the
            // Budget column is redrawn when its in-force notice changes.
            onRowDataUpdated={(event) => {
              event.api.resetRowHeights();
              event.api?.refreshCells?.({ force: true, columns: ["label"] });
            }}
            scrollCue
            context={{
              canEdit,
              onEdit: edit,
              onRemove: askRemove,
              budgetEditorHref,
              onAmountsWrap,
            }}
            emptyState={{
              // One primary action per view: while empty it lives in this tile
              // and the header button is hidden.
              icon: "budgets",
              title: "No budgets yet",
              description: "Set an organization limit here.",
              actionLabel: "Set budget",
              onAction:
                canEdit && gatewayId
                  ? () => setDialog({ budget: null })
                  : undefined,
              sx: { py: { xs: 3, sm: 4 }, flex: "0 0 auto" },
            }}
          />
        )}

        {(showsOrgSpend || hasOtherLevel || hasBlockingLevel) && (
          <Stack spacing={0.75} sx={{ mt: 1.5 }}>
            {showsOrgSpend && (
              <Typography typography="s2" color="text.secondary">
                {canEdit
                  ? "Organization spend for each budget's period, from the request logs and the gateway's live budget counter."
                  : "Organization spend for each budget's period, including the gateway's live budget counter and from the request logs that are still kept."}
                <InfoHint
                  label="About budget spend"
                  title="The gateway checks each limit against its own count of this spend, which can be lower than the bar after a gateway restart or a change of the budget's period, or higher when a blocking budget counts calls to models without a price conservatively (at the highest prior call, or the full budget limit if none has been priced yet)."
                />
              </Typography>
            )}
            {hasOtherLevel && (
              <Typography typography="s2" color="text.secondary">
                {showsTagSpend
                  ? "Tag spend is the gateway's own count. Team, user and key spend is counted there too and is not shown here."
                  : "Team, user, key and tag spend is counted by the gateway and is not shown here."}
              </Typography>
            )}
            {hasBlockingLevel && (
              <Typography
                typography="s2"
                color="text.secondary"
                data-testid="budgets-unpriced-note"
              >
                Blocking budgets count calls to models without a price
                conservatively (at the highest prior call, or the full budget
                limit if no priced call has been recorded yet).{" "}
                <Link
                  color="text.link"
                  component={RouterLink}
                  href={budgetEditorHref}
                  underline="hover"
                >
                  {canEdit
                    ? "Set custom model prices in Org config"
                    : "View custom model prices in Org config"}
                </Link>
                {canEdit ? " to count them at actual cost." : "."}
              </Typography>
            )}
          </Stack>
        )}
      </Section>

      <Section
        component="section"
        aria-labelledby="budgets-month-title"
        title={<span id="budgets-month-title">Last 30 days</span>}
        description={
          <>
            {spendHidden
              ? `${HIDDEN_SPEND} of the whole organization. These are the requests that your workspace reads.`
              : "Every request in your organization, from the request logs."}{" "}
            Per-request costs are in{" "}
            <Link
              color="text.link"
              component={RouterLink}
              href={paths.dashboard.gateway.logs}
              underline="hover"
            >
              Logs
            </Link>
            .
          </>
        }
      >
        {monthFailed && !month ? (
          <Alert
            severity="error"
            action={
              <Button
                variant="outlined"
                color="inherit"
                size="small"
                disabled={monthFetching}
                onClick={() => refetchMonth()}
              >
                Try again
              </Button>
            }
          >
            The last 30 days could not be loaded.
          </Alert>
        ) : (
          <MetricStrip
            wrap
            items={[
              {
                key: "spent",
                label: "Spent",
                value: monthFigure((read) => (
                  <CostTotal {...overviewCost(read)} />
                )),
              },
              {
                key: "requests",
                label: "Requests",
                value: monthFigure((read) =>
                  formatCount(val(read.total_requests) ?? 0),
                ),
              },
              {
                key: "avg",
                label: "Avg cost/request",
                value: monthFigure((read) => <AverageCost overview={read} />),
              },
            ]}
          />
        )}
      </Section>
    </>,
  );
}
