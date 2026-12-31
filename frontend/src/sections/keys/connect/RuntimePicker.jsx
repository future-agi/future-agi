import PropTypes from "prop-types";
import { Box, ButtonBase, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import ComingSoonChip from "src/sections/simulate/environments/components/ComingSoonChip";

export const RUNTIMES = Object.freeze([
  {
    id: "machine",
    label: "Your own machine",
    help: "Use the CLI",
    icon: "solar:laptop-linear",
  },
  {
    id: "cloud",
    label: "Cloud or Kubernetes",
    icon: "solar:cloud-linear",
    soon: true,
  },
  {
    id: "ci",
    label: "CI pipeline",
    icon: "solar:routing-2-linear",
    soon: true,
  },
  {
    id: "other",
    label: "Somewhere else",
    help: "Create an API key",
    icon: "solar:key-square-linear",
  },
]);

/** `lastPicked` takes focus, so Back returns to the choice just left. */
export default function RuntimePicker({ onPick, lastPicked = "machine" }) {
  return (
    <Box
      component="ul"
      sx={{
        m: 0,
        p: 0,
        listStyle: "none",
        border: 1,
        borderColor: "divider",
        borderRadius: 1,
        overflow: "hidden",
      }}
    >
      {RUNTIMES.map(({ id, label, help, icon, soon }, index) => (
        <Box
          component="li"
          key={id}
          sx={index > 0 ? { borderTop: 1, borderColor: "divider" } : undefined}
        >
          <ButtonBase
            disabled={soon}
            disableRipple
            autoFocus={id === lastPicked}
            onClick={() => onPick(id)}
            sx={{
              width: 1,
              height: 52,
              px: 1.5,
              gap: 1.5,
              justifyContent: "flex-start",
              textAlign: "left",
              color: soon ? "text.disabled" : "text.primary",
              "&:hover": { bgcolor: "action.hover" },
              "&:focus-visible": {
                outline: "2px solid",
                outlineColor: "border.focus",
                outlineOffset: -2,
              },
            }}
          >
            <Iconify
              icon={icon}
              width={18}
              sx={{
                flexShrink: 0,
                color: soon ? "text.disabled" : "text.secondary",
              }}
            />
            <Stack sx={{ flex: 1, minWidth: 0 }}>
              <Typography variant="s1" sx={{ fontWeight: 500 }}>
                {label}
              </Typography>
              {help && (
                <Typography variant="s1" color="text.tertiary">
                  {help}
                </Typography>
              )}
            </Stack>
            {soon ? (
              <ComingSoonChip compact sx={{ color: "text.disabled" }} />
            ) : (
              <Iconify
                icon="solar:alt-arrow-right-linear"
                width={14}
                sx={{ flexShrink: 0, color: "text.secondary" }}
              />
            )}
          </ButtonBase>
        </Box>
      ))}
    </Box>
  );
}

RuntimePicker.propTypes = {
  onPick: PropTypes.func.isRequired,
  lastPicked: PropTypes.string,
};
