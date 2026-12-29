import React from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Button from "@mui/material/Button";

const NOTICES = {
  blocked: {
    message: "Your browser blocked the sign-in window.",
    action: "Continue sign-in",
  },
  closed: {
    message: "Sign-in did not report back.",
    action: "Sign in again",
  },
};

// Shown when the OAuth popup could not open, or read as closed with no word
// from sign-in. For a blocked popup, `onContinue` opens the url already
// issued. After a closed one that url may have been used, so `onSignInAgain`
// asks for a new one.
export default function OAuthSignInNotice({
  notice,
  onContinue,
  onSignInAgain,
}) {
  if (!notice) return null;
  const blocked = notice.reason === "blocked";
  const { message, action } = blocked ? NOTICES.blocked : NOTICES.closed;
  const onAction = blocked ? onContinue : onSignInAgain;
  return (
    <Alert
      severity="warning"
      sx={{ mb: 2 }}
      action={
        onAction ? (
          <Button type="button" color="inherit" size="small" onClick={onAction}>
            {action}
          </Button>
        ) : undefined
      }
    >
      {message}
    </Alert>
  );
}

OAuthSignInNotice.propTypes = {
  notice: PropTypes.shape({
    reason: PropTypes.oneOf(["blocked", "closed"]),
  }),
  onContinue: PropTypes.func,
  onSignInAgain: PropTypes.func,
};
