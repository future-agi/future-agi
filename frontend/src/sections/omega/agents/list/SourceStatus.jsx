import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Link from "@mui/material/Link";
import TableCell from "@mui/material/TableCell";
import TableRow from "@mui/material/TableRow";
import Typography from "@mui/material/Typography";
import { Link as RouterLink } from "react-router-dom";

import {
  DEPLOYMENTS_OFF_TEXT,
  deploymentsOffHint,
  isDeploymentsOff,
} from "../../deployments/lib/engineHint";
import { LOCAL_PROBLEM, LocalRegistryError } from "../api/localRegistry";
import { studioConnectPath } from "../lib/links";

/** This page's exact origin, the one Studio has to be started to trust. */
export const hostOrigin = () => window.location.origin;

export const ORIGIN_REFUSED_TEXT =
  "This Studio server doesn't trust this page. Start Omega with --embed-origin";
const ORIGIN_REFUSED_SUFFIX = "(omega dev or omega serve).";
export const NOT_READY_TEXT = "Studio is still connecting";
export const UNAVAILABLE_TEXT = "Couldn't read local agents";

/** The origin-refused sentence with this page's origin, as one string. */
export const originRefusedSentence = (origin = hostOrigin()) =>
  `${ORIGIN_REFUSED_TEXT} ${origin} ${ORIGIN_REFUSED_SUFFIX}`;

/**
 * What a source needs the user to know, or null when it is fine.
 * { source, text, hint?: node, retry?: true, studio?: true, origin?: string }
 * `canManage`: a workspace owner or admin, who is shown the set-up step when
 * Deployments are off (deployments/lib/engineHint.jsx).
 */
export function hostedStatus(query, { canManage = false } = {}) {
  if (!query.isError) return null;
  if (isDeploymentsOff(query.error))
    return {
      source: "hosted",
      text: DEPLOYMENTS_OFF_TEXT,
      hint: deploymentsOffHint(query.error, { canManage }),
      retry: true,
    };
  return {
    source: "hosted",
    text: "Hosted agents couldn't load.",
    retry: true,
  };
}

export function localStatus(query) {
  if (!query.isError) return null;
  const error = query.error;
  if (error instanceof LocalRegistryError) {
    if (error.kind === LOCAL_PROBLEM.notConnected)
      return {
        source: "local",
        text: "Connect an Omega server to see local agents",
        studio: true,
      };
    if (error.kind === LOCAL_PROBLEM.needsStudio)
      return {
        source: "local",
        text: "Local agents need the server connected in Studio",
        studio: true,
      };
    if (error.kind === LOCAL_PROBLEM.originRefused)
      return {
        source: "local",
        text: ORIGIN_REFUSED_TEXT,
        origin: hostOrigin(),
        afterOrigin: ORIGIN_REFUSED_SUFFIX,
      };
    if (error.kind === LOCAL_PROBLEM.notReady)
      return { source: "local", text: NOT_READY_TEXT, retry: true };
    if (error.kind === LOCAL_PROBLEM.unavailable)
      return { source: "local", text: UNAVAILABLE_TEXT, retry: true };
  }
  return { source: "local", text: "Local agents couldn't load.", retry: true };
}

function StatusBody({ status, onRetry }) {
  return (
    <Box
      sx={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 1.5 }}
    >
      <Typography typography="s1" color="text.secondary">
        {status.text}
        {status.origin && (
          <>
            {" "}
            <Box
              component="code"
              data-testid="local-embed-origin"
              sx={{
                fontFamily:
                  'ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace',
                color: "text.primary",
                overflowWrap: "anywhere",
              }}
            >
              {status.origin}
            </Box>
            {status.afterOrigin && ` ${status.afterOrigin}`}
          </>
        )}
      </Typography>
      {status.retry && (
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          aria-label={`Retry ${status.source} agents`}
          onClick={onRetry}
        >
          Retry
        </Button>
      )}
      {status.studio && (
        <Link
          component={RouterLink}
          to={studioConnectPath()}
          underline="hover"
          typography="s1"
          fontWeight="fontWeightMedium"
        >
          Open Studio
        </Link>
      )}
      {status.hint && (
        <Typography
          typography="s2"
          color="text.secondary"
          component="p"
          data-testid={`source-hint-${status.source}`}
          sx={{ flexBasis: "100%", overflowWrap: "anywhere" }}
        >
          {status.hint}
        </Typography>
      )}
    </Box>
  );
}

StatusBody.propTypes = {
  status: PropTypes.object.isRequired,
  onRetry: PropTypes.func,
};

/** A status row inside the agents table, one cell across every column. */
export function SourceStatusRow({ status, onRetry, columns }) {
  return (
    <TableRow data-testid={`source-status-${status.source}`}>
      <TableCell colSpan={columns} sx={{ borderColor: "divider", py: 1.25 }}>
        <StatusBody status={status} onRetry={onRetry} />
      </TableCell>
    </TableRow>
  );
}

SourceStatusRow.propTypes = {
  status: PropTypes.object.isRequired,
  onRetry: PropTypes.func,
  columns: PropTypes.number.isRequired,
};

/** The same status as a card (phone, or under an empty state). */
export function SourceStatusCard({ status, onRetry }) {
  return (
    <Box
      data-testid={`source-status-${status.source}`}
      sx={{
        p: 1.5,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: "background.paper",
      }}
    >
      <StatusBody status={status} onRetry={onRetry} />
    </Box>
  );
}

SourceStatusCard.propTypes = {
  status: PropTypes.object.isRequired,
  onRetry: PropTypes.func,
};
