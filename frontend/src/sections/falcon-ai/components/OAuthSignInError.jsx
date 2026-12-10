import React, { useId } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";
import { repeatsStoredError } from "../hooks/useOAuthPopup";

const SIGN_IN_SERVER_LABEL = "Message from the connector's sign-in server:";

// A connector's sign-in failure. `error.message` is the app's own sentence.
// `error.serverMessage` is the text a sign-in callback reported, which can be
// the connector's sign-in server's own words: it sits below the app's sentence
// in a box of its own, under a label that says where it came from, and is only
// ever plain text. Nothing shows when the failure repeats the connector's
// stored error, which the page shows already.
export default function OAuthSignInError({ error, storedError }) {
  const labelId = useId();
  if (!error?.message) return null;
  const { message, serverMessage } = error;
  if (repeatsStoredError(serverMessage || message, storedError)) return null;
  if (!serverMessage) {
    return (
      <Alert severity="error" sx={{ mb: 2 }}>
        {message}
      </Alert>
    );
  }
  return (
    <Alert severity="error" sx={{ mb: 2 }}>
      <AlertTitle>{message}</AlertTitle>
      <Box
        role="group"
        aria-labelledby={labelId}
        sx={{
          mt: 1,
          px: 1.5,
          py: 1,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "6px",
          bgcolor: "background.paper",
        }}
      >
        <Typography
          id={labelId}
          component="p"
          sx={{
            typography: "s3",
            fontWeight: "fontWeightMedium",
            color: "text.secondary",
          }}
        >
          {SIGN_IN_SERVER_LABEL}
        </Typography>
        <Typography
          component="p"
          sx={{
            typography: "s1",
            color: "text.primary",
            mt: 0.25,
            whiteSpace: "pre-wrap",
            overflowWrap: "anywhere",
          }}
        >
          {serverMessage}
        </Typography>
      </Box>
    </Alert>
  );
}

OAuthSignInError.propTypes = {
  error: PropTypes.shape({
    message: PropTypes.string,
    serverMessage: PropTypes.string,
  }),
  storedError: PropTypes.string,
};
