import {
  Box,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";

import type {
  ClientLibraryItem,
  ClientRegistryEntry,
} from "src/api/developer/clientLibraries";
import ContentSkeleton from "src/components/content-skeleton";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";
import Section from "src/components/section";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import { fDateTimeLocal, relativeTime } from "src/utils/format-time";
import { clientSurfaceTooltip, formatNoticeDate } from "./clientLifecycle";

interface ClientLibrariesSectionProps {
  clients: readonly ClientLibraryItem[];
  registry: readonly ClientRegistryEntry[];
  windowDays?: number;
  isLoading: boolean;
  isError: boolean;
  onRetry?: () => void;
}

function ClientStatusCell({ client }: { client: ClientLibraryItem }) {
  switch (client.status) {
    case "current":
      return (
        <Typography
          sx={{ typography: "s1", fontWeight: 500, color: "status.success.fg" }}
        >
          Current
        </Typography>
      );
    case "maintained":
      return (
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          Maintained
        </Typography>
      );
    case "deprecated": {
      const stopsDate = formatNoticeDate(client.unsupported_from);
      return (
        <Typography
          sx={{ typography: "s1", fontWeight: 500, color: "status.warning.fg" }}
        >
          {stopsDate ? `Deprecated · stops ${stopsDate}` : "Deprecated"}
        </Typography>
      );
    }
    case "unsupported":
      return (
        <Stack spacing={0.25}>
          <Typography
            sx={{
              typography: "s1",
              fontWeight: 500,
              color: "status.danger.fg",
            }}
          >
            No longer supported
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            Calls still work
          </Typography>
        </Stack>
      );
    case "removed":
      return (
        <Stack spacing={0.25}>
          <Typography
            sx={{
              typography: "s1",
              fontWeight: 500,
              color: "status.danger.fg",
            }}
          >
            {client.removed_in
              ? `Removed in ${client.package} ${client.removed_in}`
              : "Removed"}
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            Calls still work
          </Typography>
        </Stack>
      );
    case "unidentified":
    default:
      return (
        <Typography sx={{ typography: "s1", color: "text.tertiary" }}>
          —
        </Typography>
      );
  }
}

export default function ClientLibrariesSection({
  clients,
  registry,
  windowDays = 30,
  isLoading,
  isError,
  onRetry,
}: ClientLibrariesSectionProps) {
  return (
    <Section
      title="Client libraries"
      description="Clients seen in your API traffic"
    >
      {isLoading ? (
        <ContentSkeleton
          variant="rows"
          rows={3}
          label="Loading client libraries"
        />
      ) : isError ? (
        <ErrorState
          title="Could not load client libraries"
          detail="Try again in a moment."
          onRetry={onRetry}
          sx={{ py: 4 }}
        />
      ) : clients.length === 0 ? (
        <EmptyState
          variant="no-results"
          icon="solar:code-linear"
          title={`No API-key traffic in the last ${windowDays} days.`}
          description="Requests signed with a workspace API key appear here."
          sx={{ py: 4 }}
        />
      ) : (
        <TableContainer>
          <Table size="small" aria-label="Client libraries">
            <TableHead>
              <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
                <TableCell sx={{ pl: 0, width: "45%" }}>Client</TableCell>
                <TableCell sx={{ width: "12%" }}>Version</TableCell>
                <TableCell sx={{ width: "28%" }}>Status</TableCell>
                <TableCell sx={{ pr: 0, width: "15%" }}>Last seen</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {clients.map((client) => {
                const tooltip = clientSurfaceTooltip(client.id, registry);
                const exactTime = fDateTimeLocal(client.last_seen_at);
                return (
                  <TableRow
                    key={client.id}
                    hover
                    sx={{ height: ROW_HEIGHT.twoLine }}
                  >
                    <TableCell sx={{ pl: 0, verticalAlign: "top" }}>
                      <Stack spacing={0.25}>
                        <Stack
                          direction="row"
                          alignItems="center"
                          spacing={0.5}
                        >
                          <Typography
                            sx={{
                              typography: "s1",
                              fontWeight: 500,
                              color: "text.primary",
                            }}
                          >
                            {client.name}
                          </Typography>
                          {tooltip && (
                            <Tooltip title={tooltip} arrow>
                              <Box
                                component="span"
                                tabIndex={0}
                                aria-label={tooltip}
                                sx={{
                                  display: "inline-flex",
                                  color: "text.tertiary",
                                }}
                              >
                                <Iconify
                                  icon="solar:info-circle-linear"
                                  width={14}
                                />
                              </Box>
                            </Tooltip>
                          )}
                        </Stack>
                        {client.package && (
                          <Typography
                            sx={{
                              typography: "code_sm",
                              color: "text.tertiary",
                            }}
                          >
                            {client.package}
                          </Typography>
                        )}
                      </Stack>
                    </TableCell>
                    <TableCell sx={{ verticalAlign: "top" }}>
                      <Typography
                        sx={{
                          typography: client.version ? "code_sm" : "s1",
                          fontWeight: client.version ? 500 : 400,
                          color: client.version
                            ? "text.primary"
                            : "text.tertiary",
                          fontVariantNumeric: "tabular-nums",
                        }}
                      >
                        {client.version || "—"}
                      </Typography>
                    </TableCell>
                    <TableCell sx={{ verticalAlign: "top" }}>
                      <ClientStatusCell client={client} />
                    </TableCell>
                    <TableCell sx={{ pr: 0, verticalAlign: "top" }}>
                      <Tooltip title={exactTime || client.last_seen_at} arrow>
                        <Typography
                          component="span"
                          tabIndex={0}
                          sx={{ typography: "s1", color: "text.secondary" }}
                        >
                          {relativeTime(client.last_seen_at)}
                        </Typography>
                      </Tooltip>
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </TableContainer>
      )}

      {!isLoading && !isError && (
        <Typography
          sx={{
            typography: "s3",
            color: "text.tertiary",
            mt: 1.5,
            display: "block",
          }}
        >
          Check a repo:{" "}
          <Box
            component="code"
            sx={{ typography: "code_sm", color: "text.secondary" }}
          >
            fagi doctor --clients
          </Box>
        </Typography>
      )}
    </Section>
  );
}
