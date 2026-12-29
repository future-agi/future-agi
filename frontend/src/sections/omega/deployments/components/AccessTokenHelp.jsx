import React, { useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import { useCanManageDeployments } from "src/sections/omega/code/manageRole";

import { manageAction } from "../detail/manage/manageActions";
import NewTokenDialog from "../detail/manage/NewTokenDialog";
import { isHostOnly } from "../lib/reach";
import { useAccessToken } from "../lib/useAccessToken";
import DeployIcon from "./DeployIcon";

const GIVEN_ONCE =
  "No access token? It is given out once, with the first deploy, and nobody can look it up later. A deploy from the command line may not have shown it.";

/** What a new token does, and the other way in where the server has one. */
const newOne = (deployment) =>
  `Make a new one here: ${deployment.name} restarts with it and answers no calls for a short time, and programs that use the old one need the new one.${
    // Access keys work only at a public address.
    isHostOnly(deployment)
      ? ""
      : " An access key works too: make one under Settings & Scaling."
  }`;

const ASK =
  "Ask an owner or admin of the organization for it, or for a new one.";

/**
 * How to come by the access token of an agent that runs, for who does not have
 * it: the server never shows it again, and a new one is the only way. Nothing
 * while this tab holds one that works, which then stands on the page itself.
 */
export default function AccessTokenHelp({ deployment }) {
  const held = useAccessToken(deployment.id);
  const canManage = useCanManageDeployments();
  const [isAsking, setIsAsking] = useState(false);
  const { reason } = manageAction(deployment, "token");

  return (
    <>
      {!held && (
        <Box
          data-testid="access-token-help"
          sx={{
            display: "flex",
            flexDirection: { xs: "column", sm: "row" },
            alignItems: { xs: "flex-start", sm: "center" },
            gap: 1.5,
            mb: 1.5,
          }}
        >
          <Typography
            typography="s2"
            color="text.secondary"
            sx={{ flex: 1, minWidth: 0 }}
          >
            {GIVEN_ONCE} {canManage ? newOne(deployment) : ASK}
            {canManage && reason && ` ${reason}`}
          </Typography>
          {canManage && (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={Boolean(reason)}
              onClick={() => setIsAsking(true)}
              startIcon={<DeployIcon name="key" size={16} />}
              sx={{ flexShrink: 0 }}
              data-testid="access-token-help-new"
            >
              New access token
            </Button>
          )}
        </Box>
      )}
      {/* Stays while it shows the new token, which this tab then holds. */}
      {isAsking && (
        <NewTokenDialog
          deployment={deployment}
          onClose={() => setIsAsking(false)}
        />
      )}
    </>
  );
}

AccessTokenHelp.propTypes = { deployment: PropTypes.object.isRequired };
