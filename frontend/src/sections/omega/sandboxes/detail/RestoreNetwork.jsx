import React, { useEffect, useState } from "react";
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
  SAME,
  USUAL,
  carriedPolicy,
  chosenNetwork,
  keptNetwork,
  parseRanges,
  policyText,
  refusedModes,
  restoreChoices,
  usualNetworkText,
} from "../lib/networkPolicy";

/** So long a person waits for the answer before they may choose without it. */
const WAIT_MS = 15_000;

/**
 * What a restored sandbox may reach. The server gives it the usual network of
 * the deployment unless the restore says otherwise, so what the source may
 * reach is sent along. When that is not known or not allowed any more, the
 * person chooses: a list is never lost without a word, and nobody is kept from
 * their files.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function useRestoreNetwork({ sandbox, caps, error, sending }) {
  const on = sandbox.network === "full";
  // Not while the restore is sent: it ends when every open read has its answer,
  // and this one may have none.
  const read = useSandboxNetworkPolicy(sandbox.id, on && !sending, {
    anew: true,
  });
  // Once a person has chosen, their choice stays, whatever comes in later.
  const [mode, setMode] = useState(null);
  const [list, setList] = useState("");
  const [late, setLate] = useState(false);
  const [refused, setRefused] = useState([]);
  const [seen, setSeen] = useState(null);
  // The words of the last refusal go when another choice is made.
  const [changed, setChanged] = useState(false);
  // Only an answer that came for this dialog counts: an older one may name a
  // list that has changed since, and without a connection none has come yet.
  const kept = read.isFetchedAfterMount
    ? keptNetwork(read, caps)
    : { state: "reading" };
  if (on && error && error !== seen) {
    setSeen(error);
    setChanged(false);
    const keptMode = kept.policy?.desired.mode;
    setRefused([...refused, ...(refusedModes(error, keptMode) ?? [])]);
  }
  const waits = on && kept.state === "reading";
  useEffect(() => {
    if (!waits) return undefined;
    const timer = setTimeout(() => setLate(true), WAIT_MS);
    return () => clearTimeout(timer);
  }, [waits]);
  if (!on) return { on, ready: true, body: {} };

  const choices = restoreChoices(kept, caps, refused);
  const shared = {
    on,
    kept,
    usual: usualNetworkText(caps),
    refusalIsOld: changed && refusedModes(error) !== null,
  };
  if (mode === null && waits && !late) {
    return {
      ...shared,
      waiting: read.fetchStatus === "paused",
      ready: false,
      body: {},
    };
  }
  if (mode === null && kept.state === "known" && choices.includes(SAME)) {
    return { ...shared, ready: true, body: carriedPolicy(kept.policy) };
  }
  // Where nobody can say what the source may reach, the usual network is what
  // the server gives; it is said, and stands until a person chooses. When what
  // they chose falls away, nothing wider is chosen for them.
  const first = choices.includes(USUAL) ? USUAL : null;
  const chosen = choices.includes(mode) ? mode : mode === null ? first : null;
  const listError = chosen === ONLY_LISTED ? parseRanges(list).error : null;
  const choose = (set) => (value) => {
    set(value);
    setChanged(true);
  };
  return {
    ...shared,
    ready: chosen !== null && listError === null,
    body: chosenNetwork(chosen, list, kept),
    choice: {
      choices,
      mode: chosen,
      setMode: choose(setMode),
      list,
      setList: choose(setList),
      listError,
      again: read.refetch,
      reading: read.isFetching,
    },
  };
}

function why({ kept, usual }, name, choices) {
  const text = policyText(kept.policy);
  switch (kept.state) {
    case "reading":
      return `Which addresses ${name} may reach is still not known. Wait for the answer, or choose what the new sandbox may reach.`;
    case "unread":
      return `Which addresses ${name} may reach could not be read. Choose what the new sandbox may reach.`;
    case "not_started": {
      const then = !choices.includes(USUAL)
        ? "Choose what the new sandbox may reach"
        : `The usual network of this deployment${usual ? ` is ${usual}` : " is used unless you choose another"}`;
      return `Which addresses ${name} may reach is not known until it runs, and a list from earlier may not be kept. ${then}.`;
    }
    case "no_policies":
      return `This deployment keeps no lists of addresses. If ${name} had one, it is not kept${choices.includes(USUAL) ? ": the new sandbox can reach every public address, unless it has no network" : ""}.`;
    default:
      return choices.includes(SAME)
        ? `The network of ${name}: ${text ?? "On"}. Choose what the new sandbox may reach.`
        : `The new sandbox can't get the network of ${name}${text ? ` (${text})` : ""} on this deployment. Choose what it may reach.`;
  }
}

const labelOf = (mode, { kept }) =>
  mode === USUAL && kept.state === "no_policies"
    ? "All public addresses"
    : NETWORK_MODE_LABELS[mode];

/** The part of the Restore dialog about the network; nothing for a sandbox without one. */
export default function RestoreNetwork({ name, choice, ...network }) {
  if (!network.on) return null;
  if (!choice) {
    const { kept, waiting } = network;
    let text = `Network: ${policyText(kept.policy) ?? "On"}`;
    if (kept.state === "reading") {
      text = waiting
        ? `Waiting for the connection, to read which addresses ${name} may reach.`
        : `Reading which addresses ${name} may reach.`;
    }
    return (
      <Typography
        typography="s1"
        color="text.secondary"
        data-testid="restore-network"
      >
        {text}
      </Typography>
    );
  }
  return (
    <Box
      sx={{ display: "flex", flexDirection: "column", gap: 1 }}
      data-testid="restore-network-choice"
    >
      <Typography typography="s1" color="text.primary">
        <span data-testid="restore-network-why">
          {why(network, name, choice.choices)}
        </span>{" "}
        {network.kept.state === "unread" && (
          // Not disabled while it reads: a button that is loses the focus.
          <Button
            size="small"
            onClick={() => !choice.reading && choice.again()}
            aria-disabled={choice.reading}
            sx={{ minWidth: 0, p: 0, opacity: choice.reading ? 0.5 : 1 }}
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
            {labelOf(mode, network)}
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
  refusalIsOld: PropTypes.bool,
  choice: PropTypes.object,
};
