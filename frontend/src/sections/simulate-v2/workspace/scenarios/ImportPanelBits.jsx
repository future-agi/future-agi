import PropTypes from "prop-types";
import { createPortal } from "react-dom";
import { Box, Stack, Typography } from "@mui/material";

/* The pieces every Add scenarios source panel shares, as the real build has
   them (PR #5137: PanelHeader, PanelFooter, StepLabel). */

/** A source panel's name and one line, with controls (a mode switch) beside. */
export function PanelHeader({ title, subtitle, children }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.5}
      sx={{ px: 2, py: 1.5, borderBottom: "1px solid", borderColor: "divider" }}
    >
      <Box flex={1} minWidth={0}>
        <Typography sx={{ typography: "s1", fontWeight: 600 }}>
          {title}
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {subtitle}
        </Typography>
      </Box>
      {children}
    </Stack>
  );
}
PanelHeader.propTypes = {
  title: PropTypes.string,
  subtitle: PropTypes.string,
  children: PropTypes.node,
};

/** A panel's one primary action, in the drawer's pinned footer beside Cancel. */
export function PanelFooter({ slot, children }) {
  return slot ? createPortal(children, slot) : null;
}
PanelFooter.propTypes = { slot: PropTypes.any, children: PropTypes.node };

/** "1 Choose a dataset" — a numbered step heading. */
export function StepLabel({ n, label }) {
  return (
    <Stack direction="row" spacing={1} alignItems="center" sx={{ mb: 1 }}>
      <Box
        sx={{
          width: 18,
          height: 18,
          borderRadius: "50%",
          border: "1px solid",
          borderColor: "divider",
          display: "grid",
          placeItems: "center",
          typography: "s3",
          color: "text.secondary",
        }}
      >
        {n}
      </Box>
      <Typography sx={{ typography: "s1", fontWeight: 600 }}>
        {label}
      </Typography>
    </Stack>
  );
}
StepLabel.propTypes = { n: PropTypes.number, label: PropTypes.string };
