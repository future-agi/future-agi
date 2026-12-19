import PropTypes from "prop-types";
import { Box, Stack, Typography, Popover, Tab, Tooltip } from "@mui/material";

import { SegmentedTabs } from "src/components/tabs/tabs";
import { ROW_HEIGHTS, SCENARIOS_COPY } from "./scenarios.constants";

const VIEWS = [
  { value: "table", label: "Table" },
  { value: "list", label: "List" },
];

function Row({ label, children }) {
  return (
    <Stack direction="row" alignItems="center" spacing={2}>
      <Typography
        sx={{
          typography: "s1",
          color: "text.subtitle",
          width: 76,
          flexShrink: 0,
        }}
      >
        {label}
      </Typography>
      <Box sx={{ flex: 1, minWidth: 0 }}>{children}</Box>
    </Stack>
  );
}
Row.propTypes = { label: PropTypes.string, children: PropTypes.node };

export default function DisplayPanel({
  anchorEl,
  onClose,
  view,
  onViewChange,
  rowHeight = "Short",
  onRowHeightChange,
}) {
  return (
    <Popover
      open={Boolean(anchorEl)}
      anchorEl={anchorEl}
      onClose={onClose}
      anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
      transformOrigin={{ vertical: "top", horizontal: "left" }}
      slotProps={{
        paper: {
          role: "dialog",
          "aria-label": SCENARIOS_COPY.displayLabel,
          sx: {
            mt: 0.5,
            p: 1.5,
            // Fits all four row heights on one line, so the tabs never scroll.
            width: 384,
            bgcolor: (theme) =>
              theme.palette.mode === "dark"
                ? theme.palette.grey[900]
                : theme.palette.common.white,
            backgroundImage: "none",
            backdropFilter: "none",
            WebkitBackdropFilter: "none",
          },
        },
      }}
    >
      <Stack spacing={1.5}>
        <Row label={SCENARIOS_COPY.viewLabel}>
          <SegmentedTabs value={view} onChange={(_, v) => onViewChange(v)}>
            {VIEWS.map((item) => (
              <Tab key={item.value} value={item.value} label={item.label} />
            ))}
          </SegmentedTabs>
        </Row>
        {onRowHeightChange && (
          <Row label={SCENARIOS_COPY.rowHeight}>
            {/* The wrapper takes the hover, since disabled tabs don't. */}
            <Tooltip
              arrow
              placement="bottom"
              title={view === "table" ? "" : SCENARIOS_COPY.rowHeightTableOnly}
            >
              <Box sx={{ width: "fit-content" }}>
                <SegmentedTabs
                  variant="standard"
                  value={rowHeight}
                  onChange={(_, v) => onRowHeightChange(v)}
                >
                  {Object.keys(ROW_HEIGHTS).map((heightOption) => (
                    <Tab
                      key={heightOption}
                      value={heightOption}
                      label={heightOption}
                      disabled={view !== "table"}
                    />
                  ))}
                </SegmentedTabs>
              </Box>
            </Tooltip>
          </Row>
        )}
      </Stack>
    </Popover>
  );
}

DisplayPanel.propTypes = {
  anchorEl: PropTypes.object,
  onClose: PropTypes.func.isRequired,
  view: PropTypes.string.isRequired,
  onViewChange: PropTypes.func.isRequired,
  rowHeight: PropTypes.string,
  onRowHeightChange: PropTypes.func,
};
