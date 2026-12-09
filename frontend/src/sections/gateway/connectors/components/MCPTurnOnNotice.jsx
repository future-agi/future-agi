import React from "react";
import PropTypes from "prop-types";
import Typography from "@mui/material/Typography";

// Above a connect or OAuth app save, for an Owner or Admin, when the
// organization's connectors setting cannot be read: that this action turns
// connectors on if they are off (`unreadSentence`, each action its own). `id`
// lets the action's button name it as its description.
//
// While connectors are off it draws nothing: the page banner says so once
// (with the saved servers a turn-on activates), and the action's own label,
// "Connect and turn on connectors" or "Save and turn on connectors", says
// what the click does.
export default function MCPTurnOnNotice({ id, unreadSentence, mcp }) {
  if (mcp?.state !== "unread") return null;
  return (
    <Typography id={id} typography="s2" color="text.secondary">
      {unreadSentence}
    </Typography>
  );
}

MCPTurnOnNotice.propTypes = {
  id: PropTypes.string.isRequired,
  unreadSentence: PropTypes.string.isRequired,
  mcp: PropTypes.shape({
    state: PropTypes.oneOf(["loading", "unread", "off", "on"]).isRequired,
    saved: PropTypes.number,
  }),
};
