import { Box } from "@mui/material";
import PropTypes from "prop-types";
import React, { useEffect, useState } from "react";

const CustomStatusBar = ({ api }) => {
  const [count, setCount] = useState(() => api?.getDisplayedRowCount?.() ?? 0);

  useEffect(() => {
    if (!api) return undefined;

    const updateStatusBar = () => {
      if (api?.isDestroyed?.()) return;
      setCount(api.getDisplayedRowCount?.() ?? 0);
    };

    // Sync immediately on mount so rows loaded before statusBar mounted are counted
    updateStatusBar();

    api.addEventListener("modelUpdated", updateStatusBar);
    api.addEventListener("rowDataUpdated", updateStatusBar);
    api.addEventListener("storeUpdated", updateStatusBar);

    return () => {
      if (!api?.isDestroyed?.()) {
        api.removeEventListener("modelUpdated", updateStatusBar);
        api.removeEventListener("rowDataUpdated", updateStatusBar);
        api.removeEventListener("storeUpdated", updateStatusBar);
      }
    };
  }, [api]);

  const getComponent = () => {
    return <Box>Total Rows : {count}</Box>;
  };

  return <Box sx={{ padding: 1 }}>{getComponent()}</Box>;
};

CustomStatusBar.displayName = "CustomStatusBar";

CustomStatusBar.propTypes = {
  api: PropTypes.object,
};

export default CustomStatusBar;
