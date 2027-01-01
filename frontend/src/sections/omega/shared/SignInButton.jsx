import React from "react";
import PropTypes from "prop-types";
import Button from "@mui/material/Button";

import { useSignInAgain } from "./useSignInAgain";

/** For a page whose Future AGI session has ended. */
export default function SignInButton({ testId }) {
  const signIn = useSignInAgain();
  return (
    <Button
      size="small"
      variant="contained"
      color="primary"
      onClick={signIn}
      data-testid={testId}
    >
      Sign in
    </Button>
  );
}

SignInButton.propTypes = { testId: PropTypes.string };
