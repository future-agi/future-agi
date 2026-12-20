import { Box, Chip, Typography } from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import { fDate } from "src/utils/format-time";
import ActionMenu from "./ActionMenu";
import { KeyStatusChip } from "./KeyExpiryStatus";
import { keyAccessLabel } from "./keyScopes";

const createdOn = (value) => {
  if (!value) return "";
  const date = new Date(value);
  return isNaN(date.getTime()) ? "" : fDate(date);
};

// One key as a card: the grid's columns do not fit a phone. Shows the key
// name and its status, the masked key hint the server sent, the created date,
// and the same actions menu as the grid row. The secret hint stays off it.
function KeyCard({ row, onRefresh }) {
  const created = createdOn(row.created_at);
  return (
    <Box
      data-testid="key-card"
      sx={{
        display: "flex",
        alignItems: "flex-start",
        gap: 1,
        p: 1.5,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: "background.paper",
      }}
    >
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            flexWrap: "wrap",
            gap: 0.5,
          }}
        >
          <Typography
            variant="body2"
            sx={{ fontWeight: 600, minWidth: 0, wordBreak: "break-word" }}
          >
            {row.key_name}
          </Typography>
          <KeyStatusChip row={row} />
          {row.scope === "observe:read" && (
            <Chip
              label="Read-only"
              title={keyAccessLabel(row.scope)}
              variant="outlined"
              size="small"
            />
          )}
        </Box>
        <Typography
          variant="body2"
          sx={{
            mt: 0.5,
            fontFamily: "Menlo, Consolas, monospace",
            fontSize: 12,
            color: "text.secondary",
            wordBreak: "break-all",
          }}
        >
          {row.api_key}
        </Typography>
        {created && (
          <Typography
            variant="caption"
            sx={{ display: "block", mt: 0.5, color: "text.disabled" }}
          >
            Created {created}
          </Typography>
        )}
      </Box>
      <ActionMenu data={row} onRefresh={onRefresh} mobile />
    </Box>
  );
}

KeyCard.propTypes = {
  row: PropTypes.object.isRequired,
  onRefresh: PropTypes.func,
};

export default function KeyCards({ rows, isLoading, onRefresh }) {
  if (rows.length === 0) {
    return (
      <Typography variant="body2" sx={{ color: "text.secondary", py: 2 }}>
        {isLoading ? "Loading keys…" : "No keys found"}
      </Typography>
    );
  }
  return (
    <Box
      role="list"
      aria-label="Keys"
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 1,
        flex: 1,
        minHeight: 0,
        overflowY: "auto",
      }}
    >
      {rows.map((row) => (
        <Box role="listitem" key={row.id}>
          <KeyCard row={row} onRefresh={onRefresh} />
        </Box>
      ))}
    </Box>
  );
}

KeyCards.propTypes = {
  rows: PropTypes.array.isRequired,
  isLoading: PropTypes.bool,
  onRefresh: PropTypes.func,
};
