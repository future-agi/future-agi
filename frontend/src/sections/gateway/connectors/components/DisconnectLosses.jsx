import React, { useId } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import { ConfirmDialog } from "src/components/custom-dialog";
import { useAffectedVirtualServerBundles } from "../hooks/useVirtualServerFate";
import { reconnectSetupText } from "./disconnect-losses";

function bundleImpactLabel(bundle) {
  if (bundle.impact === "loses_tools") {
    return `${bundle.name} — loses this app’s tools`;
  }
  if (bundle.impact === "left_empty") {
    return bundle.ownServer
      ? `${bundle.name} — left empty (and its tool rules will be removed)`
      : `${bundle.name} — left empty`;
  }
  return `${bundle.name} — impact could not be confirmed`;
}

export default function DisconnectLosses({
  open,
  app,
  action,
  gatewayId,
  affectedBundles,
  onClose,
  onConfirm,
}) {
  const bodyId = useId();
  const hookBundles = useAffectedVirtualServerBundles(app, {
    gatewayId,
    enabled: Boolean(open && action && !affectedBundles),
    serverIds: action?.serverIds,
  });
  if (!action) return null;
  const bundleReport = affectedBundles || hookBundles;
  const bundles = bundleReport?.bundles || [];
  const hasUnconfirmed =
    !bundleReport?.resolved ||
    bundles.some((bundle) => bundle.impact === "unknown");

  return (
    <ConfirmDialog
      open={open}
      onClose={onClose}
      maxWidth="md"
      aria-describedby={bodyId}
      title={action.title}
      closeLabel="Close"
      cancelAutoFocus
      content={
        <Box
          id={bodyId}
          sx={{ overflowWrap: "anywhere", display: "grid", gap: 1.25 }}
        >
          <Typography>{`This will remove all of your organization’s saved connections and app-specific setup for ${app.name}.`}</Typography>
          <Typography>{`This requests removal of agents’ gateway access to ${app.name}. Agents may still have access until the gateway confirms the change.`}</Typography>
          {action.examples.length > 0 && (
            <Box>
              <Typography fontWeight="fontWeightMedium">
                Known changes
              </Typography>
              <Box component="ul" sx={{ m: 0, mt: 0.5, pl: 2.5 }}>
                {action.examples.map((item) => (
                  <li key={item}>{item}</li>
                ))}
              </Box>
            </Box>
          )}
          <Typography>
            The catalog may not show every connection method this removes. Any
            other sign-ins people made for this app will also be removed from
            Future AGI.
          </Typography>
          {bundles.length > 0 && (
            <Box>
              <Typography fontWeight="fontWeightMedium">
                Affected virtual server bundles
              </Typography>
              <Box component="ul" sx={{ m: 0, mt: 0.5, pl: 2.5 }}>
                {bundles.map((bundle) => (
                  <li key={bundle.id}>{bundleImpactLabel(bundle)}</li>
                ))}
              </Box>
            </Box>
          )}
          {bundleReport?.resolved && bundles.length === 0 ? (
            <Typography>
              No virtual server bundles include this app. This does not directly
              edit other apps’ saved tool rules.
            </Typography>
          ) : hasUnconfirmed ? (
            <Typography>
              Virtual servers may lose this app’s tools. A virtual server and its
              rules may be removed if it belongs to an affected server and no
              members remain. This does not directly edit other apps’ saved tool
              rules.
            </Typography>
          ) : (
            <Typography>
              This does not directly edit other apps’ saved tool rules.
            </Typography>
          )}
          {action.signIn && (
            <Typography>
              Vendor accounts and data will not be deleted.
            </Typography>
          )}
          <Typography>{reconnectSetupText(action)}</Typography>
        </Box>
      }
      action={
        <Button color="error" variant="contained" onClick={onConfirm}>
          {action.confirm}
        </Button>
      }
    />
  );
}

DisconnectLosses.propTypes = {
  open: PropTypes.bool.isRequired,
  app: PropTypes.shape({
    name: PropTypes.string.isRequired,
    servers: PropTypes.arrayOf(PropTypes.object),
  }).isRequired,
  action: PropTypes.shape({
    title: PropTypes.string.isRequired,
    confirm: PropTypes.string.isRequired,
    examples: PropTypes.arrayOf(PropTypes.string).isRequired,
    serverIds: PropTypes.arrayOf(PropTypes.string),
    signIn: PropTypes.bool,
  }),
  gatewayId: PropTypes.string,
  affectedBundles: PropTypes.shape({
    resolved: PropTypes.bool,
    pending: PropTypes.bool,
    bundles: PropTypes.arrayOf(PropTypes.object),
  }),
  onClose: PropTypes.func.isRequired,
  onConfirm: PropTypes.func.isRequired,
};
