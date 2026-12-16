import React from "react";
import PropTypes from "prop-types";

import RangeMenu from "../components/RangeMenu";
import { REQUEST_TIME_WINDOWS, timeRangeLabel } from "./explorerFilters";

const OPTIONS = REQUEST_TIME_WINDOWS.map(({ label, minutes }) => ({
  label,
  value: minutes,
}));

/**
 * The Logs time range as one button and its menu, in place of a second row
 * of segments beside the quick filters: the Last … windows, then Custom range.
 */
export default function TimeRangeMenu({
  timeWindow,
  startedAfter,
  startedBefore,
  onWindow,
  onCustom,
  note,
  sx,
}) {
  return (
    <RangeMenu
      label={timeRangeLabel({ timeWindow, startedAfter, startedBefore })}
      options={OPTIONS}
      value={timeWindow}
      custom={timeWindow == null && Boolean(startedAfter || startedBefore)}
      onSelect={onWindow}
      onCustom={onCustom}
      note={note}
      sx={sx}
    />
  );
}

TimeRangeMenu.propTypes = {
  timeWindow: PropTypes.number,
  startedAfter: PropTypes.string,
  startedBefore: PropTypes.string,
  onWindow: PropTypes.func.isRequired,
  onCustom: PropTypes.func.isRequired,
  note: PropTypes.node,
  sx: PropTypes.object,
};
