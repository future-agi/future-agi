import React from "react";
import PropTypes from "prop-types";

import EventTime from "../components/EventTime";
import { analyticsReadTimestamp } from "./queryState";

// "Overview · Last successful read: 09:06 AM. ..." with the time as a ruled
// <time> (the full timestamp in its title), never an ISO string.
export default function AnalyticsReadLabel({
  query,
  lastSuccessfulAt = 0,
  prefix = "",
  suffix = "",
  short = false,
}) {
  const timestamp = analyticsReadTimestamp(query, lastSuccessfulAt);
  // The page's quiet meta line: "Updated 03:02 PM".
  if (short) {
    return timestamp ? (
      <>
        Updated <EventTime value={timestamp} />
      </>
    ) : (
      "Not loaded yet"
    );
  }
  return (
    <>
      {prefix}
      {timestamp ? (
        <>
          Last successful read: <EventTime value={timestamp} />
        </>
      ) : (
        "No successful read yet"
      )}
      {suffix}
    </>
  );
}

AnalyticsReadLabel.propTypes = {
  query: PropTypes.object.isRequired,
  lastSuccessfulAt: PropTypes.number,
  prefix: PropTypes.string,
  suffix: PropTypes.string,
  short: PropTypes.bool,
};
