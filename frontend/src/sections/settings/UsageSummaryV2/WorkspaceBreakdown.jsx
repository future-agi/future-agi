/**
 * Workspace breakdown table — per-workspace usage for a dimension.
 * Sortable table showing which workspaces drive the most usage.
 */

import PropTypes from "prop-types";
import { useQuery } from "@tanstack/react-query";
import {
  Box,
  Typography,
  Skeleton,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TableSortLabel,
  Paper,
} from "@mui/material";
import { useState } from "react";

import LoadFailedState from "src/components/load-failed-state";
import axios, { endpoints } from "src/utils/axios";
import { fUsage } from "src/utils/format-number";
import { formatUsageUnit } from "./usage-units";

WorkspaceBreakdown.propTypes = {
  dimension: PropTypes.string.isRequired,
  period: PropTypes.string,
  periodEnd: PropTypes.string,
  displayUnit: PropTypes.string,
};

export default function WorkspaceBreakdown({
  dimension,
  period,
  periodEnd,
  displayUnit,
}) {
  const [orderBy, setOrderBy] = useState("usage");
  const [order, setOrder] = useState("desc");

  const { data, isLoading, isError, refetch, isRefetching } = useQuery({
    queryKey: ["v2-workspace-breakdown", dimension, period, periodEnd],
    queryFn: () =>
      axios.get(endpoints.settings.v2.usageWorkspaceBreakdown, {
        params: {
          dimension,
          period,
          ...(periodEnd ? { period_end: periodEnd } : {}),
        },
      }),
    select: (res) => res.data?.result ?? {},
    enabled: !!dimension,
    meta: { errorHandled: true },
  });

  const workspaces = data && (data.workspaces ?? []);
  // A member sees the workspaces they are in, which are not the whole.
  const isPartial = data?.is_partial === true;

  const sortedWorkspaces = [...(workspaces || [])].sort((a, b) => {
    const multiplier = order === "desc" ? -1 : 1;
    if (orderBy === "usage") return multiplier * (a.usage - b.usage);
    return multiplier * a.workspace_name.localeCompare(b.workspace_name);
  });

  const totalUsage = (workspaces || []).reduce((sum, w) => sum + w.usage, 0);

  const handleSort = (field) => {
    if (orderBy === field) {
      setOrder(order === "asc" ? "desc" : "asc");
    } else {
      setOrderBy(field);
      setOrder("desc");
    }
  };

  if (isLoading) {
    return <Skeleton variant="rounded" height={200} />;
  }

  if (isError && !workspaces) {
    return (
      <LoadFailedState
        title="The workspace breakdown couldn't be loaded"
        onRetry={refetch}
        retrying={isRefetching}
      />
    );
  }

  if (!workspaces || workspaces.length === 0) {
    return (
      <Box
        sx={{
          py: 3,
          textAlign: "center",
          border: "1px dashed",
          borderColor: "divider",
          borderRadius: 2,
        }}
      >
        <Typography variant="body2" color="text.disabled">
          No workspace breakdown available
        </Typography>
      </Box>
    );
  }

  return (
    <TableContainer
      component={Paper}
      variant="outlined"
      sx={{ borderRadius: 2 }}
    >
      <Table size="small">
        <TableHead>
          <TableRow>
            <TableCell>
              <TableSortLabel
                active={orderBy === "workspace_name"}
                direction={orderBy === "workspace_name" ? order : "asc"}
                onClick={() => handleSort("workspace_name")}
              >
                Workspace
              </TableSortLabel>
            </TableCell>
            <TableCell
              sx={{ fontVariantNumeric: "tabular-nums" }}
              align="right"
            >
              <TableSortLabel
                active={orderBy === "usage"}
                direction={orderBy === "usage" ? order : "desc"}
                onClick={() => handleSort("usage")}
              >
                Usage ({formatUsageUnit(displayUnit)})
              </TableSortLabel>
            </TableCell>
            <TableCell
              sx={{ fontVariantNumeric: "tabular-nums" }}
              align="right"
            >
              {isPartial ? "% of your workspaces" : "% of Total"}
            </TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {sortedWorkspaces.map((w, i) => (
            <TableRow
              key={w.workspace_id || i}
              hover
              sx={{ "&:last-child td": { borderBottom: 0 } }}
            >
              <TableCell>
                <Typography variant="body2" fontWeight={500}>
                  {w.workspace_name}
                </Typography>
              </TableCell>
              <TableCell
                sx={{ fontVariantNumeric: "tabular-nums" }}
                align="right"
              >
                <Typography variant="body2">{fUsage(w.usage)}</Typography>
              </TableCell>
              <TableCell
                sx={{ fontVariantNumeric: "tabular-nums" }}
                align="right"
              >
                <Typography variant="body2" color="text.secondary">
                  {totalUsage > 0
                    ? ((w.usage / totalUsage) * 100).toFixed(1)
                    : 0}
                  %
                </Typography>
              </TableCell>
            </TableRow>
          ))}
          {/* Total row */}
          <TableRow sx={{ bgcolor: "action.hover" }}>
            <TableCell>
              <Typography variant="subtitle2">
                {isPartial ? "Your workspaces" : "Total"}
              </Typography>
            </TableCell>
            <TableCell
              sx={{ fontVariantNumeric: "tabular-nums" }}
              align="right"
            >
              <Typography variant="subtitle2">{fUsage(totalUsage)}</Typography>
            </TableCell>
            <TableCell
              sx={{ fontVariantNumeric: "tabular-nums" }}
              align="right"
            >
              <Typography variant="subtitle2">100%</Typography>
            </TableCell>
          </TableRow>
        </TableBody>
      </Table>
    </TableContainer>
  );
}
