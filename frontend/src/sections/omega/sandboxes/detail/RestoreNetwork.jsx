import React, { useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import TextField from "@mui/material/TextField";
import ToggleButton from "@mui/material/ToggleButton";
import ToggleButtonGroup from "@mui/material/ToggleButtonGroup";
import Typography from "@mui/material/Typography";

import { useSandboxNetworkPolicy } from "../api/queries";
import {
  LIST_HELP,
  NETWORK_MODE_LABELS,
  ONLY_LISTED,
  carriedPolicy,
  chosenNetwork,
  isNetworkRefusal,
  keptNetwork,
  parseRanges,
  policyText,
  restoreChoices,
  stillAllowed,
  usualNetworkText,
} from "../lib/networkPolicy";

/**
 * What a restored sandbox may reach. The server gives it the usual network of
 * the deployment unless the restore says otherwise, so what the source may
 * reach is sent along. When that is not allowed any more, or can't be read, the
 * person chooses: a list is never lost without a word, and nobody is kept from
 * their files.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function useRestoreNetwork({ sandbox, caps, error }) {
  const on = sandbox.network === "full";
  const read = useSandboxNetworkPolicy(sandbox.id, on, { anew: true });
  const [mode, setMode] = useState(null);
  const [list, setList] = useState("");
  // Once the server has refused the network, the choice stays on the page.
  const [refused, setRefused] = useState(false);
  if (on && !refused && isNetworkRefusal(error)) setRefused(true);
  if (!on) return { on, ready: true, body: {} };

  // Only an answer that came for this dialog counts: an older one may name a
  // list that has changed since, and without a connection none has come yet.
  const kept = read.isFetchedAfterMount
    ? keptNetwork(read, caps)
    : { state: "reading" };
  const choosing =
    kept.state !== "reading" &&
    (kept.state === "unread" || refused || !stillAllowed(kept, caps));
  const choices = restoreChoices(caps);
  const chosen = choices.includes(mode) ? mode : null;
  const listError = chosen === ONLY_LISTED ? parseRanges(list).error : null;
  const shared = {
    on,
    kept,
    waiting: read.fetchStatus === "paused",
    usual: usualNetworkText(caps),
  };
  if (!choosing) {
    return {
      ...shared,
      ready: kept.state !== "reading",
      body: carriedPolicy(kept.policy),
    };
  }
  return {
    ...shared,
    ready: chosen !== null && listError === null,
    body: chosen === null ? {} : chosenNetwork(chosen, list, caps),
    choice: {
      choices,
      mode: chosen,
      setMode,
      list,
      setList,
      listError,
      again: read.refetch,
      reading: read.isFetching,
    },
  };
}

function sentence({ kept, waiting, usual }, name) {
  switch (kept.state) {
    case "reading":
      return waiting
        ? `Waiting for the connection, to read which addresses ${name} may reach.`
        : `Reading which addresses ${name} may reach.`;
    case "not_started":
      return `Which addresses ${name} may reach is not known until it runs. The new sandbox gets the usual network of this deployment${usual ? `: ${usual}` : ""}.`;
    case "no_policies":
      return "Network: All public addresses";
    default: {
      const text = policyText(kept.policy);
      return text ? `Network: ${text}` : null;
    }
  }
}

function why({ kept }, name) {
  if (kept.state === "unread")
    return `Which addresses ${name} may reach could not be read. Choose what the new sandbox may reach.`;
  const text = policyText(kept.policy);
  return `The new sandbox can't get the network of ${name}${text ? ` (${text})` : ""} on this deployment. Choose what it may reach.`;
}

/** The part of the Restore dialog about the network; nothing for a sandbox without one. */
export default function RestoreNetwork({ name, choice, ...network }) {
  if (!network.on) return null;
  if (!choice) {
    const text = sentence(network, name);
    return text ? (
      <Typography
        typography="s1"
        color="text.secondary"
        data-testid="restore-network"
      >
        {text}
      </Typography>
    ) : null;
  }
  return (
    <Box
      sx={{ display: "flex", flexDirection: "column", gap: 1 }}
      data-testid="restore-network-choice"
    >
      <Typography typography="s1" color="text.primary">
        {why(network, name)}{" "}
        {network.kept.state === "unread" && (
          <Button
            size="small"
            onClick={() => choice.again()}
            disabled={choice.reading}
            sx={{ minWidth: 0, p: 0 }}
            data-testid="restore-network-again"
          >
            Try again
          </Button>
        )}
      </Typography>
      <ToggleButtonGroup
        exclusive
        size="small"
        value={choice.mode}
        onChange={(_, value) => value && choice.setMode(value)}
        aria-label="What the new sandbox may reach"
        sx={{ flexWrap: "wrap" }}
      >
        {choice.choices.map((mode) => (
          <ToggleButton
            key={mode}
            value={mode}
            data-testid={`restore-network-${mode}`}
          >
            {NETWORK_MODE_LABELS[mode]}
          </ToggleButton>
        ))}
      </ToggleButtonGroup>
      {choice.mode === ONLY_LISTED && (
        <TextField
          size="small"
          multiline
          maxRows={6}
          label="Allowed addresses"
          placeholder="e.g. 1.1.1.1, 203.0.113.0/24"
          value={choice.list}
          onChange={(event) => choice.setList(event.target.value)}
          error={Boolean(choice.list.trim() && choice.listError)}
          helperText={(choice.list.trim() && choice.listError) || LIST_HELP}
          inputProps={{ "data-testid": "restore-network-list" }}
        />
      )}
    </Box>
  );
}

RestoreNetwork.propTypes = {
  name: PropTypes.string.isRequired,
  on: PropTypes.bool,
  kept: PropTypes.object,
  waiting: PropTypes.bool,
  usual: PropTypes.string,
  choice: PropTypes.object,
};
