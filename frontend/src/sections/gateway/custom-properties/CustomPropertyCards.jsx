import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";

import EventTime from "../components/EventTime";
import { GatewayStatusChip } from "../components/frame";
import StackedRowCards from "../components/StackedRowCards";
import { GATEWAY_MONO } from "../utils/fonts";

/**
 * Custom properties below 640px (shell contract section 5): one stacked card
 * per property instead of the grid. The property name leads, a "Not recorded"
 * pill sits top right for a reserved name, with Edit and Delete beside it.
 */
export default function CustomPropertyCards({
  rows,
  typeLabel,
  reserved,
  renderActions,
  showStoredDefault,
}) {
  return (
    <StackedRowCards
      aria-label="Custom properties"
      rows={rows || []}
      getId={(p) => p.id}
      renderTitle={(p) => (
        <Box component="span" sx={{ fontFamily: GATEWAY_MONO }}>
          {p.name}
        </Box>
      )}
      renderMeta={(p) => {
        const allowed = p.allowed_values || [];
        const hasDefault =
          p.default_value !== null && p.default_value !== undefined;
        return [
          p.description || null,
          [
            typeLabel(p.property_type),
            p.required ? "Required" : "Optional",
          ].join(" · "),
          allowed.length ? `Allowed: ${allowed.join(", ")}` : "Any value",
          showStoredDefault && hasDefault
            ? `Stored default (not applied): ${String(p.default_value)}`
            : null,
          p.created_at ? (
            <span key="added">
              Added <EventTime value={p.created_at} />
            </span>
          ) : null,
        ];
      }}
      renderStatus={(p) => (
        <>
          {reserved(p.name) ? (
            <GatewayStatusChip tone="warning" label="Not recorded" />
          ) : null}
          {renderActions(p)}
        </>
      )}
    />
  );
}

CustomPropertyCards.propTypes = {
  rows: PropTypes.array,
  typeLabel: PropTypes.func.isRequired,
  reserved: PropTypes.func.isRequired,
  renderActions: PropTypes.func.isRequired,
  showStoredDefault: PropTypes.bool,
};
