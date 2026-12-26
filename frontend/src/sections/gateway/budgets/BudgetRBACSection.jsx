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
import Skeleton from "@mui/material/Skeleton";
import Stack from "@mui/material/Stack";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import { enqueueSnackbar } from "notistack";
import { useSearchParams } from "react-router-dom";

import SvgColor from "src/components/svg-color";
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
import { Figure, SettingsPanel } from "../settings/ui";
import CostTotal from "../components/CostTotal";
import {
  cleanCost,
  formatCost,
  formatCostUpperBound,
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
  budgetRows,
  budgetsEnabled,
  orgBudgetPeriod,
  orgSpendPeriods,
  savedAtMs,
} from "./budgetLevels";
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

const levelCount = (n) => `${n} ${n === 1 ? "level" : "levels"}`;

// A level that is not in force gets a taller row, so its warning wraps and
// shows in full; so does one whose spend is past its limit, for the line
// saying why.
// A pair of amounts that wrapped to two lines adds one more line (s2 is 16px).
const AMOUNTS_LINE = 16;
// The "$X over" line under the bar (s3 at 1.3 line height plus the gap).
const OVER_LIMIT_LINE = 20;
// The "Save it again" advice of a level that was never enforced wraps once more.
const SAVE_AGAIN_LINES = 32;
const rowHeightOf = (row) =>
  (row?.overriddenBy ? 76 : 56) +
  (row?.saveAgain ? SAVE_AGAIN_LINES : 0) +
  (isOverLimit(row) ? OVER_LIMIT_LINE : 0) +
  (pastLimitText(row) ? 48 : 0) +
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

// What the gateway does at a level's limit (agentcc-gateway plugins/budget):
// block with a 429, log a warning, or past the limit allow only the set
// number of requests a minute, counted on each gateway replica.
function actionChip(row) {
  if (row.action === "block") return { tone: "error", label: "Blocks" };
  if (row.action === "throttle") return { tone: "warning", label: "Throttles" };
  return { tone: "neutral", label: "Warns" };
}

function throttleText(row) {
  return `${row.throttleRpm ?? 1} requests a minute per gateway replica past the limit`;
}

// Of the Organization and Hard Limit budgets, the gateway enforces the one
// saved last (budgetLevels.orgEntryInForce); the other says so.
function notInForceText(row) {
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
    <Box
      data-testid={`budget-row-${data.id}`}
      sx={{ lineHeight: 1.2, py: 0.75, minWidth: 0 }}
    >
      <Typography typography="s1" noWrap>
        {data.label}
      </Typography>
      {notInForce ? (
        // Grid cells do not wrap by default; this warning wraps in its
        // taller row.
        <Typography
          typography="s3"
          color="warning.main"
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
    </Box>
  );
}
BudgetCell.propTypes = { data: PropTypes.object };

// The level's period and when it starts again (UTC).
function PeriodCell({ data }) {
  const reset = PERIOD_RESET[data.period];
  return (
    <Stack justifyContent="center" sx={{ height: 1, minWidth: 0 }}>
      <Typography typography="s2" noWrap>
        {PERIOD_LABEL[data.period] || data.period}
      </Typography>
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
// the request logs (GET /agentcc/spend-summary/) against its limit. A team,
// user, key or tag level is counted by the gateway only.
function UsedCell({ data, context }) {
  const limitText =
    data.limit > 0 ? formatCostUpperBound(data.limit) : "No limit";
  if (data.group !== "org") {
    return (
      <Cell>
        <Typography typography="s2" color="text.secondary">
          {`Counted by the gateway · limit ${limitText}`}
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
          value={Math.min(used, 100)}
          color={used >= 90 ? "error" : used >= 70 ? "warning" : "primary"}
          sx={{ flex: 1, minWidth: 0, height: 6, borderRadius: 3 }}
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
      {overText && (
        <Typography
          typography="s3"
          color="error.main"
          sx={{ whiteSpace: "normal", lineHeight: 1.3 }}
        >
          {overText}
        </Typography>
      )}
      {pastLimit && (
        <Typography
          typography="s3"
          color="text.secondary"
          sx={{ whiteSpace: "normal", lineHeight: 1.3 }}
        >
          {pastLimit}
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
      <Box>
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
          component={RouterLink}
          href={context.budgetEditorHref}
          typography="s2"
          underline="hover"
          sx={{ whiteSpace: "normal", lineHeight: 1.3 }}
        >
          {context.canEdit ? "Edit in Org config" : "View in Org config"}
        </Link>
      </Cell>
    );
  }
  const { canEdit } = context;
  const control = (label, icon, onClick, show) => {
    if (!show) return null;
    const button = (
      <IconButton
        size="small"
        aria-label={`${label} budget ${data.level}`}
        onClick={() => onClick(data)}
        disabled={!canEdit}
      >
        <SvgColor src={icon} sx={{ width: 14, height: 14 }} />
      </IconButton>
    );
    return canEdit ? (
      <Tooltip title={label}>{button}</Tooltip>
    ) : (
      <GatewayAdminOnly allowed={false}>{button}</GatewayAdminOnly>
    );
  };
  return (
    <Stack direction="row" gap={0.5} alignItems="center" sx={{ height: 1 }}>
      {control(
        "Edit",
        "/assets/icons/ic_edit.svg",
        context.onEdit,
        data.level === "org_limit" || data.level === "hard_limit",
      )}
      {control(
        "Remove",
        "/assets/icons/ic_delete.svg",
        context.onRemove,
        data.removable,
      )}
    </Stack>
  );
}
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
          color="warning.main"
          sx={{ whiteSpace: "normal" }}
        >
          {notInForce}
        </Typography>
      )}
      <Typography typography="s3" color="text.secondary">
        {`${PERIOD_LABEL[data.period] || data.period}${reset ? ` · ${reset}` : ""}`}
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
    valueFormatter: ({ value }) => (value == null ? "—" : `${value}%`),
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
    width: 120,
    minWidth: 120,
    // Edit and Remove stay in view when the columns scroll sideways.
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
  const rows = useMemo(
    () => budgetRows(storedBudgets).filter((r) => !removedLevels.has(r.level)),
    [storedBudgets, removedLevels],
  );
  const periods = useMemo(() => orgSpendPeriods(rows), [rows]);
  const spend = useBudgetSpend(periods);

  // The last 30 days of the org's requests (start only: the overview read
  // takes no gateway id).
  const monthAgo = useMemo(
    () => new Date(Date.now() - 30 * 24 * 60 * 60 * 1000).toISOString(),
    [],
  );
  const { data: month } = useAnalyticsOverview({ start: monthAgo });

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
        // Below Admin the server answers with the reader's own spend only
        // (agentcc/views/spend_summary.py), never the organization's.
        const spent =
          row.group === "org" && canEdit
            ? spend.data?.[row.period]?.total_spend
            : undefined;
        return {
          ...row,
          spend: typeof spent === "number" ? spent : null,
          spendLoading: row.group === "org" && spend.isLoading && !spent,
          spendFailed: row.group === "org" && (spend.isError || !canEdit),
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
      wrappedRows,
      canEdit,
    ],
  );
  const hasOrgLevel = rows.some((row) => row.group === "org");
  const hasOtherLevel = rows.some((row) => row.group !== "org");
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
          enqueueSnackbar("Failed to remove the budget", {
            variant: "error",
          });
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

      <SettingsPanel
        title="Budget levels"
        testId="budget-levels"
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
              {orgPeriodText(orgPeriod)}
            </Box>
          </>
        }
        actions={
          <>
            <Button
              component={RouterLink}
              href={budgetEditorHref}
              variant="outlined"
              size="small"
            >
              {canEdit ? "Change period" : "View period"}
            </Button>
            <Button
              component={RouterLink}
              href={budgetEditorHref}
              variant="outlined"
              size="small"
            >
              {canEdit ? "Manage scopes" : "View scopes"}
            </Button>
          </>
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
              (gridRows.reduce((sum, row) => sum + rowHeightOf(row), 0) || 56) +
              42
            }
            rowHeight={56}
            getRowHeight={(params) => rowHeightOf(params.data)}
            // A row keeps its node when its data changes (stable ids), so the
            // heights are asked for again when the spend arrives.
            onRowDataUpdated={(event) => event.api.resetRowHeights()}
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
              description:
                "Set an organization limit here. Manage scopes adds team, user, API key and tag budgets in Org config.",
              actionLabel: "Set budget",
              onAction:
                canEdit && gatewayId
                  ? () => setDialog({ budget: null })
                  : undefined,
              sx: { py: { xs: 3, sm: 4 }, flex: "0 0 auto" },
            }}
          />
        )}

        {(hasOrgLevel || hasOtherLevel) && (
          <Stack spacing={0.75} sx={{ maxWidth: "72ch" }}>
            {hasOrgLevel && (
              <Typography typography="s2" color="text.secondary">
                Organization spend for each budget&apos;s period, from the
                request logs. The gateway checks each limit against its own
                count of this spend, which can be lower than the bar after a
                gateway restart or a change of the budget&apos;s period.
                {!canEdit &&
                  " Only an organization Owner or Admin sees this spend."}
              </Typography>
            )}
            {hasOtherLevel && (
              <Typography typography="s2" color="text.secondary">
                Spend for a team, user, key or tag level is counted by the
                gateway; this page shows organization spend only. Edit those
                levels in Org config &gt; Budgets.
              </Typography>
            )}
          </Stack>
        )}
      </SettingsPanel>

      <SettingsPanel
        title="Last 30 days"
        description={
          <>
            Every request in your organization, from the request logs.
            Per-request costs are in{" "}
            <Link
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
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: {
              xs: "1fr 1fr",
              md: "repeat(4, minmax(0, 1fr))",
            },
            gap: 2,
          }}
        >
          <Figure
            label="Spent"
            value={month ? <CostTotal {...overviewCost(month)} /> : "—"}
          />
          <Figure
            label="Requests"
            value={
              month
                ? Number(val(month.total_requests) ?? 0).toLocaleString()
                : "—"
            }
          />
          <Figure
            label="Avg cost/request"
            value={(() => {
              if (!month) return "—";
              // Over the requests that had a price, as in Analytics > Models.
              const cost = overviewCost(month);
              const priced =
                Number(cost.requests ?? 0) - (Number(cost.unpriced) || 0);
              const average =
                priced > 0 ? Number(cost.value ?? NaN) / priced : null;
              return (
                <CostTotal
                  {...cost}
                  value={roundAverageCost(average)}
                  of="average"
                />
              );
            })()}
          />
        </Box>
      </SettingsPanel>
    </>,
  );
}
