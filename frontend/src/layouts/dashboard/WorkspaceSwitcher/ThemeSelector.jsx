import { Box, ButtonBase, Typography } from "@mui/material";
import SwitcherSubmenu from "./SwitcherSubmenu";
import { listPanelSx, rowHeightSx, rowTextSx } from "./SwitcherList";
import React from "react";
import PropTypes from "prop-types";
import Iconify from "src/components/iconify";
import { useSettingsContext } from "src/components/settings";

const THEME_OPTIONS = [
  {
    value: "light",
    label: "Light",
    icon: "solar:sun-linear",
  },
  {
    value: "dark",
    label: "Dark",
    icon: "solar:moon-linear",
  },
  {
    value: "system",
    label: "System",
    icon: "solar:monitor-linear",
  },
];

const ThemeSelectorChild = React.forwardRef(
  ({ setOpen, pinned }, popperTimeoutRef) => {
    const settings = useSettingsContext();

    return (
      <Box
        onPointerEnter={(event) => {
          if (event.pointerType !== "mouse") return;
          if (popperTimeoutRef.current) {
            clearTimeout(popperTimeoutRef.current);
            popperTimeoutRef.current = null;
          }
          setOpen(true);
        }}
        // The Theme row's mouseleave fires after this pointerenter and starts
        // the close timer again, so clear it on mouseenter too.
        onMouseEnter={() => {
          clearTimeout(popperTimeoutRef.current);
          popperTimeoutRef.current = null;
        }}
        onPointerLeave={(event) => {
          if (event.pointerType !== "mouse" || pinned) return;
          if (event.currentTarget.contains(document.activeElement)) return;
          popperTimeoutRef.current = setTimeout(() => {
            setOpen(false);
          }, 100);
        }}
        sx={listPanelSx}
      >
        {THEME_OPTIONS.map((option) => {
          const isActive = settings.themeMode === option.value;

          return (
            <Box
              component={ButtonBase}
              aria-pressed={isActive}
              key={option.value}
              onClick={() => {
                settings.onUpdate("themeMode", option.value);
                setOpen(false);
              }}
              sx={{
                px: 1,
                ...rowHeightSx,
                cursor: "pointer",
                borderRadius: "6px",
                backgroundColor: isActive
                  ? "background.neutral"
                  : "transparent",
                "&:hover, &:focus-visible": {
                  backgroundColor: "background.neutral",
                },
                "&:focus-visible": {
                  outline: "2px solid",
                  outlineColor: "primary.main",
                },
                display: "flex",
                alignItems: "center",
                gap: "8px",
                textAlign: "left",
              }}
            >
              <Iconify
                icon={option.icon}
                width={14}
                sx={{ color: "text.primary" }}
              />
              <Typography sx={{ ...rowTextSx, flex: 1 }}>
                {option.label}
              </Typography>
              {isActive && (
                <Iconify
                  icon="solar:check-linear"
                  width={14}
                  sx={{ color: "primary.main" }}
                />
              )}
            </Box>
          );
        })}
      </Box>
    );
  },
);

ThemeSelectorChild.displayName = "ThemeSelectorChild";

ThemeSelectorChild.propTypes = {
  setOpen: PropTypes.func,
  pinned: PropTypes.bool,
};

const ThemeSelector = React.forwardRef(
  (
    { open, anchorEl, setOpen, autoFocus, openedByTouch, pinned },
    popperTimeoutRef,
  ) => (
    <SwitcherSubmenu
      open={open}
      anchorEl={anchorEl}
      setOpen={setOpen}
      autoFocus={autoFocus}
      openedByTouch={openedByTouch}
      flipOnNarrow
      label="Appearance"
    >
      {(changeOpen) => (
        <ThemeSelectorChild
          setOpen={changeOpen}
          pinned={pinned}
          ref={popperTimeoutRef}
        />
      )}
    </SwitcherSubmenu>
  ),
);

ThemeSelector.displayName = "ThemeSelector";

ThemeSelector.propTypes = {
  autoFocus: PropTypes.bool,
  openedByTouch: PropTypes.bool,
  pinned: PropTypes.bool,
  open: PropTypes.bool,
  anchorEl: PropTypes.object,
  setOpen: PropTypes.func,
};

export default ThemeSelector;
