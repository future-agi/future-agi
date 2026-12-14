import { useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Chip,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";

import ContentSkeleton from "src/components/content-skeleton";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import ListToolbar from "src/components/list-toolbar";
import StatusBadge from "src/components/status-badge";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";

import AppLogo from "./AppLogo";
import {
  MARKETPLACE_VIEWS,
  NOT_CONFIRMED_LABEL,
  NO_CONFIRMED_CONNECTIONS,
  marketplaceState,
} from "../marketplace-model";

// Settings > Connectors > Marketplace: the connector catalog with a search
// box and All / Connected filter chips. Connected lists only apps whose
// gateway connection is confirmed; a saved app that is not confirmed shows
// "Not confirmed" with the reason and is not counted.
export default function MarketplaceView({
  apps,
  readinessFor,
  loading = false,
  error = null,
  onRetry,
  unavailable = false,
}) {
  const [view, setView] = useState(MARKETPLACE_VIEWS.ALL);
  const [search, setSearch] = useState("");
  const state = useMemo(
    () => marketplaceState(apps, { view, search }, readinessFor),
    [apps, view, search, readinessFor],
  );

  if (unavailable) {
    return (
      <EmptyState
        variant="no-results"
        icon="solar:plug-circle-linear"
        title="The connector catalog is not available"
        description="This deployment has the connector catalog turned off."
      />
    );
  }
  if (error) {
    return (
      <ErrorState
        title="Couldn't load the connector catalog"
        detail="Check your connection and try again."
        onRetry={onRetry}
      />
    );
  }

  const searching = Boolean(search.trim());
  return (
    <Box>
      <ListToolbar>
        <FormSearchField
          searchQuery={search}
          onChange={(event) => setSearch(event.target.value)}
          placeholder="Search connectors"
          inputProps={{ "aria-label": "Search connectors" }}
          sx={{ width: 280 }}
        />
        <Stack direction="row" spacing={1} role="group" aria-label="Filter">
          <Chip
            size="small"
            clickable
            label={`All (${state.total})`}
            variant={view === MARKETPLACE_VIEWS.ALL ? "filled" : "outlined"}
            aria-pressed={view === MARKETPLACE_VIEWS.ALL}
            onClick={() => setView(MARKETPLACE_VIEWS.ALL)}
          />
          <Chip
            size="small"
            clickable
            label={`Connected (${state.connectedCount})`}
            variant={
              view === MARKETPLACE_VIEWS.CONNECTED ? "filled" : "outlined"
            }
            aria-pressed={view === MARKETPLACE_VIEWS.CONNECTED}
            onClick={() => setView(MARKETPLACE_VIEWS.CONNECTED)}
          />
        </Stack>
      </ListToolbar>

      {loading && !state.total ? (
        <ContentSkeleton variant="rows" rows={6} label="Loading connectors" />
      ) : state.rows.length === 0 ? (
        view === MARKETPLACE_VIEWS.CONNECTED && !searching ? (
          <EmptyState
            variant="no-results"
            icon="solar:plug-circle-linear"
            title={NO_CONFIRMED_CONNECTIONS}
            description="Connectors appear here once the gateway confirms it can reach them."
          />
        ) : (
          <EmptyState
            variant="no-results"
            icon="solar:magnifer-linear"
            title={
              searching ? "No connectors match your search" : "No connectors"
            }
            onClearFilters={searching ? () => setSearch("") : undefined}
          />
        )
      ) : (
        <Table size="small" aria-label="Connector marketplace">
          <TableHead>
            <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
              <TableCell>Connector</TableCell>
              <TableCell>Status</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {state.rows.map(({ app, confirmed, notConfirmed, reason }) => (
              <TableRow
                key={app.id}
                hover
                data-testid={`marketplace-row-${app.id}`}
                sx={{ height: ROW_HEIGHT.default }}
              >
                <TableCell>
                  <Stack direction="row" spacing={1.5} alignItems="center">
                    <AppLogo app={app} size={24} />
                    <Box sx={{ minWidth: 0 }}>
                      <Typography variant="s1" color="text.primary" noWrap>
                        {app.name}
                      </Typography>
                      {app.description ? (
                        <Typography
                          variant="s3"
                          color="text.secondary"
                          noWrap
                          component="div"
                        >
                          {app.description}
                        </Typography>
                      ) : null}
                    </Box>
                  </Stack>
                </TableCell>
                <TableCell>
                  {confirmed ? (
                    <StatusBadge
                      status="connected"
                      label="Connected"
                      role="success"
                    />
                  ) : notConfirmed ? (
                    <Stack spacing={0.5} alignItems="flex-start">
                      <StatusBadge
                        status="not_confirmed"
                        label={NOT_CONFIRMED_LABEL}
                        role="warning"
                      />
                      <Typography variant="s3" color="text.secondary">
                        {reason}
                      </Typography>
                    </Stack>
                  ) : null}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
    </Box>
  );
}

MarketplaceView.propTypes = {
  apps: PropTypes.arrayOf(PropTypes.object),
  readinessFor: PropTypes.func.isRequired,
  loading: PropTypes.bool,
  error: PropTypes.any,
  onRetry: PropTypes.func,
  unavailable: PropTypes.bool,
};
