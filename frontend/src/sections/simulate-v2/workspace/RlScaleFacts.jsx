import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import { RL_ISOLATION, RL_SCALE } from "../_mock/release";

/*
  RL access at scale (T46): how many sessions are live at once, that they never
  share a world, and what they cost. Read the same on an environment's
  Release panel and on a catalogue world.
*/
export function RlScaleFacts({ running = 0, credits = null, action }) {
  const rows = [
    [
      "Sessions",
      `Up to ${RL_SCALE.limit} live at once per organisation${running ? ` · ${running} running now` : ""}`,
    ],
    [
      "Isolation",
      <>
        <Box component="span" sx={{ color: "status.success.fg" }}>
          Checked
        </Box>
        {` — ${RL_ISOLATION}`}
      </>,
    ],
    [
      "Credits",
      `${RL_SCALE.creditsPerSession} per attempt, from the same credits as simulations${credits != null ? ` · ${credits.toLocaleString()} used` : ""}`,
    ],
  ];
  return (
    <Box sx={{ border: 1, borderColor: "divider", borderRadius: 1 }}>
      {rows.map(([k, v], i) => (
        <Stack
          key={k}
          direction="row"
          spacing={2}
          sx={{
            px: 1.5,
            py: 0.75,
            borderTop: i ? 1 : 0,
            borderColor: "divider",
          }}
        >
          <Typography
            sx={{
              typography: "s2",
              color: "text.tertiary",
              width: 130,
              flexShrink: 0,
            }}
          >
            {k}
          </Typography>
          <Typography sx={{ typography: "s2", minWidth: 0 }}>{v}</Typography>
        </Stack>
      ))}
      {action && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.5}
          sx={{ px: 1.5, py: 1, borderTop: 1, borderColor: "divider" }}
        >
          {action}
        </Stack>
      )}
    </Box>
  );
}
RlScaleFacts.propTypes = {
  running: PropTypes.number,
  credits: PropTypes.number,
  action: PropTypes.node,
};
