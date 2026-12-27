import React, { useState } from "react";
import PropTypes from "prop-types";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import Section from "src/components/section";

import { callExample, callWords, liveEntries } from "../lib/callExample";
import { servingRevision } from "../lib/deploymentStatus";
import { hostOnlyNote, isHostOnly } from "../lib/reach";
import AccessTokenHelp from "./AccessTokenHelp";
import CopyField from "./CopyField";

const FAILED = "Couldn't copy. Select the text and copy it by hand.";

/**
 * How to call the agent that serves: a whole call to copy, in which only what
 * the reader has to put in is missing, and how to come by the token. Nothing
 * without an address or a live revision.
 */
export default function CallExample({ deployment }) {
  const entries = liveEntries(deployment);
  const [chosen, setChosen] = useState(null);
  const entry = entries.some(({ name }) => name === chosen)
    ? chosen
    : entries[0]?.name;
  const example = callExample(deployment, entry);
  if (!example || servingRevision(deployment) === null) return null;
  return (
    <Section
      variant="panel"
      title="Call this agent"
      data-testid="deployment-call-example"
    >
      <Typography typography="s2" color="text.secondary" sx={{ mb: 1.5 }}>
        {callWords(deployment)}
        {isHostOnly(deployment) && ` ${hostOnlyNote(deployment)}`}
      </Typography>
      <AccessTokenHelp deployment={deployment} />
      {entries.length > 1 && (
        <TextField
          select
          size="small"
          label="Entry"
          value={entry}
          onChange={(event) => setChosen(event.target.value)}
          sx={{ mb: 1.5, minWidth: 200 }}
        >
          {entries.map(({ name }) => (
            <MenuItem key={name} value={name}>
              {name}
            </MenuItem>
          ))}
        </TextField>
      )}
      <CopyField
        value={example.curl}
        label="example call"
        testId="call-example"
        failureMessage={FAILED}
        wrap
      />
    </Section>
  );
}

CallExample.propTypes = { deployment: PropTypes.object.isRequired };
