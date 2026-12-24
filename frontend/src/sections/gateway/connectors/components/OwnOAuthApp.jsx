import React, { useId, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import ConfirmDialog from "src/sections/gateway/components/ConfirmDialog";

import { DetailRow } from "../../components/frame";
import CopyReferenceButton from "../../mcp/components/CopyReferenceButton";
import { clientSecretProblem, refusalText } from "../connect-request";
import { notify } from "../notify";
import {
  useRemoveOwnOAuthClient,
  useStoreOwnOAuthClient,
} from "../hooks/useOwnOAuthApp";

// "Use your own OAuth app" for a sign-in app, for an Owner or Admin:
// the redirect URI to register with the vendor, exactly as the API names it,
// and the org's client ID and secret, which the gateway then signs people in
// with. The secret field is uncontrolled: the secret is never in React state
// or a DOM attribute, is read once on Save and cleared at once, and is never
// shown again (the API returns none). A stored client can be removed.
export default function OwnOAuthApp({ app, ownApp }) {
  const headingId = useId();
  const saveGuideId = useId();
  const { offer, routes, current } = ownApp;
  const [clientId, setClientId] = useState("");
  const missingSecret = "Enter the client secret to save.";
  const [secretIssue, setSecretIssue] = useState(missingSecret);
  const [error, setError] = useState(null);
  const [confirming, setConfirming] = useState(false);
  const secretRef = useRef(null);
  const { store, isPending } = useStoreOwnOAuthClient();
  const remove = useRemoveOwnOAuthClient();
  const vendor = app.vendor?.name || app.name;
  const saveGuide = clientId.trim()
    ? secretIssue
    : "Enter the Client ID to save.";
  const problemWithSecret = (value) =>
    value ? clientSecretProblem(value) : missingSecret;

  const save = async (event) => {
    event.preventDefault();
    if (isPending) return;
    setError(null);
    const typed = secretRef.current?.value ?? "";
    const issue = problemWithSecret(typed);
    if (!clientId.trim() || issue) {
      setSecretIssue(issue);
      return;
    }
    if (secretRef.current) secretRef.current.value = "";
    setSecretIssue(missingSecret);
    try {
      await store(routes.list, offer.clientGroup, clientId, typed);
    } catch (err) {
      setError(refusalText(err, typed));
      return;
    }
    setClientId("");
    notify(`${app.name} signs in through your OAuth app.`, {
      variant: "success",
    });
  };

  const removeClient = async () => {
    try {
      await remove.mutateAsync({ url: routes.detail(current.id) });
      setConfirming(false);
      notify(`Your OAuth app for ${app.name} is removed.`, {
        variant: "success",
      });
    } catch (err) {
      setConfirming(false);
      notify(
        err?.message || `Your OAuth app for ${app.name} could not be removed.`,
        { variant: "error" },
      );
    }
  };

  return (
    <Box
      component="section"
      aria-labelledby={headingId}
      sx={{ display: "flex", flexDirection: "column", gap: 1 }}
    >
      <Typography
        id={headingId}
        component="h3"
        typography="s1"
        fontWeight="fontWeightMedium"
        color="text.primary"
      >
        Your own OAuth app
      </Typography>
      <Typography typography="s2" color="text.secondary">
        {`Register an OAuth app with ${vendor} using this redirect URI, then enter its client ID and secret. People then sign in to ${app.name} through your app.`}
      </Typography>
      <Box>
        <DetailRow label="Redirect URI" mono>
          {offer.redirectUri}
        </DetailRow>
        <CopyReferenceButton
          value={offer.redirectUri}
          label="Copy redirect URI"
        />
        {current && (
          <DetailRow label="Client ID" mono>
            {current.client_id}
          </DetailRow>
        )}
      </Box>

      {current ? (
        <Box>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={() => setConfirming(true)}
          >
            Remove
          </Button>
        </Box>
      ) : (
        <Box
          component="form"
          noValidate
          onSubmit={save}
          sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
        >
          <TextField
            size="small"
            label="Client ID"
            value={clientId}
            onChange={(event) => setClientId(event.target.value)}
            inputProps={{ spellCheck: false, autoCapitalize: "off" }}
          />
          <TextField
            size="small"
            type="password"
            label="Client secret"
            inputRef={secretRef}
            defaultValue=""
            autoComplete="new-password"
            onChange={(event) =>
              setSecretIssue(problemWithSecret(event.target.value))
            }
            helperText="Stored encrypted, and never shown again."
            inputProps={{ spellCheck: false, autoCapitalize: "off" }}
          />
          {error && <Alert severity="error">{error}</Alert>}
          <Box>
            {saveGuide && !isPending && (
              <Typography
                id={saveGuideId}
                typography="s2"
                color="text.secondary"
                sx={{ mb: 0.5 }}
              >
                {saveGuide}
              </Typography>
            )}
            <Button
              type="submit"
              variant="contained"
              color="primary"
              size="small"
              aria-describedby={
                saveGuide && !isPending ? saveGuideId : undefined
              }
              disabled={isPending || Boolean(saveGuide)}
            >
              Save
            </Button>
          </Box>
        </Box>
      )}

      <ConfirmDialog
        open={confirming}
        onClose={() => setConfirming(false)}
        onConfirm={removeClient}
        title={`Remove your OAuth app for ${app.name}?`}
        message={`The gateway stops using your OAuth app for new sign-ins to ${app.name}.`}
        confirmLabel="Remove"
        confirmColor="error"
        isLoading={remove.isPending}
      />
    </Box>
  );
}

OwnOAuthApp.propTypes = {
  app: PropTypes.shape({
    name: PropTypes.string.isRequired,
    vendor: PropTypes.shape({ name: PropTypes.string }),
  }).isRequired,
  ownApp: PropTypes.shape({
    offer: PropTypes.shape({
      clientGroup: PropTypes.string.isRequired,
      redirectUri: PropTypes.string.isRequired,
      required: PropTypes.bool,
    }).isRequired,
    routes: PropTypes.shape({
      list: PropTypes.string.isRequired,
      detail: PropTypes.func.isRequired,
    }).isRequired,
    current: PropTypes.shape({
      id: PropTypes.string.isRequired,
      client_id: PropTypes.string.isRequired,
    }),
  }).isRequired,
};
