import React, { useId } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import { ConfirmDialog } from "src/components/custom-dialog";
import { reconnectSetupText } from "./disconnect-losses";

export default function DisconnectLosses({
  open,
  app,
  action,
  onClose,
  onConfirm,
}) {
  const bodyId = useId();
  if (!action) return null;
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
          <Typography>
            Virtual servers may lose this app’s tools. A virtual server and its
            rules may be removed if it belongs to an affected server and no
            members remain. This does not directly edit other apps’ saved tool
            rules.
          </Typography>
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
  app: PropTypes.shape({ name: PropTypes.string.isRequired }).isRequired,
  action: PropTypes.shape({
    title: PropTypes.string.isRequired,
    confirm: PropTypes.string.isRequired,
    examples: PropTypes.arrayOf(PropTypes.string).isRequired,
    signIn: PropTypes.bool,
  }),
  onClose: PropTypes.func.isRequired,
  onConfirm: PropTypes.func.isRequired,
};
