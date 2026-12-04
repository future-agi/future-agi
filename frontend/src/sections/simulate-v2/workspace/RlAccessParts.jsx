import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";

/*
  A refusal banner the RL access panel shows when an attempt is refused
  (capacity or credits), shared by an environment's RL access tab and a
  catalogue world's.
*/

export function RlRefusal({ refusal }) {
  if (!refusal) return null;
  return (
    <Box
      role="alert"
      sx={{
        border: 1,
        borderColor: "status.danger.fg",
        borderRadius: 1,
        px: 1.5,
        py: 1,
      }}
    >
      <Typography sx={{ typography: "s2", fontWeight: 600 }}>
        {refusal.title}
      </Typography>
      <Typography sx={{ typography: "s3", color: "text.secondary" }}>
        {refusal.todo}
      </Typography>
    </Box>
  );
}
RlRefusal.propTypes = { refusal: PropTypes.object };
