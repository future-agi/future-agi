import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";

import StackedRowCards from "../../components/StackedRowCards";
import { GatewayStatusChip } from "../../components/frame";
import EventTime from "../../components/EventTime";
import { EMPTY } from "../../utils/formatters";
import { CopyRuleId } from "./RuleIdentity";

/**
 * The requests a guardrail matched, below 640px (shell contract section 5):
 * one stacked card per request. The rule leads, the action pill sits top
 * right, and meta lines show the time, why it matched (when recorded), then
 * status code, model and API key. A tap or Enter opens the request in the logs.
 */
export default function TriggeredRequestCards({
  rows,
  onOpen,
  actions,
  reasonText,
}) {
  return (
    <StackedRowCards
      aria-label="Matched requests"
      rows={rows || []}
      getId={(r) => r.id}
      onOpen={onOpen}
      renderTitle={(r) => r.ruleLabel || EMPTY}
      renderMeta={(r) => [
        <EventTime key="time" value={r.time} />,
        // No Why line when the gateway recorded no reason.
        r.reason ? reasonText(r.reason) : null,
        [r.statusCode ? String(r.statusCode) : null, r.model, r.key]
          .filter(Boolean)
          .join(" · "),
      ]}
      renderStatus={(r) => (
        <Box sx={{ display: "grid", justifyItems: "end" }}>
          {actions[r.action] ? (
            <GatewayStatusChip
              tone={actions[r.action].tone}
              label={actions[r.action].label}
              showIcon={false}
            />
          ) : (
            r.action || null
          )}
          {r.rule && <CopyRuleId id={r.rule} touch />}
        </Box>
      )}
    />
  );
}

TriggeredRequestCards.propTypes = {
  rows: PropTypes.array,
  onOpen: PropTypes.func.isRequired,
  actions: PropTypes.object.isRequired,
  reasonText: PropTypes.func.isRequired,
};
