import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Button,
  Collapse,
  Stack,
  Typography,
  useMediaQuery,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { REVIEW_COPY as COPY } from "../workspace.constants";

const NAMES_SHOWN = 20;

/** The scenarios Validate re-tests, because the changes alter what's graded. */
export default function RecheckCard({ names }) {
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const [showNames, setShowNames] = useState(false);
  return (
    <Box>
      <Stack direction="row" alignItems="center" spacing={0.5}>
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          {COPY.rechecked(names.length)}
        </Typography>
        <Button
          size="small"
          color="inherit"
          aria-expanded={showNames}
          onClick={() => setShowNames((shown) => !shown)}
          sx={{ flexShrink: 0, color: "text.primary", minWidth: 0 }}
        >
          {showNames ? COPY.hide : COPY.showWhich}
        </Button>
      </Stack>
      <Collapse
        in={showNames}
        timeout={reduceMotion ? 0 : undefined}
        unmountOnExit
      >
        <Stack
          component="ul"
          sx={{ m: 0, mt: 0.5, pl: 2.5, maxHeight: 140, overflowY: "auto" }}
        >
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
      </Collapse>
    </Box>
  );
}

RecheckCard.propTypes = {
  names: PropTypes.arrayOf(PropTypes.string).isRequired,
};
