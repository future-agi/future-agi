import PropTypes from "prop-types";
import { Stack, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { SPLIT_LABEL } from "./splitModel";

/* Plain text: Test reads stronger than Train. Locked adds a small lock. */
export default function SplitCell({ side, lockTip, notIn = null }) {
  if (!side && notIn)
    return (
      <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
        {notIn}
      </Typography>
    );
  if (!side) return null;
  const text = (
    <Stack direction="row" alignItems="center" spacing={0.5}>
      <Typography
        sx={{
          typography: "s2",
          color: side === "test" ? "text.primary" : "text.secondary",
        }}
      >
        {SPLIT_LABEL[side]}
      </Typography>
      {lockTip && (
        <Iconify
          icon="solar:lock-keyhole-minimalistic-linear"
          width={12}
          sx={{ color: "text.tertiary" }}
        />
      )}
    </Stack>
  );
  return lockTip ? (
    <Tooltip arrow title={lockTip}>
      {text}
    </Tooltip>
  ) : (
    text
  );
}
SplitCell.propTypes = {
  side: PropTypes.oneOf(["train", "test", null]),
  lockTip: PropTypes.string,
  notIn: PropTypes.string,
};
