import React from "react";
import { Typography, Link } from "@mui/material";
import PropTypes from "prop-types";
import {
  replayBlockPropsForUrl,
  withoutUrlUserinfo,
} from "src/utils/replay-block";

const LinkifiedTypography = ({ text, ...typographyProps }) => {
  const urlRegex = /(https?:\/\/[^\s]+)/g;
  const parts = text.split(urlRegex);

  return (
    <Typography component="span" {...typographyProps}>
      {parts.map((part, index) => {
        // Check if the part is a valid URL
        if (urlRegex.test(part)) {
          // Remove trailing punctuation like .,),] etc.
          const cleanUrl = part.replace(/[\s'")\],.!?]*$/, "");
          const trailing = part.slice(cleanUrl.length);

          return (
            <React.Fragment key={index}>
              {/* Not recorded by Session Replay unless a same-origin app
                  link; written without a user name or password. */}
              <Link
                {...replayBlockPropsForUrl(cleanUrl)}
                color="inherit"
                href={withoutUrlUserinfo(cleanUrl)}
                target="_blank"
                rel="noopener noreferrer"
              >
                {cleanUrl}
              </Link>
              {trailing}
            </React.Fragment>
          );
        } else {
          return <React.Fragment key={index}>{part}</React.Fragment>;
        }
      })}
    </Typography>
  );
};

LinkifiedTypography.propTypes = {
  text: PropTypes.string.isRequired,
};

export default LinkifiedTypography;
