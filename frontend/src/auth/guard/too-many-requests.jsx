import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";

import { TOO_MANY_REQUESTS_TITLE, tooManyRequestsText } from "../startup-wait";

/**
 * The whole page while the start-up read waits after a 429. It has no button:
 * asking sooner would only be refused again.
 */
export default function TooManyRequests({ waitMs }) {
  return (
    <Box
      role="status"
      sx={{
        minHeight: "100vh",
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        justifyContent: "center",
        gap: 1,
        px: 3,
        textAlign: "center",
        bgcolor: "background.default",
      }}
    >
      <Typography
        component="h1"
        typography="m2"
        fontWeight="fontWeightSemiBold"
        color="text.primary"
      >
        {TOO_MANY_REQUESTS_TITLE}
      </Typography>
      <Typography
        typography="s1"
        color="text.secondary"
        sx={{ maxWidth: 440, textWrap: "balance" }}
      >
        {tooManyRequestsText(waitMs)}
      </Typography>
    </Box>
  );
}

TooManyRequests.propTypes = {
  waitMs: PropTypes.number.isRequired,
};
