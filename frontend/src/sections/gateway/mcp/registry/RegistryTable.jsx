import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Table from "@mui/material/Table";
import TableBody from "@mui/material/TableBody";
import TableCell from "@mui/material/TableCell";
import TableHead from "@mui/material/TableHead";
import TableRow from "@mui/material/TableRow";
import Typography from "@mui/material/Typography";
import { visuallyHidden } from "@mui/utils";

import StatusBadge from "src/components/status-badge";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";

import RegistryEntryActions from "./RegistryEntryActions";
import { reviewStatusOf, sourceLabel, transportLabel } from "./registryEntry";

export function ReviewStatus({ value }) {
  const status = reviewStatusOf(value);
  return (
    <StatusBadge
      status={status.value}
      label={status.label}
      role={status.role}
      size="sm"
    />
  );
}

ReviewStatus.propTypes = { value: PropTypes.string };

const HEADERS = ["Server", "Version", "Source", "Status", "Remote URL"];

// The registry at desktop widths: one hairline row per entry, the name with
// its description under it, the row menu last. Long names and URLs wrap
// rather than widen the table (1440 px and the 640 px card break both fit).
export default function RegistryTable({ rows, context }) {
  return (
    <Box sx={{ width: 1, overflowX: "auto" }}>
      <Table size="small" aria-label="Registry entries">
        <TableHead>
          <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
            {HEADERS.map((header) => (
              <TableCell key={header}>{header}</TableCell>
            ))}
            <TableCell sx={{ width: 48 }}>
              <Box component="span" sx={visuallyHidden}>
                Actions
              </Box>
            </TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {rows.map((entry) => (
            <TableRow
              key={entry.id}
              hover
              sx={{ height: ROW_HEIGHT.twoLine, verticalAlign: "top" }}
            >
              <TableCell sx={{ minWidth: 200, maxWidth: 360 }}>
                <Typography
                  typography="s1"
                  fontWeight={500}
                  sx={{ wordBreak: "break-word" }}
                >
                  {entry.name}
                </Typography>
                {entry.description ? (
                  <Typography
                    typography="s3"
                    color="text.secondary"
                    sx={{ display: "block", wordBreak: "break-word" }}
                  >
                    {entry.description}
                  </Typography>
                ) : null}
              </TableCell>
              <TableCell>
                <Typography typography="s1">{entry.version}</Typography>
              </TableCell>
              <TableCell sx={{ whiteSpace: "nowrap" }}>
                <Typography typography="s1">{sourceLabel(entry)}</Typography>
              </TableCell>
              <TableCell sx={{ whiteSpace: "nowrap" }}>
                <ReviewStatus value={entry.review_status} />
              </TableCell>
              <TableCell sx={{ minWidth: 160, maxWidth: 320 }}>
                {entry.remote_url ? (
                  <>
                    <Typography typography="s1" sx={{ wordBreak: "break-all" }}>
                      {entry.remote_url}
                    </Typography>
                    <Typography typography="s3" color="text.secondary">
                      {transportLabel(entry.transport)}
                    </Typography>
                  </>
                ) : (
                  <Typography typography="s1" color="text.secondary">
                    None
                  </Typography>
                )}
              </TableCell>
              <TableCell align="right" sx={{ width: 48, py: 0.5 }}>
                <RegistryEntryActions entry={entry} context={context} />
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </Box>
  );
}

RegistryTable.propTypes = {
  rows: PropTypes.array.isRequired,
  context: PropTypes.object.isRequired,
};
