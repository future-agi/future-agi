import PropTypes from "prop-types";
import { useState } from "react";
import { Box, ButtonBase, Collapse, Stack, Typography } from "@mui/material";

import { RUN_DIALOG_COPY as COPY } from "../workspace.constants";
import NoteRow from "./NoteRow";

// The run plan's warnings that saved changes moved what some scenarios are graded on since they were proved.
// The sentence names at most five; `scenario_keys` carries every one, listed one click away.
export function ChangedSinceProvedRow({ warnings }) {
  const [showKeys, setShowKeys] = useState(false);
  if (!warnings.length) return null;
  const keys = [...new Set(warnings.flatMap((one) => one.scenario_keys ?? []))];
  return (
    <NoteRow
      data-testid="run-changed-since-proved"
      label={COPY.changedTitle}
      count={keys.length || warnings.length}
      action={
        keys.length > 0 ? (
          <ButtonBase
            onClick={() => setShowKeys((open) => !open)}
            aria-expanded={showKeys}
            sx={{
              typography: "s3",
              color: "text.secondary",
              "&:hover": { color: "text.primary" },
            }}
          >
            {showKeys ? COPY.hideWhich : COPY.showWhich}
          </ButtonBase>
        ) : null
      }
    >
      <Stack spacing={0.5}>
        {warnings.map((one) => (
          <Typography key={one.piece || one.code} sx={{ typography: "s1" }}>
            {one.message}
          </Typography>
        ))}
        <Collapse in={showKeys} unmountOnExit>
          <Box
            component="ul"
            sx={{ m: 0, pl: 2, typography: "s3", color: "text.secondary" }}
          >
            {keys.map((key) => (
              <li key={key}>{key}</li>
            ))}
          </Box>
        </Collapse>
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {COPY.changedHint}
        </Typography>
      </Stack>
    </NoteRow>
  );
}

ChangedSinceProvedRow.propTypes = {
  // The run plan's scenarios_need_revalidation warnings.
  warnings: PropTypes.arrayOf(
    PropTypes.shape({
      code: PropTypes.string,
      piece: PropTypes.string,
      message: PropTypes.string,
      scenario_keys: PropTypes.arrayOf(PropTypes.string),
    }),
  ).isRequired,
};
