import PropTypes from "prop-types";
import { useState } from "react";
import { Box, Button, Popover, Stack, Typography } from "@mui/material";
import { REVIEW_COPY as COPY } from "../workspace.constants";

const NAMES_SHOWN = 20;

/**
 * The scenarios Validate re-tests, because the changes alter what's graded: one quiet line, with the names in a
 * floating panel so opening them never resizes the drawer.
 */
export default function RecheckCard({ names }) {
  const [anchor, setAnchor] = useState(null);
  return (
    <Stack direction="row" alignItems="center" spacing={0.5}>
      <Typography sx={{ typography: "s2", color: "text.secondary" }}>
        {COPY.rechecked(names.length)}
      </Typography>
      <Button
        size="small"
        color="inherit"
        aria-haspopup="true"
        aria-expanded={Boolean(anchor)}
        onClick={(event) => setAnchor(anchor ? null : event.currentTarget)}
        sx={{ minWidth: 0, color: "text.primary" }}
      >
        {anchor ? COPY.hide : COPY.showWhich}
      </Button>
      <Popover
        open={Boolean(anchor)}
        anchorEl={anchor}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "top", horizontal: "left" }}
        transformOrigin={{ vertical: "bottom", horizontal: "left" }}
        slotProps={{ paper: { sx: { maxWidth: 420, mt: -0.5 } } }}
      >
        <Box sx={{ px: 2, py: 1.5, maxHeight: 280, overflowY: "auto" }}>
          <Stack component="ul" sx={{ m: 0, pl: 2 }}>
            {names.slice(0, NAMES_SHOWN).map((name) => (
              <Typography
                key={name}
                component="li"
                sx={{ typography: "s3", color: "text.secondary" }}
              >
                {name}
              </Typography>
            ))}
            {names.length > NAMES_SHOWN && (
              <Typography
                component="li"
                sx={{ typography: "s3", color: "text.tertiary" }}
              >
                {COPY.andMore(names.length - NAMES_SHOWN)}
              </Typography>
            )}
          </Stack>
        </Box>
      </Popover>
    </Stack>
  );
}

RecheckCard.propTypes = {
  names: PropTypes.arrayOf(PropTypes.string).isRequired,
};
