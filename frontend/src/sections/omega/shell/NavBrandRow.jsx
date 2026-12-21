import React from "react";
import PropTypes from "prop-types";
import IconButton from "@mui/material/IconButton";
import Stack from "@mui/material/Stack";
import Tooltip from "@mui/material/Tooltip";

import SvgColor from "src/components/svg-color";
import { useSettingsContext } from "src/components/settings";

import ProductSwitcher from "./ProductSwitcher";

// The vertical nav's top row when Omega is enabled: the Future AGI mark is
// the product switcher, and the collapse toggle stays where Logo puts it.
// Inside the narrow-screen drawer there is nothing to collapse, so the toggle
// is left out there.
export default function NavBrandRow({ showCollapse = true }) {
  const settings = useSettingsContext();

  return (
    <Stack
      direction="row"
      alignItems="center"
      justifyContent="space-between"
      sx={{ flex: 1, minWidth: 0, pr: "4px", columnGap: "8px" }}
      data-testid="omega-nav-brand-row"
    >
      <ProductSwitcher />
      {showCollapse && (
        <Tooltip title="Collapse sidebar" placement="right">
          <IconButton
            aria-label="Collapse sidebar"
            size="small"
            onClick={() =>
              settings.onUpdate(
                "themeLayout",
                settings.themeLayout === "vertical" ? "mini" : "vertical",
              )
            }
            sx={{
              color: "text.secondary",
              "&:hover": { color: "text.primary" },
            }}
          >
            {/* Double chevron, stroked to match the 1.5/24 Solar icons at this size. */}
            <SvgColor
              sx={{ height: "16px", width: "16px" }}
              src="/assets/icons/navbar/ic_nav_toggle.svg"
            />
          </IconButton>
        </Tooltip>
      )}
    </Stack>
  );
}

NavBrandRow.propTypes = {
  showCollapse: PropTypes.bool,
};
