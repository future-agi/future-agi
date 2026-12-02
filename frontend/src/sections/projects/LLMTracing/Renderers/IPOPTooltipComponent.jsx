// Tooltip component for input/output columns - optimized and lightweight

import React, { memo } from "react";
import CustomJsonViewer from "../../../../components/custom-json-viewer/CustomJsonViewer";
import PropTypes from "prop-types";
import { useTheme } from "@mui/material/styles";
import ContentUnavailableChip from "../../../../components/traceDetailDrawer/ContentUnavailableChip";
import { isSideUnavailable } from "../../../../components/traceDetailDrawer/contentUnavailable";

// The side this tooltip shows when the row lists it under
// `content_unavailable` (its value is then only the stored preview), else null.
const unavailableSide = (data, colDef) => {
  const side = colDef?.context?.sourceColumn?.id ?? colDef?.field;
  return side && isSideUnavailable(data, side) ? side : null;
};

// AG Grid passes { value, colDef, data } as props
const IPOPTooltipComponent = memo(({ value, colDef, data, subject }) => {
  const theme = useTheme();
  const missingSide = unavailableSide(data, colDef);
  const tooltipStyle = {
    maxHeight: 200,
    minWidth: "200px",
    overflowY: "auto",
    backgroundColor: "var(--bg-paper)",
    padding: "16px",
    fontSize: "12px",
    lineHeight: "22px",
    color: "var(--text-primary)",
    fontFamily: "Roboto, sans-serif",
    fontWeight: "400",
    fontStyle: "normal",
    maxWidth: "400px",
    boxShadow: theme.customShadows?.dropdown,
    borderRadius: "8px",
    border: "1px solid var(--border-default)",
  };

  // Only the stored preview of this side could be read: the tooltip says so
  // instead of presenting the preview as the full value. No preview is
  // shown, so the chip does not say one is.
  if (missingSide) {
    return (
      <div style={tooltipStyle}>
        <ContentUnavailableChip
          sides={[missingSide]}
          subject={subject}
          previewShown={false}
        />
      </div>
    );
  }

  if (typeof value === "object" && value !== null) {
    return (
      <div style={tooltipStyle}>
        <CustomJsonViewer object={value} />
      </div>
    );
  }
  return <div style={tooltipStyle}>{value}</div>;
});

IPOPTooltipComponent.displayName = "IPOPTooltipComponent";

IPOPTooltipComponent.propTypes = {
  value: PropTypes.any,
  colDef: PropTypes.object,
  data: PropTypes.object,
  subject: PropTypes.string,
};

export default IPOPTooltipComponent;
