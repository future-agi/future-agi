import React from "react";
import PropTypes from "prop-types";

import EventTime from "../../components/EventTime";

// A tool's last call is an event: the ruled absolute time in a <time> whose
// title is the full timestamp. A tool never called reads as a dash.
export default function LastCalledCell({ value }) {
  return <EventTime value={value} />;
}

LastCalledCell.propTypes = { value: PropTypes.string };
