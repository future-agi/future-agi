import React from "react";
import PropTypes from "prop-types";
import { Box, Stack, Tooltip, Typography } from "@mui/material";
import { visuallyHidden } from "@mui/utils";

// One matched pair side by side: the run before the change and the run
// after it, each as a short transcript, with the turn that differs marked by
// a bar on its left and named for screen readers. The page draws it only
// from a saved pair; it never makes one up, so without one there is no
// example.

const DIFFERS = "This turn differs.";

function Side({ which, side, first }) {
  return (
    <Box
      data-testid={`why-example-${which.toLowerCase()}`}
      sx={{
        p: 1.5,
        minWidth: 0,
        borderLeft: first ? "none" : "1px solid",
        borderColor: "divider",
      }}
    >
      <Stack direction="row" alignItems="baseline" gap={1} sx={{ mb: 1 }}>
        <Typography variant="m3">{which}</Typography>
        {side.label && (
          <Tooltip title={side.label}>
            <Typography
              variant="s3"
              noWrap
              tabIndex={0}
              sx={{ minWidth: 0, color: "text.tertiary" }}
            >
              {side.label}
            </Typography>
          </Tooltip>
        )}
      </Stack>
      <Stack gap={1}>
        {side.turns.map((turn, index) => (
          <Box
            key={index}
            data-differs={turn.differs ? "true" : "false"}
            sx={{
              px: 1,
              py: 0.5,
              borderRadius: "4px",
              borderLeftWidth: 2,
              borderLeftStyle: "solid",
              borderLeftColor: turn.differs ? "text.primary" : "transparent",
              bgcolor: turn.differs ? "action.selected" : "transparent",
            }}
          >
            {turn.differs && (
              <Box component="span" sx={visuallyHidden}>
                {DIFFERS}
              </Box>
            )}
            {turn.role && (
              <Typography
                variant="s3"
                component="p"
                sx={{ color: "text.tertiary" }}
              >
                {turn.role}
              </Typography>
            )}
            <Typography
              variant="s1"
              component="p"
              sx={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}
            >
              {turn.text}
            </Typography>
          </Box>
        ))}
      </Stack>
    </Box>
  );
}

Side.propTypes = {
  which: PropTypes.string.isRequired,
  side: PropTypes.shape({
    label: PropTypes.string,
    turns: PropTypes.arrayOf(
      PropTypes.shape({
        role: PropTypes.string,
        text: PropTypes.string.isRequired,
        differs: PropTypes.bool,
      }),
    ).isRequired,
  }).isRequired,
  first: PropTypes.bool,
};

export default function ExamplePair({ pair }) {
  return (
    <Box data-testid="why-example-pair">
      <Typography variant="m3" component="h4" sx={{ mb: 1 }}>
        One example
      </Typography>
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: "repeat(2, minmax(0, 1fr))",
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
        }}
      >
        <Side which="Before" side={pair.before} first />
        <Side which="After" side={pair.after} />
      </Box>
    </Box>
  );
}

ExamplePair.propTypes = {
  /** examplePairOf(result): both sides with at least one turn. */
  pair: PropTypes.shape({
    before: PropTypes.object.isRequired,
    after: PropTypes.object.isRequired,
  }).isRequired,
};
