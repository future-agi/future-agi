import PropTypes from "prop-types";
import { alpha } from "@mui/material/styles";
import { Box, ButtonBase, Stack, Typography } from "@mui/material";
import { PANEL_SX, T12, T13, focusRing } from "../drawerStyles";
import { QuietTag } from "./startBits";

const clampSx = {
  ...T12,
  color: "text.secondary",
  mt: 0.75,
  minHeight: "1.4em",
  display: "-webkit-box",
  WebkitLineClamp: 1,
  WebkitBoxOrient: "vertical",
  overflow: "hidden",
};

/*
  A ready environment as the design's card shows it: what it tests and its
  published split and lock status. The whole card is one target: it opens the
  environment on its Use with my agent tab, beside World and Customize.
*/
export default function ReadyEnvironmentCard({ world, onOpen }) {
  return (
    <Box
      component="li"
      aria-label={world.name}
      sx={{ minWidth: 0, display: "flex" }}
    >
      <ButtonBase
        onClick={() => onOpen(world, "start")}
        aria-label={`Open ${world.name}`}
        sx={{
          ...PANEL_SX,
          flex: 1,
          minWidth: 0,
          display: "flex",
          flexDirection: "column",
          alignItems: "stretch",
          textAlign: "left",
          transition: "border-color .12s ease, background-color .12s ease",
          "&:hover": {
            borderColor: (t) => alpha(t.palette.text.primary, 0.3),
            bgcolor: (t) => alpha(t.palette.text.primary, 0.02),
          },
          "&.Mui-focusVisible": focusRing,
        }}
      >
        <Box sx={{ p: 1.5, pb: 1.25 }}>
          <Stack direction="row" alignItems="center" spacing={1} minWidth={0}>
            <Typography
              noWrap
              sx={{ ...T13, fontWeight: 600, flex: 1, minWidth: 0 }}
            >
              {world.name}
            </Typography>
            <Typography
              component="span"
              sx={{
                ...T12,
                color: "text.secondary",
                bgcolor: "action.hover",
                px: 0.75,
                py: 0.25,
                borderRadius: 0.75,
              }}
            >
              {world.typeLabel}
            </Typography>
            {world.system === false && <QuietTag>Private</QuietTag>}
          </Stack>
          <Typography sx={clampSx}>
            {world.cardTagline || world.tagline}
          </Typography>
        </Box>
        <Box
          sx={{
            mx: 1.5,
            mt: "auto",
            pt: 1.25,
            pb: 1.5,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <Typography
            sx={{
              ...T12,
              color: "text.secondary",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {world.lock
              ? `${world.scenarioCount} tasks · Train ${world.lock.train} · Test ${world.lock.test} · Locked`
              : `${world.scenarioCount} tasks · ${world.copyOf ? "Unlocked copy" : "Not locked"}`}
          </Typography>
        </Box>
      </ButtonBase>
    </Box>
  );
}
ReadyEnvironmentCard.propTypes = {
  world: PropTypes.object.isRequired,
  onOpen: PropTypes.func.isRequired,
};
