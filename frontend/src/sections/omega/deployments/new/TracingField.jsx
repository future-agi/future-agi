import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Checkbox from "@mui/material/Checkbox";
import FormControlLabel from "@mui/material/FormControlLabel";
import Switch from "@mui/material/Switch";
import Typography from "@mui/material/Typography";

import { observeSettingOf } from "../api/deploymentsApi";
import { TRACES_NOT_SENT } from "../lib/observeState";

/**
 * Whether the calls of this version are traced, and with what in them. Where the
 * server sends no traces (`sent` false) it cannot be turned on, only off.
 */
export default function TracingField({ value, projectName, sent, onChange }) {
  const { enabled, captureContent } = observeSettingOf(value);
  const notSent = sent === false;
  return (
    <Box
      data-testid="tracing-field"
      sx={{ display: "flex", flexDirection: "column", gap: 0.5 }}
    >
      <FormControlLabel
        control={
          <Switch
            checked={enabled}
            disabled={notSent && !enabled}
            onChange={(e) => onChange({ ...value, enabled: e.target.checked })}
            inputProps={{
              "aria-label": "Trace calls in Observe",
              "data-testid": "tracing-enable-switch",
            }}
          />
        }
        label={
          <Box>
            <Typography typography="s1" fontWeight="fontWeightMedium">
              Trace calls in Observe
            </Typography>
            {notSent ? (
              <Typography
                typography="s2"
                color="text.secondary"
                data-testid="tracing-not-sent"
              >
                {TRACES_NOT_SENT}
              </Typography>
            ) : (
              <Typography typography="s2" color="text.secondary">
                From this version on, every call is recorded in the Observe
                project{" "}
                <Box component="span" sx={{ fontFamily: "monospace" }}>
                  {projectName}
                </Box>
                . Omega creates it with the first trace.
              </Typography>
            )}
          </Box>
        }
        sx={{
          alignItems: "flex-start",
          m: 0,
          gap: 1,
          "& .MuiSwitch-root": { mt: -0.5 },
        }}
      />
      {enabled && (
        <FormControlLabel
          control={
            <Checkbox
              size="small"
              checked={captureContent}
              onChange={(e) =>
                onChange({ ...value, captureContent: e.target.checked })
              }
              inputProps={{ "data-testid": "tracing-content-checkbox" }}
            />
          }
          label={
            <Typography typography="s2">
              Record what goes in and comes out of each call too
            </Typography>
          }
          sx={{ ml: 5 }}
        />
      )}
    </Box>
  );
}

TracingField.propTypes = {
  value: PropTypes.object.isRequired,
  projectName: PropTypes.string.isRequired,
  /** False: the server sends no traces. Undefined: it does not say. */
  sent: PropTypes.bool,
  onChange: PropTypes.func.isRequired,
};
