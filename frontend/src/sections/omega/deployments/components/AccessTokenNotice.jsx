import React from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import { replayBlockProps } from "src/utils/replay-block";

import { COPY_ERROR_MESSAGE } from "../lib/copyText";
import { absoluteTime } from "../lib/format";
import {
  forgetAccessToken,
  hideAccessToken,
  markAccessTokenSaved,
} from "../lib/accessTokens";
import { useAccessTokenEntry } from "../lib/useAccessToken";
import CopyField from "./CopyField";
import DeployIcon from "./DeployIcon";

const COPY_IT =
  "Copy it now and keep it safe: it is gone when you close or reload this page. Programs send it with every call to this deployment, as a bearer token. If you lose it, make a new one under Settings.";
const MAYBE_REPLACED =
  "A new token was asked for, and it is not certain what came of it, so this one may no longer work. If calls with it are refused, make a new one under Settings.";

const NOT_RECEIVED =
  "You asked for a new one here, and a newer one was made, but it did not reach this page.";

/** What the notice says about the token under it. */
function wordsOf({ asked, byOther, doubtful, worksUntil }) {
  if (worksUntil && asked && !byOther)
    return `${NOT_RECEIVED} This one works until ${absoluteTime(worksUntil)}, or until you make another one under Settings. Programs need that one then.`;
  if (worksUntil)
    return `A newer access token was made after this one. This one works until ${absoluteTime(worksUntil)}. Give programs the new one before that, or make another one under Settings.`;
  return doubtful ? MAYBE_REPLACED : COPY_IT;
}

/** In place of a token that no call is answered with. */
function DeadToken({ id, severity, testId, canClose, children }) {
  return (
    <Alert
      severity={severity}
      variant="outlined"
      data-testid={testId}
      action={
        canClose ? (
          <Button
            size="small"
            color="inherit"
            onClick={() => forgetAccessToken(id)}
          >
            Close
          </Button>
        ) : null
      }
    >
      {children}
    </Alert>
  );
}

DeadToken.propTypes = {
  id: PropTypes.string.isRequired,
  severity: PropTypes.string.isRequired,
  testId: PropTypes.string.isRequired,
  canClose: PropTypes.bool,
  children: PropTypes.node,
};

/**
 * The deployment's access token, while this tab holds it for the person
 * signed in (it is shown once, in the reply that minted it) and until they put
 * it away. Studio and programs that call the deployment send it as a bearer
 * token. `name` says whose it is where several deployments are on the page.
 */
export default function AccessTokenNotice({ id, name, canHide = true }) {
  const entry = useAccessTokenEntry(id);
  if (!entry) return null;
  if (entry.unused)
    // Also when it was copied and put away: it never worked and never will.
    return (
      <DeadToken
        id={id}
        severity="error"
        testId="access-token-unused"
        canClose={canHide}
      >
        The new access token{name && ` of ${name}`} does not work: the restart
        that was to put it into use failed. The token from before still works.
        Make a new one under Settings when you want to replace it.
      </DeadToken>
    );
  if (entry.replaced)
    // Also when it was put away: programs that send it are refused now.
    return (
      <DeadToken
        id={id}
        severity="warning"
        testId="access-token-replaced"
        canClose={canHide}
      >
        The access token{name && ` of ${name}`} you got on this page no longer
        works
        {entry.asked && !entry.byOther
          ? `. ${NOT_RECEIVED} Make another one under Settings.`
          : ": a newer one was made in another tab or by somebody else. Use that one, or make another one under Settings."}
      </DeadToken>
    );
  if (entry.hidden) return null;
  return (
    <Box
      {...replayBlockProps()}
      data-testid="access-token-notice"
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 1,
        p: 1.5,
        borderRadius: 1,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
      }}
    >
      <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
        <DeployIcon name="key" size={16} sx={{ color: "primary.main" }} />
        <Typography typography="s1" fontWeight="fontWeightMedium">
          Access token{name && ` of ${name}`}
        </Typography>
        {canHide && (
          <Button
            size="small"
            color="inherit"
            onClick={() => hideAccessToken(id)}
            sx={{ ml: "auto" }}
            data-testid="access-token-hide"
          >
            I have saved it
          </Button>
        )}
      </Box>
      <Typography typography="s2" color="text.secondary">
        {wordsOf(entry)}
      </Typography>
      <CopyField
        value={entry.token}
        label="access token"
        secret
        testId="access-token"
        failureMessage={COPY_ERROR_MESSAGE}
        onCopied={() => markAccessTokenSaved(id)}
      />
    </Box>
  );
}

AccessTokenNotice.propTypes = {
  id: PropTypes.string.isRequired,
  name: PropTypes.string,
  /** Leave the button out where the surrounding dialog closes the notice. */
  canHide: PropTypes.bool,
};
