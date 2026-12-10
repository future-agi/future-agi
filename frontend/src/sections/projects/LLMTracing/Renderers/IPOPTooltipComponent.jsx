// Tooltip component for input/output columns - optimized and lightweight

import React, { memo } from "react";
import CustomJsonViewer from "../../../../components/custom-json-viewer/CustomJsonViewer";
import ContentUnavailableChip from "../../../../components/traceDetailDrawer/ContentUnavailableChip";
import { isSideUnavailable } from "src/components/traceDetailDrawer/contentUnavailable";
import PropTypes from "prop-types";
import { useTheme } from "@mui/material/styles";

// AG Grid passes { value, colDef, data } as props; `subject` comes from the
// column's tooltipComponentParams.
const IPOPTooltipComponent = memo(({ value, colDef, data, subject }) => {
  const theme = useTheme();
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

  // A side listed in the row's content_unavailable holds only a preview:
  // never show it, show the marker instead.
  const side = colDef?.context?.sourceColumn?.id ?? colDef?.field;
  if (isSideUnavailable(data, side)) {
    return (
      <div style={tooltipStyle}>
        <ContentUnavailableChip
          sides={[side]}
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
