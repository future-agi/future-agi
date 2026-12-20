import EmptyState from "src/components/empty-state";
import React, { useState, useCallback, useMemo } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Stack,
  Typography,
  Accordion,
  AccordionSummary,
  AccordionDetails,
  Chip,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  CircularProgress,
  Skeleton,
  Tooltip,
} from "@mui/material";
import { TablePaginationCustom } from "src/components/table";
import Section from "src/components/section";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { useQuery } from "@tanstack/react-query";
import axiosInstance, { endpoints } from "src/utils/axios";
import EventTime from "../components/EventTime";
import RequestLoggingOffBanner from "../components/RequestLoggingOffBanner";
import SegmentedFilter from "../components/SegmentedFilter";
import { useGatewayContext } from "../context/useGatewayContext";
import { useGatewayConfig } from "../providers/hooks/useGatewayConfig";
import useSessions from "./hooks/useSessions";
import {
  NO_CHARGE,
  formatLogCost,
  formatLogCostCell,
  noChargeComputed,
} from "./logCost";
import { EMPTY, NO_PRICE, costTooltip, isUnpriced } from "../utils/formatters";

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

const PAGE_SIZE_OPTIONS = [10, 25, 50];

const SORT_OPTIONS = [
  { value: "newest", label: "Newest" },
  { value: "most_requests", label: "Most Requests" },
  { value: "highest_cost", label: "Highest Cost" },
];

const SESSION_ORDERING_BY_SORT = {
  newest: "-last_request_at",
  most_requests: "-request_count",
  highest_cost: "-total_cost",
};

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

const CHIP_ROLE = {
  success: "success",
  warning: "warning",
  error: "danger",
  info: "info",
  primary: "discovery",
  secondary: "discovery",
  default: "neutral",
};

function getStatusChipColor(code) {
  if (code >= 200 && code < 300) return "success";
  if (code >= 400 && code < 500) return "warning";
  if (code >= 500 && code < 600) return "error";
  return "default";
}

function getLatencyColor(ms) {
  if (ms < 500) return "success.main";
  if (ms <= 2000) return "warning.main";
  return "error.main";
}

// ---------------------------------------------------------------------------
// Expanded session detail (lazy-loaded requests)
// ---------------------------------------------------------------------------

SessionDetail.propTypes = {
  sessionId: PropTypes.string.isRequired,
  onRequestClick: PropTypes.func.isRequired,
};

function SessionDetail({ sessionId, onRequestClick }) {
  const { data, isLoading } = useQuery({
    queryKey: ["agentcc-session-detail", sessionId],
    queryFn: async () => {
      const res = await axiosInstance.get(
        endpoints.gateway.requestLogSessionDetail(sessionId),
      );
      return res.data;
    },
    enabled: Boolean(sessionId),
    staleTime: 60000,
  });

  const requests = data?.result?.results ?? data?.results ?? [];

  if (isLoading) {
    return (
      <Box display="flex" justifyContent="center" py={3}>
        <CircularProgress size={28} />
      </Box>
    );
  }

  if (requests.length === 0) {
    return (
      <Typography variant="body2" color="text.secondary" py={2} px={1}>
        No requests found for this session.
      </Typography>
    );
  }

  return (
    <Table size="small">
      <TableHead>
        <TableRow>
          <TableCell sx={{ fontWeight: 600 }}>Timestamp</TableCell>
          <TableCell sx={{ fontWeight: 600 }}>Request ID</TableCell>
          <TableCell sx={{ fontWeight: 600 }}>Model</TableCell>
          <TableCell sx={{ fontWeight: 600 }}>Status</TableCell>
          <TableCell sx={{ fontWeight: 600 }}>Latency</TableCell>
          <TableCell sx={{ fontWeight: 600 }}>Cost</TableCell>
        </TableRow>
      </TableHead>
      <TableBody>
        {requests.map((req) => (
          <TableRow
            key={req.id}
            hover
            sx={{ cursor: "pointer" }}
            onClick={() => onRequestClick(req.id)}
          >
            <TableCell sx={{ whiteSpace: "nowrap" }}>
              <EventTime value={req.started_at} />
            </TableCell>
            <TableCell>
              <Tooltip title={req.request_id || req.id} placement="top" arrow>
                <Typography variant="body2" noWrap sx={{ maxWidth: 120 }}>
                  {(req.request_id || req.id || "").slice(0, 12)}...
                </Typography>
              </Tooltip>
            </TableCell>
            <TableCell>{req.model || EMPTY}</TableCell>
            <TableCell>
              <StatusBadge
                status={req.status_code}
                label={String(req.status_code ?? EMPTY)}
                role={CHIP_ROLE[getStatusChipColor(req.status_code)]}
              />
            </TableCell>
            <TableCell>
              <Typography
                variant="body2"
                sx={{
                  color:
                    req.latency_ms != null
                      ? getLatencyColor(req.latency_ms)
                      : undefined,
                }}
              >
                {req.latency_ms != null ? `${req.latency_ms}ms` : EMPTY}
              </Typography>
            </TableCell>
            {isUnpriced(req) || noChargeComputed(req) ? (
              <TableCell
                title={isUnpriced(req) ? NO_PRICE : NO_CHARGE}
                sx={{ fontVariantNumeric: "tabular-nums" }}
              >
                {EMPTY}
              </TableCell>
            ) : (
              <TableCell
                title={costTooltip(req.cost) ?? undefined}
                sx={{ fontVariantNumeric: "tabular-nums" }}
              >
                {formatLogCostCell(req.cost)}
              </TableCell>
            )}
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}

// ---------------------------------------------------------------------------
// Main component
// ---------------------------------------------------------------------------

const SessionExplorer = ({ filters, onRequestClick }) => {
  const [sortBy, setSortBy] = useState("newest");
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(25);
  const [expandedSession, setExpandedSession] = useState(null);
  const { gatewayId } = useGatewayContext();
  const gatewayConfig = useGatewayConfig(gatewayId);

  const queryFilters = useMemo(
    () => ({ ...filters, ordering: SESSION_ORDERING_BY_SORT[sortBy] }),
    [filters, sortBy],
  );

  const { data, isLoading } = useSessions({
    filters: queryFilters,
    page,
    pageSize,
  });

  const sessions = data?.result?.results ?? data?.results ?? [];
  const totalCount = data?.result?.count ?? data?.count ?? 0;

  // --- Handlers -------------------------------------------------------------
  const handleSortChange = useCallback((newValue) => {
    setSortBy(newValue);
    setPage(1);
  }, []);

  const handleAccordionChange = useCallback(
    (sessionId) => (_event, isExpanded) => {
      setExpandedSession(isExpanded ? sessionId : null);
    },
    [],
  );

  const handlePageChange = useCallback((_event, newPage) => {
    setPage(newPage + 1);
  }, []);

  const handleRowsPerPageChange = useCallback((event) => {
    setPageSize(parseInt(event.target.value, 10));
    setPage(1);
  }, []);

  // =========================================================================
  // Render
  // =========================================================================

  return (
    <Section variant="panel" sx={{ p: 0, overflow: "hidden" }}>
      <RequestLoggingOffBanner
        logging={gatewayConfig?.data?.logging}
        storageMode={gatewayConfig?.data?.gateway_log_storage_mode}
        sx={{ m: 2, mb: 0 }}
      />
      {/* ---- Sort controls ---- */}
      <Stack
        direction="row"
        spacing={2}
        p={2}
        borderBottom={1}
        borderColor="divider"
        alignItems="center"
      >
        <Typography variant="body2" color="text.secondary">
          Sort by:
        </Typography>
        <SegmentedFilter
          aria-label="Sort sessions"
          value={sortBy}
          options={SORT_OPTIONS}
          onChange={handleSortChange}
        />
      </Stack>

      {/* ---- Loading skeletons ---- */}
      {isLoading && (
        <Stack spacing={1} p={2}>
          {Array.from({ length: 5 }).map((_, idx) => (
            <Box key={idx}>
              <Skeleton
                variant="rectangular"
                height={56}
                sx={{ borderRadius: 1 }}
              />
            </Box>
          ))}
        </Stack>
      )}

      {/* ---- Session list ---- */}
      {!isLoading && sessions.length > 0 && (
        <Box>
          {sessions.map((session) => (
            <Accordion
              key={session.session_id}
              expanded={expandedSession === session.session_id}
              onChange={handleAccordionChange(session.session_id)}
              disableGutters
              sx={{
                "&:before": { display: "none" },
                borderBottom: 1,
                borderColor: "divider",
              }}
            >
              <AccordionSummary
                expandIcon={
                  <Iconify icon="solar:alt-arrow-down-linear" width={20} />
                }
              >
                <Stack
                  direction="row"
                  spacing={2}
                  alignItems="center"
                  width="100%"
                  sx={{ overflow: "hidden", pr: 1 }}
                >
                  <Tooltip title={session.session_id} placement="top" arrow>
                    <Typography
                      variant="subtitle2"
                      noWrap
                      sx={{ minWidth: 140 }}
                    >
                      {(session.session_id || "").slice(0, 16)}
                      {(session.session_id || "").length > 16 ? "..." : ""}
                    </Typography>
                  </Tooltip>

                  <Chip
                    label={`${session.request_count} requests`}
                    size="small"
                    variant="outlined"
                  />

                  <Typography
                    variant="body2"
                    color="text.secondary"
                    noWrap
                    sx={{ maxWidth: 200 }}
                  >
                    {(session.models || []).join(", ") || EMPTY}
                  </Typography>

                  <Typography variant="body2" noWrap>
                    {session.total_tokens?.toLocaleString() ?? 0} tokens
                  </Typography>

                  <Typography variant="body2" noWrap>
                    {formatLogCost(session.total_cost)}
                  </Typography>

                  <Typography
                    variant="caption"
                    color="text.secondary"
                    noWrap
                    sx={{ ml: "auto" }}
                  >
                    <EventTime value={session.first_request_at} /> -{" "}
                    <EventTime value={session.last_request_at} />
                  </Typography>

                  {session.error_count > 0 && (
                    <Chip
                      label={`${session.error_count} errors`}
                      size="small"
                      color="error"
                      variant="outlined"
                    />
                  )}
                </Stack>
              </AccordionSummary>

              <AccordionDetails sx={{ p: 0 }}>
                {expandedSession === session.session_id && (
                  <SessionDetail
                    sessionId={session.session_id}
                    onRequestClick={onRequestClick}
                  />
                )}
              </AccordionDetails>
            </Accordion>
          ))}
        </Box>
      )}

      {/* ---- Empty state ---- */}
      {!isLoading && sessions.length === 0 && (
        <EmptyState
          icon="solar:users-group-rounded-linear"
          title="No sessions yet"
          description="Requests with session IDs appear here. Check that your gateway captures session IDs."
          sx={{ pt: 6, pb: 6 }}
        />
      )}

      {/* ---- Pagination ---- */}
      <TablePaginationCustom
        count={totalCount}
        page={page - 1}
        rowsPerPage={pageSize}
        rowsPerPageOptions={PAGE_SIZE_OPTIONS}
        onPageChange={handlePageChange}
        onRowsPerPageChange={handleRowsPerPageChange}
      />
    </Section>
  );
};

SessionExplorer.propTypes = {
  filters: PropTypes.object.isRequired,
  onRequestClick: PropTypes.func.isRequired,
};

export default SessionExplorer;
