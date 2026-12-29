import { Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { ROW_BOX_SX, T12 } from "../../drawerStyles";

const UI_ONLY_NOTICE =
  "This flow isn't wired to the API yet. Preflight shows sample checks and building is off.";

/** The top line of a UI-only form (the header carries its "UI only" pill). */
export function UiOnlyNotice({ text = UI_ONLY_NOTICE }: { text?: string }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.25}
      sx={{ ...ROW_BOX_SX, px: 1.5, py: 1, mb: 1.75, bgcolor: "action.hover" }}
    >
      <Iconify
        icon="solar:info-circle-linear"
        width={14}
        sx={{ color: "text.secondary", flexShrink: 0 }}
      />
      <Typography sx={{ ...T12, color: "text.secondary" }}>{text}</Typography>
    </Stack>
  );
}
