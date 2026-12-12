import React from "react";
import PropTypes from "prop-types";

import {
  eventTimeIso,
  eventTimeTitle,
  formatEventRange,
} from "../utils/eventTime";

// A window as two <time> elements, "Oct 26, 05:33 AM to Nov 25, 05:33 AM":
// both ends name their day (a bare "05:33 AM" end would make a 30-day window
// read as zero-length), each with its full timestamp as the title. An
// unreadable end falls back to its raw value.
export default function EventRangeTimes({ start, end }) {
  const text = formatEventRange(start, end);
  if (!text) {
    return (
      <>
        {start || ""} to {end || ""}
      </>
    );
  }
  const [from, to] = text.split(" to ");
  return (
    <>
      <time dateTime={eventTimeIso(start)} title={eventTimeTitle(start)}>
        {from}
      </time>{" "}
      to{" "}
      <time dateTime={eventTimeIso(end)} title={eventTimeTitle(end)}>
        {to}
      </time>
    </>
  );
}

EventRangeTimes.propTypes = {
  start: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
  end: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
};
