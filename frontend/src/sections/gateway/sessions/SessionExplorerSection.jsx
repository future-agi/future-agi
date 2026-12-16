import React, { useState, useMemo } from "react";
import {
  Box,
  Typography,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Skeleton,
  InputAdornment,
  IconButton,
} from "@mui/material";
import Section from "src/components/section";
import { Tooltip } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import ListToolbar from "src/components/list-toolbar";
import { visuallyHidden } from "@mui/utils";
import PageErrorState from "../components/PageErrorState";
import { GatewayPageFrame } from "../components/frame";
import { useGatewayContext } from "../context/useGatewayContext";

import { useSessions, useCloseSession } from "./hooks/useSessions";
import SessionDetailDrawer from "./SessionDetailDrawer";
import { formatDateTime as formatDate } from "../utils/formatters";
import EmptyState from "src/components/empty-state";

const STATUS_FILTERS = [
  { value: "", label: "All" },
  { value: "active", label: "Active" },
  { value: "closed", label: "Closed" },
];

// The product's table: 11 px header, 36 px rows, no extra cell padding.
const TABLE_SX = {
  "& .MuiTableCell-head": { fontSize: 11, lineHeight: "16px" },
  "& .MuiTableCell-body": { py: 0, height: 36 },
};
const NUMERIC_SX = { fontVariantNumeric: "tabular-nums" };
const STATUS_LABELS = { active: "Active", closed: "Closed" };
// A name that only repeats the ID says nothing: the cell reads quiet.
const sessionName = (session) =>
  session.name && session.name !== session.session_id ? session.name : null;
const TITLE = "Sessions";
const DESCRIPTION =
  "Conversations your requests tag with a session ID; open one for its requests.";

const SessionExplorerSection = () => {
  const [statusFilter, setStatusFilter] = useState("");
  const [searchQuery, setSearchQuery] = useState("");
  const [selectedSessionId, setSelectedSessionId] = useState(null);

  const { gatewayId: _gatewayId } = useGatewayContext();
  const params = {};
  if (statusFilter) params.status = statusFilter;
  if (searchQuery.trim()) params.search = searchQuery;
  const { data: sessions, isLoading, error, refetch } = useSessions(params);
  const closeMutation = useCloseSession();

  const filteredSessions = useMemo(() => {
    if (!sessions) return [];
    if (!searchQuery.trim()) return sessions;
    const q = searchQuery.toLowerCase();
    return sessions.filter(
      (s) =>
        s.session_id?.toLowerCase().includes(q) ||
        s.name?.toLowerCase().includes(q),
    );
  }, [sessions, searchQuery]);

  const handleClose = (id) => {
    closeMutation.mutate(id, {
      onSuccess: () =>
        enqueueSnackbar("Session closed", { variant: "success" }),
      onError: () =>
        enqueueSnackbar("Failed to close session", { variant: "error" }),
    });
  };

  if (isLoading) {
    return (
      <GatewayPageFrame title={TITLE} description={DESCRIPTION}>
        <Section variant="panel">
          {[...Array(5)].map((_, i) => (
            <Stack
              key={i}
              direction="row"
              spacing={2}
              sx={{
                px: 2,
                py: 1.5,
                borderBottom: "1px solid",
                borderColor: "divider",
              }}
            >
              <Skeleton width="20%" height={20} />
              <Skeleton width="25%" height={20} />
              <Skeleton width="15%" height={20} />
              <Skeleton width="20%" height={20} />
            </Stack>
          ))}
        </Section>
      </GatewayPageFrame>
    );
  }

  if (error) {
    return (
      <GatewayPageFrame title={TITLE} description={DESCRIPTION}>
        <PageErrorState
          message={`Failed to load sessions: ${error.message}`}
          onRetry={refetch}
        />
      </GatewayPageFrame>
    );
  }

  return (
    <GatewayPageFrame title={TITLE} description={DESCRIPTION}>
      {sessions?.length !== 0 && (
        <ListToolbar>
          <TextField
            placeholder="Search by session ID or name..."
            size="small"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            sx={{ width: 280 }}
            InputProps={{
              startAdornment: (
                <InputAdornment position="start">
                  <Iconify icon="solar:magnifier-linear" width={16} />
                </InputAdornment>
              ),
            }}
          />
          <ToggleButtonGroup
            value={statusFilter}
            exclusive
            onChange={(_, val) => val !== null && setStatusFilter(val)}
            size="small"
          >
            {STATUS_FILTERS.map((f) => (
              <ToggleButton key={f.value} value={f.value}>
                {f.label}
              </ToggleButton>
            ))}
          </ToggleButtonGroup>
        </ListToolbar>
      )}

      {filteredSessions.length === 0 ? (
        <EmptyState
          variant={sessions?.length === 0 ? "first-run" : "no-results"}
          icon="solar:graph-new-linear"
          title={
            sessions?.length === 0
              ? "No sessions yet"
              : "No sessions match your filters"
          }
          description={
            sessions?.length === 0
              ? "Sessions appear here when your requests include a session ID."
              : undefined
          }
          sx={{ pt: 6, pb: 6 }}
        />
      ) : (
        <>
          <TableContainer>
            <Table size="small" sx={TABLE_SX}>
              <TableHead>
                <TableRow>
                  <TableCell>Session ID</TableCell>
                  <TableCell>Name</TableCell>
                  <TableCell>Status</TableCell>
                  <TableCell align="right">Requests</TableCell>
                  <TableCell>Created</TableCell>
                  <TableCell align="right">
                    <Box component="span" sx={visuallyHidden}>
                      Actions
                    </Box>
                  </TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {filteredSessions.map((session) => (
                  <TableRow
                    key={session.id}
                    hover
                    sx={{ cursor: "pointer" }}
                    onClick={() => setSelectedSessionId(session.id)}
                  >
                    <TableCell>
                      <Tooltip title="Click to copy">
                        <Typography
                          typography="s1"
                          color="text.primary"
                          sx={{
                            fontFamily: "monospace",
                            cursor: "pointer",
                            // Break the full ID inside the cell rather than
                            // widening an already crowded table.
                            wordBreak: "break-all",
                            "&:hover": { color: "primary.main" },
                          }}
                          onClick={(e) => {
                            e.stopPropagation();
                            navigator.clipboard.writeText(session.session_id);
                            enqueueSnackbar("Session ID copied", {
                              variant: "info",
                            });
                          }}
                        >
                          {session.session_id}
                        </Typography>
                      </Tooltip>
                    </TableCell>
                    <TableCell>
                      <Typography
                        typography="s1"
                        color={
                          sessionName(session)
                            ? "text.secondary"
                            : "text.tertiary"
                        }
                      >
                        {sessionName(session) || "\u2014"}
                      </Typography>
                    </TableCell>
                    <TableCell>
                      <StatusBadge
                        variant="dot"
                        status={session.status}
                        label={STATUS_LABELS[session.status] || session.status}
                        role={
                          session.status === "active" ? "success" : "neutral"
                        }
                      />
                    </TableCell>
                    <TableCell align="right" sx={NUMERIC_SX}>
                      <Typography
                        typography="s1"
                        color={
                          Number(
                            session.stats?.request_count ??
                              session.request_count ??
                              0,
                          ) > 0
                            ? "text.secondary"
                            : "text.tertiary"
                        }
                      >
                        {session.stats?.request_count ??
                          session.request_count ??
                          "\u2014"}
                      </Typography>
                    </TableCell>
                    <TableCell>
                      <Typography typography="s1" color="text.secondary">
                        {formatDate(session.created_at)}
                      </Typography>
                    </TableCell>
                    <TableCell
                      align="right"
                      onClick={(e) => e.stopPropagation()}
                    >
                      {session.status === "active" && (
                        <IconButton
                          className="row-hover-action"
                          size="small"
                          title="Close session"
                          onClick={() => handleClose(session.id)}
                          disabled={closeMutation.isPending}
                        >
                          <Iconify icon="solar:stop-circle-linear" width={20} />
                        </IconButton>
                      )}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>

          <Typography typography="s2" color="text.tertiary" mt={1.5}>
            Showing {filteredSessions.length} session
            {filteredSessions.length !== 1 ? "s" : ""}
          </Typography>
        </>
      )}

      <SessionDetailDrawer
        sessionId={selectedSessionId}
        open={Boolean(selectedSessionId)}
        onClose={() => setSelectedSessionId(null)}
      />
    </GatewayPageFrame>
  );
};

export default SessionExplorerSection;
