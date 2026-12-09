import { Box, Link } from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import {
  CODE_SANDBOX_NOT_RUNNING,
  CODE_SANDBOX_SETUP_LINK_TEXT,
  evalErrorText,
  isCodeSandboxError,
} from "./evalErrorCauseText";

/**
 * Why an errored eval failed, always visible under its row: a code sandbox
 * this install is not running reads as that, with the way to Setup checks
 * (the eval drawer's setup link); any other error shows its own message.
 */
export default function EvalErrorCause({ ev, sx }) {
  const sandbox = isCodeSandboxError(ev);
  const text = sandbox ? null : evalErrorText(ev);
  return (
    <Box
      data-testid="eval-error-cause"
      title={text || undefined}
      sx={{
        fontSize: 12,
        lineHeight: 1.5,
        color: "text.secondary",
        overflowWrap: "anywhere",
        ...(!sandbox && {
          display: "-webkit-box",
          WebkitBoxOrient: "vertical",
          WebkitLineClamp: 3,
          overflow: "hidden",
        }),
        ...sx,
      }}
    >
      {sandbox ? (
        <>
          {CODE_SANDBOX_NOT_RUNNING}{" "}
          <Link
            component={RouterLink}
            href={paths.ossSetup}
            color="inherit"
            underline="always"
            onClick={(event) => event.stopPropagation()}
          >
            {CODE_SANDBOX_SETUP_LINK_TEXT}
          </Link>{" "}
          to see what to fix.
        </>
      ) : (
        text
      )}
    </Box>
  );
}

EvalErrorCause.propTypes = {
  ev: PropTypes.object.isRequired,
  sx: PropTypes.object,
};
