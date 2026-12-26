import React from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import Link from "@mui/material/Link";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";

import { useCredentials } from "../../api/queries";
import { secretsPath } from "../../lib/links";
import { referenceableSecrets } from "../../lib/settingsForm";

/**
 * The secret of the workspace that holds the agent's access token, by its name.
 * One that a job names stays listed when it is gone, so it can be changed.
 */
export default function CronSecretSelect({
  value,
  onChange,
  disabled,
  testId,
}) {
  const credentials = useCredentials();
  const secrets = referenceableSecrets(credentials.data ?? []);
  const isListed = !value || secrets.some(({ name }) => name === value);
  return (
    <TextField
      select
      size="small"
      label="Secret with the access token"
      value={value}
      onChange={(e) => onChange(e.target.value)}
      disabled={disabled}
      sx={{ minWidth: 240 }}
      SelectProps={{ displayEmpty: true }}
      InputLabelProps={{ shrink: true }}
      inputProps={{ "data-testid": testId }}
      helperText={
        credentials.isError && !credentials.data ? (
          "The secrets could not be read."
        ) : (
          <>
            Kept under{" "}
            <Link component={RouterLink} to={secretsPath()}>
              Secrets
            </Link>
          </>
        )
      }
    >
      <MenuItem value="">None</MenuItem>
      {!isListed && (
        <MenuItem value={value}>{value} (not among the secrets now)</MenuItem>
      )}
      {secrets.map(({ name, usable, reason }) => (
        <MenuItem key={name} value={name} disabled={!usable && name !== value}>
          {reason ? `${name}: ${reason}` : name}
        </MenuItem>
      ))}
    </TextField>
  );
}

CronSecretSelect.propTypes = {
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
  testId: PropTypes.string.isRequired,
};
