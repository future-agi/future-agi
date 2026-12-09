import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";

import StatusBadge from "src/components/status-badge/StatusBadge";
import StackedRowCards from "../components/StackedRowCards";
import EventTime from "../components/EventTime";
import { EMPTY } from "../utils/formatters";
import { STATUS_ROLE } from "./deliveryStatusRole";
import { deliveryState } from "./webhookEvents";

const count = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

/**
 * Webhook deliveries below 640px (shell contract section 5): one stacked
 * card per delivery instead of the grid. The event leads, its status pill
 * sits top right, then the webhook, when it was sent, attempts and response,
 * and the error line when there is one. A tap or Enter opens the delivery's
 * drawer, where Try again lives.
 */
export default function DeliveryCards({ rows, onOpen, eventLabel, errorOf }) {
  return (
    <StackedRowCards
      aria-label="Deliveries"
      rows={rows || []}
      getId={(d) => d.id}
      onOpen={onOpen}
      renderTitle={(d) => eventLabel(d.event_type) || EMPTY}
      renderMeta={(d) => {
        const error = errorOf(d);
        return [
          d.webhook_name || null,
          d.created_at ? <EventTime key="time" value={d.created_at} /> : null,
          [
            count(Number(d.attempts ?? 0), "attempt"),
            d.last_response_code == null
              ? "No response"
              : `Response ${d.last_response_code}`,
          ].join(" · "),
          error ? (
            <Box key="error" component="span" sx={{ color: "error.main" }}>
              {error}
            </Box>
          ) : null,
        ];
      }}
      renderStatus={(d) => {
        const state = deliveryState(d);
        return (
          <StatusBadge
            status={state.label}
            label={state.label}
            role={STATUS_ROLE[state.tone] || "neutral"}
            size="sm"
          />
        );
      }}
    />
  );
}

DeliveryCards.propTypes = {
  rows: PropTypes.array,
  onOpen: PropTypes.func.isRequired,
  eventLabel: PropTypes.func.isRequired,
  errorOf: PropTypes.func.isRequired,
};
