import React, { useState } from "react";
import PropTypes from "prop-types";
import { ButtonBase, Menu, MenuItem, Typography } from "@mui/material";
import Iconify from "src/components/iconify";

// Every saved view by name, for a bar too narrow to show all their tabs.
const OverflowButton = ({ views, activeKey, onSelect }) => {
  const [anchor, setAnchor] = useState(null);
  const close = () => setAnchor(null);

  return (
    <>
      <ButtonBase
        aria-label={`All ${views.length} views`}
        aria-haspopup="menu"
        aria-expanded={anchor ? "true" : undefined}
        onClick={(event) => setAnchor(event.currentTarget)}
        sx={{
          display: "inline-flex",
          alignItems: "center",
          gap: 0.5,
          height: 26,
          px: "8px",
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "4px",
          bgcolor: anchor ? "action.hover" : "background.paper",
          flexShrink: 0,
          "&:hover": { bgcolor: "background.neutral" },
        }}
      >
        <Typography
          component="span"
          sx={{
            fontSize: 11,
            fontWeight: 500,
            fontFamily: "'IBM Plex Sans', sans-serif",
            color: "text.primary",
            whiteSpace: "nowrap",
          }}
        >
          All {views.length}
        </Typography>
        <Iconify
          icon="solar:alt-arrow-down-linear"
          width={13}
          sx={{ color: "text.secondary" }}
        />
      </ButtonBase>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={close}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        MenuListProps={{ dense: true, "aria-label": "Views" }}
        slotProps={{
          paper: { sx: { mt: 0.5, width: 260, maxHeight: 360 } },
        }}
      >
        {views.map(({ key, name }) => (
          <MenuItem
            key={key}
            selected={key === activeKey}
            onClick={() => {
              close();
              onSelect(key);
            }}
          >
            <Typography noWrap sx={{ fontSize: 12 }}>
              {name}
            </Typography>
          </MenuItem>
        ))}
      </Menu>
    </>
  );
};

OverflowButton.propTypes = {
  views: PropTypes.arrayOf(
    PropTypes.shape({
      key: PropTypes.string.isRequired,
      name: PropTypes.string.isRequired,
    }),
  ).isRequired,
  activeKey: PropTypes.string,
  onSelect: PropTypes.func.isRequired,
};

export default OverflowButton;
