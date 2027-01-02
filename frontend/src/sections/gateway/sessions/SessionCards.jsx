import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";

import StackedRowCards from "../components/StackedRowCards";
import { GatewayStatusChip } from "../components/frame";
import EventTime from "../components/EventTime";
import { EMPTY } from "../utils/formatters";
import CopyReference from "../logs/CopyReference";
import {
  sessionStartedAt,
  sessionStatus,
  sessionTitle,
  shortReference,
} from "./sessionStatus";

// A moment as a <time> with the full timestamp as its title.
function When({ label, value }) {
  return (
    <Box component="span">
      {label} {value ? <EventTime value={value} /> : EMPTY}
    </Box>
  );
}
When.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string,
};

const count = (n, word) => `${n.toLocaleString()} ${word}${n === 1 ? "" : "s"}`;

/**
 * Sessions below 640px (shell contract section 5): one stacked card per
 * session instead of the grid. The session's name leads ("Unnamed session"
 * when it is only its id), its status pill sits top right with Copy session
 * reference and the row's close menu next to it (outside the card's button,
 * so copying does not open the session; the id is not content, 1122 ruling
 * A6), and meta lines read an unnamed session's short reference, started, last
 * request, then requests and cost. A tap or Enter opens the session.
 */
export default function SessionCards({ rows, onOpen, renderAction, costOf }) {
  return (
    <StackedRowCards
      aria-label="Sessions"
      rows={rows || []}
      getId={(s) => s.id}
      onOpen={onOpen}
      renderTitle={(s) => sessionTitle(s)}
      renderMeta={(s) => [
        shortReference(s) && (
          <span key="reference" title={s.session_id}>
            {shortReference(s)}
          </span>
        ),
        <When key="started" label="Started" value={sessionStartedAt(s)} />,
        s.last_request_at ? (
          <When key="last" label="Last request" value={s.last_request_at} />
        ) : null,
        [
          count(Number(s.stats?.request_count ?? 0), "request"),
          costOf ? costOf(s) : null,
        ]
          .filter(Boolean)
          .join(" · "),
      ]}
      renderStatus={(s) => {
        const st = sessionStatus(
          s.status,
          s.closed_reason,
          s.idle_timeout_seconds,
        );
        return (
          <>
            <Box component="span" title={st.detail || undefined}>
              <GatewayStatusChip
                tone={st.tone}
                label={st.label}
                showIcon={false}
              />
            </Box>
            {s.session_id ? (
              <CopyReference
                value={s.session_id}
                noun="session"
                compact
                sayValue={Boolean(shortReference(s))}
              />
            ) : null}
          </>
        );
      }}
      renderAction={renderAction}
    />
  );
}

SessionCards.propTypes = {
  rows: PropTypes.array,
  onOpen: PropTypes.func.isRequired,
  renderAction: PropTypes.func,
  costOf: PropTypes.func,
};
