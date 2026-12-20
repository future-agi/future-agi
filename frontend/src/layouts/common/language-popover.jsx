import React, { useCallback, useState } from "react";

import Button from "@mui/material/Button";
import Menu from "@mui/material/Menu";
import MenuItem from "@mui/material/MenuItem";
import Typography from "@mui/material/Typography";

import Iconify from "src/components/iconify";
import { useLocales, useTranslate } from "src/locales/use-locales";

// ----------------------------------------------------------------------

export default function LanguagePopover() {
  const [anchorEl, setAnchorEl] = useState(null);
  const { allLangs, currentLang } = useLocales();
  const { t, onChangeLang } = useTranslate();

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
        aria-label={t("auth.language", { defaultValue: "Language" })}
        aria-haspopup="menu"
        aria-expanded={open ? "true" : undefined}
        onClick={handleOpen}
        startIcon={
          <Iconify
            icon={currentLang.icon}
            width={18}
            sx={{ borderRadius: 0.5 }}
          />
        }
        endIcon={<Iconify icon="eva:chevron-down-fill" width={16} />}
        sx={{
          bgcolor: "background.paper",
          borderColor: "divider",
          color: "text.primary",
          typography: "s2",
          px: 1.25,
          py: 0.5,
          minWidth: 0,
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
            sx: {
              minWidth: 160,
              mt: 0.5,
              bgcolor: "background.paper",
              border: "1px solid",
              borderColor: "divider",
            },
          },
        }}
      >
        {allLangs.map((option) => (
          <MenuItem
            key={option.value}
            selected={option.value === currentLang.value}
            onClick={() => handleChangeLang(option.value)}
            sx={{ gap: 1.25 }}
          >
            <Iconify
              icon={option.icon}
              width={20}
              sx={{ borderRadius: 0.5, flexShrink: 0 }}
            />
            <Typography component="span" sx={{ typography: "s2" }}>
              {option.label}
            </Typography>
          </MenuItem>
        ))}
      </Menu>
    </>
  );
}
