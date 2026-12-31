import { Box } from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";

/** A small info icon that shows a longer note on hover. */
export default function HintIcon({ text }: { text?: string }) {
  if (!text) return null;
  return (
    <CustomTooltip title={text} show type="dark" arrow size="small">
      <Box
        component="span"
        aria-label={text}
        sx={{
          display: "inline-flex",
          alignItems: "center",
          color: "text.tertiary",
          cursor: "default",
          flexShrink: 0,
        }}
      >
        <Iconify icon="solar:info-circle-linear" width={13} />
      </Box>
    </CustomTooltip>
  );
}
