import { Link as RouterLink } from "react-router-dom";
import {
  Alert,
  Box,
  Link,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import ContentSkeleton from "src/components/content-skeleton";
import { paths } from "src/routes/paths";
import {
  formatCostQuantity,
  formatCostRate,
  formatCostTimestamp,
  formatCreditLimit,
  formatRunCredits,
  formatRunCreditsWithUnit,
  parseCredits,
  useRunCostDetail,
} from "src/api/simulate-environments/runCost";
import type {
  RunCostByActionApi,
  RunCostDetailApi,
  RunCostNotInTotalApi,
  RunCostSummaryApi,
} from "src/generated/api-contracts/api.schemas";
import SideDrawer from "../../../components/SideDrawer";

type ActionLabel = { title: string; subtitle: string };

const ACTION_LABELS: Record<RunCostByActionApi["action"], ActionLabel> &
  Record<string, ActionLabel> = {
  simulation: {
    title: "Simulation",
    subtitle: "Simulated caller and actors",
  },
  evaluations: {
    title: "Evaluations",
    subtitle: "Platform evaluators and judges",
  },
  // The server counts memory in the credits of this row only.
  "sandbox compute": {
    title: "Sandbox compute",
    subtitle: "Quantity and rate are for vCPU. Credits include memory.",
  },
};

/** The memory of the sandbox compute row. The generated contract does not name it
 * yet, and a server from before it sends none. */
type MemoryUse = {
  memory_gib_hours?: number | null;
  memory_rate_credits?: number | null;
};

function actionSubtitle(
  label: ActionLabel,
  { memory_gib_hours: hours, memory_rate_credits: rate }: MemoryUse,
): string {
  if (hours == null || rate == null) return label.subtitle;
  const memory = `${formatCostQuantity(hours, "gib_hours")} at ${formatCostRate(rate, "gib_hours")}`;
  return `Quantity and rate are for vCPU. Credits include memory: ${memory}.`;
}

const UNCOUNTED_LABELS: Record<string, { title: string; note: string }> = {
  error_localizer: {
    title: "Error localizer",
    note: "Not counted toward the limit",
  },
  eval_only_reruns: {
    title: "Evaluation-only reruns and Add evals",
    note: "Not counted toward the limit",
  },
};

function stateCaption(state: RunCostSummaryApi["state"]): string {
  if (state === "final") return "Final";
  if (state === "running") return "Running · provisional";
  return "Provisional";
}

function uncountedLabel(key: string): { title: string; note: string } {
  if (UNCOUNTED_LABELS[key]) return UNCOUNTED_LABELS[key];
  return {
    title: key.replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase()),
    note: "Not counted toward the limit",
  };
}

function notInTotalCopy(item: RunCostNotInTotalApi): {
  title: string;
  status: string;
} {
  const unit = item.count === 1 ? "call" : "calls";
  if (item.item === "not_started") {
    return {
      title: "Not started",
      status: `${item.count} ${unit} · limit reached · not charged`,
    };
  }
  return {
    title: "Failures on our side",
    status: `${item.count} ${unit} · aren't charged`,
  };
}

export interface RunCostDrawerProps {
  open: boolean;
  onClose: () => void;
  executionId: string;
  runLabel: string;
  summary: RunCostSummaryApi | null | undefined;
  harnessJobId?: string | null;
  live?: boolean;
  /** Optional override for tests or preloaded detail payloads. */
  detailOverride?: RunCostDetailApi | null;
}

/**
 * Right-side Cost drawer opened from the run header's credit figure.
 * Shows the list-rate total (running/provisional/final), the metered by-action
 * rows (simulation, evaluations and, when the run used it, sandbox compute)
 * summing to the total, late-usage adjustment history when
 * present, uncharged calls excluded from the total, and items not gated by
 * the per-run credit limit.
 */
export default function RunCostDrawer({
  open,
  onClose,
  executionId,
  runLabel,
  summary,
  harnessJobId = null,
  live = false,
  detailOverride = undefined,
}: RunCostDrawerProps) {
  const query = useRunCostDetail(executionId, {
    harnessJobId,
    enabled: open && detailOverride === undefined,
    live,
  });

  const detail = detailOverride !== undefined ? detailOverride : query.data;
  const cost = detail ?? summary ?? null;

  if (!open) return null;
  if (cost?.reason === "billing_off") return null;

  const totalCredits = cost?.credits ?? null;
  const pricingUnavailable =
    cost != null &&
    (cost.credits == null || cost.reason === "pricing_unavailable");

  const hasLateUsage = Boolean(
    cost?.cost_adjusted_at ||
      (cost?.late_usage_credits != null && cost.late_usage_credits !== 0),
  );
  const lateUsageDelta =
    cost?.late_usage_credits != null
      ? cost.late_usage_credits
      : cost?.credits != null && cost?.final_credits != null
        ? cost.credits - cost.final_credits
        : null;

  const byAction = detail?.by_action ?? [];
  const notInTotal = (detail?.not_in_total ?? []).filter(
    (row) => row.count > 0,
  );
  const uncounted = detail?.uncounted ?? [];

  const metaParts: string[] = [];
  if (cost?.state) metaParts.push(stateCaption(cost.state));
  const runLimit = parseCredits(cost?.max_credits);
  if (runLimit != null) {
    metaParts.push(
      `Run limit ${formatCreditLimit(runLimit)} credits${
        cost?.limit_reached_at ? " · reached" : ""
      }`,
    );
  }
  metaParts.push("standard rates");

  return (
    <SideDrawer open={open} onClose={onClose} width={560}>
      <Stack
        role="dialog"
        aria-label={`Cost · ${runLabel}`}
        data-testid="run-cost-drawer"
        sx={{ height: "100%", minHeight: 0 }}
      >
        <Box
          sx={{
            px: 2.5,
            py: 2,
            pr: 6,
            borderBottom: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Typography component="h2" sx={{ typography: "m1" }}>
            {`Cost · ${runLabel}`}
          </Typography>
        </Box>

        <Box sx={{ flex: 1, minHeight: 0, overflowY: "auto", px: 2.5, py: 2 }}>
          <Stack spacing={3}>
            {/* Headline total + state */}
            <Stack spacing={0.5}>
              <Typography
                data-testid="run-cost-drawer-total"
                sx={{
                  typography: "h4",
                  fontWeight: 600,
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {pricingUnavailable
                  ? "Cost unavailable"
                  : formatRunCreditsWithUnit(totalCredits)}
              </Typography>
              <Typography
                data-testid="run-cost-drawer-meta"
                sx={{ typography: "s3", color: "text.secondary" }}
              >
                {metaParts.join(" · ")}
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                Credits used at standard rates, before included plan allowances.{" "}
                <Link
                  component={RouterLink}
                  to={paths.dashboard.settings.usageSummary}
                  underline="always"
                  sx={{ color: "inherit" }}
                >
                  View Usage &amp; Billing
                </Link>
              </Typography>
            </Stack>

            {pricingUnavailable && (
              <Alert severity="warning" data-testid="run-cost-unavailable">
                <Typography sx={{ typography: "s2" }}>
                  Pricing could not be read for this run right now. Try again in
                  a moment.
                </Typography>
              </Alert>
            )}

            {/* By action breakdown */}
            <Stack spacing={1}>
              <Stack
                direction="row"
                alignItems="baseline"
                justifyContent="space-between"
              >
                <Typography sx={{ typography: "m3" }}>By action</Typography>
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  Standard rates
                </Typography>
              </Stack>

              {query.isLoading && detailOverride === undefined ? (
                <ContentSkeleton
                  variant="panel"
                  rows={2}
                  label="Loading cost breakdown"
                />
              ) : byAction.length > 0 ? (
                <Table
                  size="small"
                  aria-label="Cost by action"
                  data-testid="run-cost-by-action"
                >
                  <TableHead>
                    <TableRow>
                      <TableCell>Action</TableCell>
                      <TableCell sx={{ width: 120 }}>Share</TableCell>
                      <TableCell align="right">Quantity</TableCell>
                      <TableCell align="right">Rate</TableCell>
                      <TableCell align="right">Credits</TableCell>
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {byAction.map((row) => {
                      const label = ACTION_LABELS[row.action] ?? {
                        title: row.action,
                        subtitle: "",
                      };
                      const subtitle = actionSubtitle(label, row as MemoryUse);
                      const sharePct =
                        totalCredits != null && totalCredits > 0
                          ? Math.round((row.credits / totalCredits) * 100)
                          : 0;
                      return (
                        <TableRow
                          key={row.action}
                          data-testid={`run-cost-action-${row.action}`}
                        >
                          <TableCell>
                            <Typography
                              sx={{ typography: "s1", fontWeight: 500 }}
                            >
                              {label.title}
                            </Typography>
                            {subtitle && (
                              <Typography
                                sx={{
                                  typography: "s3",
                                  color: "text.tertiary",
                                }}
                              >
                                {subtitle}
                              </Typography>
                            )}
                          </TableCell>
                          <TableCell>
                            <Stack
                              direction="row"
                              alignItems="center"
                              spacing={1}
                            >
                              <Box
                                sx={{
                                  flex: 1,
                                  height: 6,
                                  borderRadius: 1,
                                  bgcolor: "action.selected",
                                  overflow: "hidden",
                                }}
                              >
                                <Box
                                  sx={{
                                    width: `${Math.min(100, Math.max(0, sharePct))}%`,
                                    height: "100%",
                                    bgcolor: "text.secondary",
                                    borderRadius: 1,
                                  }}
                                />
                              </Box>
                              <Typography
                                sx={{
                                  typography: "s3",
                                  color: "text.secondary",
                                  width: 32,
                                  textAlign: "right",
                                  fontVariantNumeric: "tabular-nums",
                                }}
                              >
                                {`${sharePct}%`}
                              </Typography>
                            </Stack>
                          </TableCell>
                          <TableCell
                            align="right"
                            sx={{
                              typography: "s2",
                              color: "text.secondary",
                              fontVariantNumeric: "tabular-nums",
                              whiteSpace: "nowrap",
                            }}
                          >
                            {formatCostQuantity(row.quantity, row.unit)}
                          </TableCell>
                          <TableCell
                            align="right"
                            sx={{
                              typography: "s2",
                              color: "text.secondary",
                              fontVariantNumeric: "tabular-nums",
                              whiteSpace: "nowrap",
                            }}
                          >
                            {formatCostRate(row.rate_credits, row.unit)}
                          </TableCell>
                          <TableCell
                            align="right"
                            sx={{
                              typography: "s1",
                              fontWeight: 500,
                              fontVariantNumeric: "tabular-nums",
                              whiteSpace: "nowrap",
                            }}
                          >
                            {formatRunCredits(row.credits)}
                          </TableCell>
                        </TableRow>
                      );
                    })}
                    {totalCredits != null && (
                      <TableRow data-testid="run-cost-by-action-total">
                        <TableCell colSpan={4}>
                          <Typography
                            sx={{ typography: "s1", fontWeight: 600 }}
                          >
                            Total (standard rates)
                          </Typography>
                        </TableCell>
                        <TableCell
                          align="right"
                          sx={{
                            typography: "s1",
                            fontWeight: 600,
                            fontVariantNumeric: "tabular-nums",
                            whiteSpace: "nowrap",
                          }}
                        >
                          {formatRunCredits(totalCredits)}
                        </TableCell>
                      </TableRow>
                    )}
                  </TableBody>
                </Table>
              ) : (
                !pricingUnavailable && (
                  <Typography
                    sx={{ typography: "s3", color: "text.secondary" }}
                  >
                    Action-level breakdown is available for hosted runs once
                    metering records arrive.
                  </Typography>
                )
              )}
            </Stack>

            {/* Late usage / adjustments (Q5) */}
            {hasLateUsage && (
              <Stack spacing={1} data-testid="run-cost-adjustments">
                <Typography sx={{ typography: "m3" }}>Adjustments</Typography>
                <Table size="small" aria-label="Cost adjustments">
                  <TableHead>
                    <TableRow>
                      <TableCell sx={{ width: 128 }}>When</TableCell>
                      <TableCell>Event</TableCell>
                      <TableCell align="right">Credits</TableCell>
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {cost?.cost_final_at && cost?.final_credits != null && (
                      <TableRow>
                        <TableCell
                          sx={{
                            typography: "s3",
                            color: "text.secondary",
                            whiteSpace: "nowrap",
                          }}
                        >
                          {formatCostTimestamp(cost.cost_final_at)}
                        </TableCell>
                        <TableCell sx={{ typography: "s2" }}>
                          Finalized
                        </TableCell>
                        <TableCell
                          align="right"
                          sx={{
                            typography: "s2",
                            fontVariantNumeric: "tabular-nums",
                          }}
                        >
                          {formatRunCredits(cost.final_credits)}
                        </TableCell>
                      </TableRow>
                    )}
                    <TableRow data-testid="run-cost-late-usage-row">
                      <TableCell
                        sx={{
                          typography: "s3",
                          color: "text.secondary",
                          whiteSpace: "nowrap",
                        }}
                      >
                        {formatCostTimestamp(cost?.cost_adjusted_at)}
                      </TableCell>
                      <TableCell sx={{ typography: "s2", fontWeight: 500 }}>
                        Adjusted · late usage
                      </TableCell>
                      <TableCell
                        align="right"
                        sx={{
                          typography: "s2",
                          fontWeight: 500,
                          fontVariantNumeric: "tabular-nums",
                        }}
                      >
                        {lateUsageDelta != null
                          ? `${lateUsageDelta >= 0 ? "+" : "−"}${formatRunCredits(Math.abs(lateUsageDelta))}`
                          : "—"}
                      </TableCell>
                    </TableRow>
                  </TableBody>
                </Table>
              </Stack>
            )}

            {/* Not in the total */}
            <Stack spacing={1} data-testid="run-cost-not-in-total">
              <Typography sx={{ typography: "m3" }}>
                Not in the total
              </Typography>
              <Table size="small" aria-label="Not in the total">
                <TableHead>
                  <TableRow>
                    <TableCell>Item</TableCell>
                    <TableCell>Status</TableCell>
                    <TableCell align="right">Credits</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {notInTotal.map((row) => {
                    const copy = notInTotalCopy(row);
                    return (
                      <TableRow
                        key={row.item}
                        data-testid={`run-cost-excluded-${row.item}`}
                      >
                        <TableCell sx={{ typography: "s2", fontWeight: 500 }}>
                          {copy.title}
                        </TableCell>
                        <TableCell
                          sx={{ typography: "s3", color: "text.secondary" }}
                        >
                          {copy.status}
                        </TableCell>
                        <TableCell
                          align="right"
                          sx={{
                            typography: "s2",
                            fontVariantNumeric: "tabular-nums",
                          }}
                        >
                          0
                        </TableCell>
                      </TableRow>
                    );
                  })}
                  <TableRow>
                    <TableCell sx={{ typography: "s2", fontWeight: 500 }}>
                      Your agent&apos;s own model and voice platform
                    </TableCell>
                    <TableCell
                      sx={{ typography: "s3", color: "text.secondary" }}
                    >
                      Not metered by Future AGI
                    </TableCell>
                    <TableCell
                      align="right"
                      sx={{ typography: "s2", color: "text.tertiary" }}
                    >
                      —
                    </TableCell>
                  </TableRow>
                </TableBody>
              </Table>
            </Stack>

            {/* Uncounted toward the limit */}
            {uncounted.length > 0 && (
              <Stack spacing={1} data-testid="run-cost-uncounted">
                <Typography sx={{ typography: "m3" }}>
                  Not counted toward the limit
                </Typography>
                <Table size="small" aria-label="Not counted toward the limit">
                  <TableBody>
                    {uncounted.map((key) => {
                      const info = uncountedLabel(key);
                      return (
                        <TableRow
                          key={key}
                          data-testid={`run-cost-uncounted-${key}`}
                        >
                          <TableCell sx={{ typography: "s2", fontWeight: 500 }}>
                            {info.title}
                          </TableCell>
                          <TableCell
                            align="right"
                            sx={{ typography: "s3", color: "text.secondary" }}
                          >
                            {info.note}
                          </TableCell>
                        </TableRow>
                      );
                    })}
                  </TableBody>
                </Table>
              </Stack>
            )}
          </Stack>
        </Box>
      </Stack>
    </SideDrawer>
  );
}
