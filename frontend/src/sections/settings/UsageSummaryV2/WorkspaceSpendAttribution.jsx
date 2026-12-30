/**
 * WorkspaceSpendAttribution — estimated usage cost per workspace.
 * Each dimension's estimated cost is split by that dimension's
 * per-workspace usage share, then summed per workspace. Prepaid usage is left
 * out, because it is in no total.
 */

import { useMemo } from "react";
import PropTypes from "prop-types";
import { useQueries } from "@tanstack/react-query";
import {
  Skeleton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";

import EmptyState from "src/components/empty-state";
import LoadFailedState from "src/components/load-failed-state";
import axios, { endpoints } from "src/utils/axios";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";

import { isPrepaidDimension } from "./statement-families";
import { buildWorkspaceAttribution, fMoney } from "./usage-pricing";

const numericCell = { fontVariantNumeric: "tabular-nums" };

export default function WorkspaceSpendAttribution({
  dimensions,
  period,
  periodEnd,
}) {
  const url = endpoints?.settings?.v2?.usageWorkspaceBreakdown;

  const activeDims = useMemo(
    () =>
      (dimensions || []).filter(
        (d) => Number(d.estimated_cost || 0) > 0 && !isPrepaidDimension(d.key),
      ),
    [dimensions],
  );

  const queries = useQueries({
    queries: activeDims.map((dim) => ({
      queryKey: ["v2-workspace-breakdown", dim.key, period, periodEnd],
      queryFn: () =>
        axios.get(url, {
          params: {
            dimension: dim.key,
            ...(period ? { period } : {}),
            ...(periodEnd ? { period_end: periodEnd } : {}),
          },
        }),
      select: (res) => res?.data?.result?.workspaces || [],
      enabled: Boolean(url && dim.key),
      staleTime: 60000,
      meta: { errorHandled: true },
    })),
  });

  const isLoading = queries.some((q) => q.isLoading);
  const failed = queries.filter((q) => q.isError && !q.data);

  const workspaces = useMemo(() => {
    const byKey = {};
    activeDims.forEach((dim, idx) => {
      const data = queries[idx]?.data;
      if (Array.isArray(data) && data.length > 0) byKey[dim.key] = data;
    });
    return buildWorkspaceAttribution(activeDims, byKey);
  }, [activeDims, queries]);

  if (isLoading) {
    return (
      <Stack spacing={1} data-testid="workspace-spend-attribution">
        {[1, 2, 3].map((i) => (
          <Skeleton key={i} variant="rounded" height={ROW_HEIGHT.default} />
        ))}
      </Stack>
    );
  }

  // Without one dimension every amount would be too low, so none is shown.
  if (failed.length > 0) {
    return (
      <LoadFailedState
        title="Workspace costs couldn't be loaded"
        onRetry={() => failed.forEach((q) => q.refetch())}
      />
    );
  }

  if (workspaces.length === 0) {
    return (
      <EmptyState
        icon="solar:users-group-rounded-linear"
        title="No workspace spend yet"
        description="Spend appears here once a workspace uses a billed product this period."
        sx={{ py: 6 }}
      />
    );
  }

  const total = workspaces.reduce((sum, ws) => sum + ws.spend, 0);

  return (
    <TableContainer>
      <Table
        size="small"
        sx={{ tableLayout: "fixed" }}
        data-testid="workspace-spend-attribution"
      >
        <colgroup>
          <col style={{ width: "52%" }} />
          <col style={{ width: "26%" }} />
          <col style={{ width: "22%" }} />
        </colgroup>
        <TableHead>
          <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
            <TableCell>Workspace</TableCell>
            <TableCell align="right">Cost</TableCell>
            <TableCell align="right">% of total</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {workspaces.map((ws) => (
            <TableRow key={ws.id} hover sx={{ height: ROW_HEIGHT.default }}>
              <TableCell>
                <Typography variant="s1" color="text.primary" noWrap>
                  {ws.name}
                </Typography>
              </TableCell>
              <TableCell align="right" sx={{ ...numericCell, fontWeight: 500 }}>
                {fMoney(ws.spend)}
              </TableCell>
              <TableCell
                align="right"
                sx={{ ...numericCell, color: "text.secondary" }}
              >
                {ws.share > 0 && ws.share < 1
                  ? "<1%"
                  : `${Math.round(ws.share)}%`}
              </TableCell>
            </TableRow>
          ))}
          <TableRow sx={{ height: ROW_HEIGHT.default }}>
            <TableCell sx={{ fontWeight: 600 }}>Total usage charges</TableCell>
            <TableCell align="right" sx={{ ...numericCell, fontWeight: 600 }}>
              {fMoney(total)}
            </TableCell>
            <TableCell />
          </TableRow>
        </TableBody>
      </Table>
    </TableContainer>
  );
}

WorkspaceSpendAttribution.propTypes = {
  dimensions: PropTypes.arrayOf(PropTypes.object),
  period: PropTypes.string,
  periodEnd: PropTypes.string,
};
