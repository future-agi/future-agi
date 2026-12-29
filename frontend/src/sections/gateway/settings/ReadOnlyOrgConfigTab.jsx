import React, { useId } from "react";
import PropTypes from "prop-types";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { isStored } from "./ui/storedValues";
import { GATEWAY_MONO } from "../utils/fonts";
import { maskSecrets } from "./maskSecrets";

const NOTICE =
  "The gateway does not use these settings yet, so you can view them here but not change them.";

// Display only: with no onChange, the section never differs from what is
// stored, so a save never sends it. Mask credentials using the same display
// boundary as Full config and configuration history.
export default function ReadOnlyOrgConfigTab({ section, config }) {
  const noticeId = useId();
  const label = section === "a2a" ? "A2A" : "audit";
  const heading = section === "a2a" ? "A2A (agent-to-agent)" : "Audit logging";
  return (
    <Stack spacing={2} data-read-only="">
      <Typography variant="m3" component="h3">
        {heading}
      </Typography>
      <Typography typography="s2" color="text.secondary" id={noticeId}>
        {NOTICE}
      </Typography>
      {isStored(config) ? (
        <TextField
          label={`Stored ${label} settings`}
          value={JSON.stringify(maskSecrets(config), null, 2)}
          multiline
          minRows={6}
          maxRows={16}
          fullWidth
          InputProps={{ readOnly: true }}
          inputProps={{ "aria-describedby": noticeId }}
          sx={{ "& .MuiInputBase-input": { fontFamily: GATEWAY_MONO } }}
        />
      ) : (
        <Typography typography="s2" color="text.secondary">
          {`No ${label} settings are stored.`}
        </Typography>
      )}
    </Stack>
  );
}

ReadOnlyOrgConfigTab.propTypes = {
  section: PropTypes.oneOf(["a2a", "audit"]).isRequired,
  config: PropTypes.object,
};
