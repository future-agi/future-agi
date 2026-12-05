import React from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Button from "@mui/material/Button";

const MESSAGES = {
  blocked: "Your browser blocked the sign-in window.",
  closed: "The sign-in window was closed before sign-in finished.",
};

// Shown when the OAuth popup could not open or was closed early. The button
// re-opens the url already issued; it does not request a new one.
export default function OAuthSignInNotice({ notice, onContinue }) {
  if (!notice) return null;
  return (
    <Alert
      severity="warning"
      sx={{ mb: 2 }}
      action={
        <Button
          type="button"
          color="inherit"
          size="small"
          onClick={onContinue}
        >
          Continue sign-in
        </Button>
      }
    >
      {MESSAGES[notice.reason] || MESSAGES.closed}
    </Alert>
  );
}

OAuthSignInNotice.propTypes = {
  notice: PropTypes.shape({
    reason: PropTypes.string,
  }),
  onContinue: PropTypes.func.isRequired,
};
