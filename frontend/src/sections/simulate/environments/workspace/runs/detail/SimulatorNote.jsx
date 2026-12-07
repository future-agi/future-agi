import PropTypes from "prop-types";
import { Stack, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import { purple } from "./sideNotes";

const noteSx = {
  border: "1px solid",
  borderColor: "primary.light",
  bgcolor: "primary.lighter",
  borderRadius: 1,
  px: 1.5,
  py: 1.25,
};

export function SideNote({ note, reason }) {
  return (
    <Stack direction="row" spacing={1} sx={noteSx}>
      <Iconify
        icon="solar:shield-warning-bold"
        width={16}
        sx={{ color: purple, flexShrink: 0, mt: 0.25 }}
      />
      <Stack spacing={0.25} sx={{ minWidth: 0 }}>
        <Typography
          sx={{
            typography: "s1",
            fontWeight: "fontWeightSemiBold",
            color: purple,
          }}
        >
          {note.title}
        </Typography>
        {reason && (
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            {reason}
          </Typography>
        )}
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          {note.fix}
        </Typography>
      </Stack>
    </Stack>
  );
}
SideNote.propTypes = {
  note: PropTypes.object.isRequired,
  reason: PropTypes.string,
};
