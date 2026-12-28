import React from "react";
import PropTypes from "prop-types";

import {
  eventTimeIso,
  eventTimeTitle,
  formatEventTime,
} from "../utils/eventTime";
import { EMPTY } from "../utils/formatters";

// An event's time, as the 1122 ruling reads it: absolute, in a <time> element
// whose title is the full timestamp. `showDate` names the day also for today.
export default function EventTime({ value, fallback = EMPTY, now, showDate }) {
  const iso = eventTimeIso(value);
  if (!iso) return <>{fallback}</>;
  return (
    <time dateTime={iso} title={eventTimeTitle(value)}>
      {formatEventTime(value, { now, showDate })}
    </time>
  );
}

EventTime.propTypes = {
  value: PropTypes.oneOfType([
    PropTypes.string,
    PropTypes.number,
    PropTypes.instanceOf(Date),
  ]),
  fallback: PropTypes.node,
  now: PropTypes.oneOfType([PropTypes.number, PropTypes.instanceOf(Date)]),
  showDate: PropTypes.bool,
};
