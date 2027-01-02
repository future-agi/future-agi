import React, { useCallback, useState } from "react";

import Button from "@mui/material/Button";
import Menu from "@mui/material/Menu";
import MenuItem from "@mui/material/MenuItem";
import Typography from "@mui/material/Typography";

import Iconify from "src/components/iconify";
import { useAuthLocales, useAuthTranslate } from "src/locales/use-locales";

// ----------------------------------------------------------------------

export default function LanguagePopover() {
  const [anchorEl, setAnchorEl] = useState(null);
  const { allLangs, currentLang, dir } = useAuthLocales();
  const { t, onChangeLang } = useAuthTranslate();
  const htmlLang = currentLang.value === "cn" ? "zh" : currentLang.value;

  const open = Boolean(anchorEl);

  const handleOpen = useCallback((event) => {
    setAnchorEl(event.currentTarget);
  }, []);

  const handleClose = useCallback(() => {
    setAnchorEl(null);
  }, []);

  const handleChangeLang = useCallback(
    (newLang) => {
      onChangeLang(newLang);
      setAnchorEl(null);
    },
    [onChangeLang],
  );

  return (
    <>
      <Button
        size="small"
        variant="outlined"
        color="inherit"
        aria-label={`${t("auth.language", { defaultValue: "Language" })}: ${currentLang.label}`}
        aria-haspopup="menu"
        aria-expanded={open ? "true" : undefined}
        onClick={handleOpen}
        startIcon={
          <Iconify
            icon={currentLang.icon}
            width={14}
            sx={{ borderRadius: 0.5 }}
          />
        }
        endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={13} />}
        sx={{
          minWidth: 0,
          px: 1.25,
          py: 0.5,
          lineHeight: 1.2,
          color: "var(--ds-fg-secondary, inherit)",
          borderColor: "var(--ds-border-default, currentColor)",
          bgcolor: "transparent",
          "&:hover": {
            color: "var(--ds-fg-default, inherit)",
            borderColor: "var(--ds-border-strong, currentColor)",
            bgcolor: "var(--ds-bg-hover, transparent)",
          },
        }}
      >
        {currentLang.label}
      </Button>

      <Menu
        anchorEl={anchorEl}
        open={open}
        onClose={handleClose}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{
          paper: {
            className: "sg-layer",
            lang: htmlLang,
            dir,
            sx: {
              minWidth: 160,
              mt: 0.5,
              bgcolor: "var(--ds-bg-overlay, background.paper)",
              color: "var(--ds-fg-default, text.primary)",
              border: "1px solid",
              borderColor: "var(--ds-border-default, divider)",
            },
          },
        }}
      >
        {allLangs.map((option) => (
          <MenuItem
            key={option.value}
            selected={option.value === currentLang.value}
            onClick={() => handleChangeLang(option.value)}
            sx={{
              gap: 1.25,
              "&:hover": {
                bgcolor: "var(--ds-bg-hover, action.hover)",
              },
              "&.Mui-selected": {
                bgcolor: "var(--ds-bg-selected, action.selected)",
              },
            }}
          >
            <Iconify
              icon={option.icon}
              width={18}
              sx={{ borderRadius: 0.5, flexShrink: 0 }}
            />
            <Typography
              component="span"
              lang={option.value === "cn" ? "zh" : option.value}
              sx={{ typography: "s2", color: "inherit" }}
            >
              {option.label}
            </Typography>
          </MenuItem>
        ))}
      </Menu>
    </>
  );
}
