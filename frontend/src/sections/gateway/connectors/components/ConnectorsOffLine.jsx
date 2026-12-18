import React, { useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import { paths } from "src/routes/paths";
import { CONNECTORS_OFF } from "../mcp-turn-on";

export default function ConnectorsOffLine({
  canManage,
  canConnect,
  oauthReleased,
  offerHandoff = canConnect && !canManage,
  saved,
  hasSavedConnections,
}) {
  const [result, setResult] = useState(null);
  const catalogUrl = () =>
    new URL(paths.dashboard.gateway.integrations, window.location.origin).href;
  async function copy() {
    const url = catalogUrl();
    try {
      await navigator.clipboard.writeText(url);
      setResult({ copied: true });
    } catch {
      setResult({ url });
    }
  }

  const instruction = oauthReleased
    ? canManage
      ? "You turn them on when you connect an app with a key, add a sign-in app, or save an app’s OAuth setup here. You do not need to sign in first."
      : "An admin must turn connectors on. Connecting an app with a key, adding a sign-in app, or saving an app’s OAuth setup in the catalog turns them on."
    : `${canManage ? "" : "An admin must turn connectors on. "}Connecting an app from the catalog turns them on.`;

  return (
    <Alert severity="info" sx={{ "& .MuiAlert-message": { minWidth: 0 } }}>
      <AlertTitle>{CONNECTORS_OFF}</AlertTitle>
      {canConnect && instruction}
      {canConnect && canManage && saved > 0 && (
        <Box component="span" sx={{ display: "block" }}>
          This also enables {saved} saved {saved === 1 ? "server" : "servers"}{" "}
          in your organization&apos;s configuration.
        </Box>
      )}
      {hasSavedConnections && (
        <Box component="span" sx={{ display: "block" }}>
          Saved connections stay in your organization’s configuration while
          connectors are off.
        </Box>
      )}
      {offerHandoff && (
        <Box
          sx={{
            mt: 0.5,
            display: "flex",
            flexWrap: "wrap",
            alignItems: "center",
            gap: 1,
          }}
        >
          <Button
            size="small"
            variant="contained"
            color="primary"
            onClick={copy}
            sx={(theme) => ({
              minHeight: "44px",
              minWidth: "44px",
              maxWidth: "100%",
              overflowWrap: "anywhere",
              "&:focus-visible, &.Mui-focusVisible": {
                outline: "2px solid",
                outlineColor: "border.focus",
                outlineOffset: 2,
              },
              ...(theme.palette.mode === "dark" && {
                bgcolor: "text.primary",
                color: "background.paper",
                "&:hover": { bgcolor: "grey.300" },
              }),
            })}
          >
            Copy link for an admin
          </Button>
          <Typography
            component="span"
            role="status"
            typography="s2"
            sx={{ overflowWrap: "anywhere" }}
          >
            {result?.copied
              ? "Link copied"
              : result?.url && (
                  <>
                    Copy the link below.
                    <br />
                    {result.url}
                  </>
                )}
          </Typography>
        </Box>
      )}
    </Alert>
  );
}

ConnectorsOffLine.propTypes = {
  canManage: PropTypes.bool,
  canConnect: PropTypes.bool,
  oauthReleased: PropTypes.bool,
  offerHandoff: PropTypes.bool,
  saved: PropTypes.number,
  hasSavedConnections: PropTypes.bool,
};
