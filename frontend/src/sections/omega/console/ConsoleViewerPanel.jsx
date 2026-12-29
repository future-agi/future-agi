import React, { useState } from "react";
import PropTypes from "prop-types";
import Button from "@mui/material/Button";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";

import OmegaEmptyState from "src/sections/omega/shell/OmegaEmptyState";

import { NO_WORKSPACE_COPY, OPERATOR_COPY, VIEWER_COPY } from "./console-copy";
import { MINT_STATE } from "./session-assertion";

// What a viewer, an operator or a member without a workspace seat sees at
// /dashboard/console/* instead of the frame (CP P10):
// no frame is created, so no key is minted and nothing loads from the Console.
// "Check again" asks the session exchange once (a role or workspace seat may
// have changed since the page loaded); the key it returns is never used and
// simply expires. Any 403 means "not admitted". Only no answer, a 5xx or a 429
// is "couldn't check".
const NOT_ADMITTED = new Set([
  MINT_STATE.VIEWER,
  MINT_STATE.OPERATOR,
  MINT_STATE.NO_WORKSPACE,
  MINT_STATE.REFUSED,
]);

const VARIANTS = {
  viewer: { copy: VIEWER_COPY, testId: "omega-console-viewer" },
  operator: { copy: OPERATOR_COPY, testId: "omega-console-operator" },
  "no-workspace": {
    copy: NO_WORKSPACE_COPY,
    testId: "omega-console-no-workspace",
  },
};

export default function ConsoleViewerPanel({
  checkAccess,
  onAllowed,
  onRefused,
  variant = "viewer",
}) {
  const [state, setState] = useState("idle");
  const { copy, testId } = VARIANTS[variant];

  const check = async () => {
    setState("checking");
    try {
      await checkAccess();
      setState("idle");
      onAllowed();
    } catch (error) {
      setState(NOT_ADMITTED.has(error?.state) ? "still" : "failed");
      if (error?.state !== variant) onRefused?.(error?.state);
    }
  };

  const note =
    state === "still" ? copy.still : state === "failed" ? copy.failed : null;

  return (
    <Stack
      data-testid={testId}
      data-state={state}
      sx={{ flex: 1, minHeight: 0 }}
    >
      <OmegaEmptyState
        icon="console"
        // The panel is the whole page, so its title is the page's heading.
        headingComponent="h1"
        title={copy.title}
        description={copy.body}
        action={
          <Stack spacing={1} alignItems="center">
            <Button
              variant="outlined"
              size="small"
              color="inherit"
              onClick={check}
              disabled={state === "checking"}
            >
              {state === "checking" ? copy.checking : copy.check}
            </Button>
            {note && (
              <Typography
                variant="s2"
                color="text.secondary"
                aria-live="polite"
                data-testid="omega-console-viewer-note"
              >
                {note}
              </Typography>
            )}
          </Stack>
        }
      />
    </Stack>
  );
}

ConsoleViewerPanel.propTypes = {
  /** Resolves when the exchange now admits this user; rejects with its error. */
  checkAccess: PropTypes.func.isRequired,
  onAllowed: PropTypes.func.isRequired,
  /** Told a refusal that is not this panel's, so a changed role gets its words. */
  onRefused: PropTypes.func,
  variant: PropTypes.oneOf(["viewer", "operator", "no-workspace"]),
};
