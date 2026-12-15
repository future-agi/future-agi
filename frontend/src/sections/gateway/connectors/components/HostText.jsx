import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";

import { hostSegments, idSegments } from "../connection-summary";

const withBreaks = (segments) =>
  segments.map((segment, index) => (
    <React.Fragment key={index}>
      {segment}
      {index < segments.length - 1 && <wbr />}
    </React.Fragment>
  ));

// Text that holds a hostname or a URL, wrapped only after a dot or a slash: a
// <wbr> follows each, and the text never breaks inside a label, so
// "walkacct.api-us1.com" never splits at its hyphen. Each host in the text is
// kept whole where it fits: it moves to the next line as one piece (a phone's
// "Connected to ActiveCampaign. walkacct.api-us1.com." never leaves "com"
// alone on a line), and only a host wider than the line wraps, at its dots.
// With breaks="id" it holds an ID or an address, which may also wrap after a
// hyphen, an underscore, a colon or an at sign. Text nodes only.
export default function HostText({ children, breaks = "host" }) {
  const sx = { overflowWrap: "normal", wordBreak: "normal" };
  if (breaks === "id") {
    return (
      <Box component="span" data-host-text="" sx={sx}>
        {withBreaks(idSegments(children))}
      </Box>
    );
  }
  return (
    <Box component="span" data-host-text="" sx={sx}>
      {String(children ?? "")
        .split(/(\s+)/)
        .map((word, index) => {
          const segments = hostSegments(word);
          if (segments.length < 2) return word;
          return (
            <Box
              component="span"
              key={index}
              data-host-word=""
              sx={{ display: "inline-block", maxWidth: "100%" }}
            >
              {withBreaks(segments)}
            </Box>
          );
        })}
    </Box>
  );
}

HostText.propTypes = {
  children: PropTypes.string,
  breaks: PropTypes.oneOf(["host", "id"]),
};
