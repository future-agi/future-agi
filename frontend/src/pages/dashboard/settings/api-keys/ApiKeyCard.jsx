import { Box, Typography } from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import { LocalDateTime } from "src/components/date-time/LocalDateTime";
import KeyAccessChip from "src/sections/keys/view/KeyAccessChip";
import { KeyStatusChip } from "src/sections/keys/view/KeyExpiryStatus";
import { parseExpiry } from "src/sections/keys/view/keyExpiry";
import SecretKeyRenderer from "src/sections/keys/view/SecretKeyRenderer";
import { fDate } from "src/utils/format-time";
import CellRenderer from "./CellRenderer";

// Every card has the same five rows, so every row of the grid has one height.
export const API_KEY_CARD_HEIGHT = 196;

const Field = ({ label, children }) => (
  <Box
    sx={{
      display: "grid",
      gridTemplateColumns: "84px minmax(0, 1fr)",
      alignItems: "center",
      columnGap: 1,
      minHeight: 20,
    }}
  >
    <Typography
      component="dt"
      variant="caption"
      sx={{ color: "text.secondary", m: 0 }}
    >
      {label}
    </Typography>
    <Typography
      component="dd"
      variant="body2"
      noWrap
      sx={{ m: 0, minWidth: 0, color: "text.primary" }}
    >
      {children}
    </Typography>
  </Box>
);

Field.propTypes = {
  label: PropTypes.string.isRequired,
  children: PropTypes.node,
};

// One key on a phone: the six table columns do not fit 390 px, so each key is
// a card with its name, status, masked key and secret hints, who created it,
// when, when it expires, and a labelled actions menu.
const ApiKeyCard = (props) => {
  const { data, api } = props;
  if (!data) return null;
  const expiresAt = parseExpiry(data.expires_at);
  return (
    <Box
      data-testid="api-key-card"
      sx={{
        height: "100%",
        display: "flex",
        flexDirection: "column",
        gap: 1,
        px: 1.5,
        py: 1.5,
        whiteSpace: "normal",
        lineHeight: 1.5,
        color: "text.primary",
      }}
    >
      <Box sx={{ display: "flex", alignItems: "center", gap: 1, minWidth: 0 }}>
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            flex: 1,
            minWidth: 0,
          }}
        >
          <Typography
            component="span"
            variant="body2"
            noWrap
            sx={{ fontWeight: "fontWeightMedium", minWidth: 0 }}
          >
            {data.key_name}
          </Typography>
          <KeyStatusChip row={data} />
          <KeyAccessChip scope={data.scope} type={data.type} />
        </Box>
        <Box sx={{ flexShrink: 0 }}>
          <CellRenderer
            data={data}
            api={api}
            value={data.id}
            column={{ colDef: { field: "id" } }}
            showLabel
          />
        </Box>
      </Box>
      <Box
        component="dl"
        sx={{ m: 0, display: "flex", flexDirection: "column", gap: 0.5 }}
      >
        <Field label="API key">
          <SecretKeyRenderer value={data.api_key} />
        </Field>
        <Field label="Secret key">
          <SecretKeyRenderer value={data.secret_key} />
        </Field>
        <Field label="Created by">{data.created_by || "-"}</Field>
        <Field label="Created">
          <LocalDateTime
            value={data.created_at}
            emptyText="No creation date recorded"
          />
        </Field>
        <Field label="Expires">
          {expiresAt ? fDate(expiresAt) : "No expiry"}
        </Field>
      </Box>
    </Box>
  );
};

ApiKeyCard.propTypes = {
  data: PropTypes.object,
  api: PropTypes.object,
};

export default ApiKeyCard;
