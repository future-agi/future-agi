import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import { COPY_ERROR_MESSAGE } from "../lib/copyText";
import { hideAccessToken, markAccessTokenSaved } from "../lib/accessTokens";
import { useShownAccessToken } from "../lib/useAccessToken";
import CopyField from "./CopyField";
import DeployIcon from "./DeployIcon";

/**
 * The deployment's access token, while this tab holds it (it is shown once,
 * in the reply that minted it) and until the person puts it away. Studio and
 * programs that call the deployment send it as a bearer token.
 */
export default function AccessTokenNotice({ id, canHide = true }) {
  const token = useShownAccessToken(id);
  if (!token) return null;
  return (
    <Box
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
          Access token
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
        Copy it now and keep it safe: it is gone when you close or reload this
        page. Programs send it with every call to this deployment, as a bearer
        token. If you lose it, make a new one under Settings.
      </Typography>
      <CopyField
        value={token}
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
  /** Leave the button out where the surrounding dialog closes the notice. */
  canHide: PropTypes.bool,
};
