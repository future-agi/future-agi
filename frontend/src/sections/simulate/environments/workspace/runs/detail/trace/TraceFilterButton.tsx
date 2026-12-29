import { useState } from "react";
import { Box, Button } from "@mui/material";

import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { FilterPanel } from "src/components/filter-panel";
import { type buildTraceFilterFields, countFilterValues } from "./traceFilters";
import { compactHiddenSx, toolbarButtonSx } from "./traceTable.constants";
import type { TraceFilters } from "./traceTable.types";

// The Filter button and the panel it opens.
export default function TraceFilterButton({
  fields,
  filters,
  onApply,
}: {
  fields: ReturnType<typeof buildTraceFilterFields>;
  filters: TraceFilters;
  onApply: (result: unknown) => void;
}) {
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const count = countFilterValues(filters);
  return (
    <>
      <CustomTooltip
        show
        size="small"
        arrow
        title={count > 0 ? `Filter · ${count}` : "Filter"}
      >
        <Button
          size="small"
          variant="outlined"
          onClick={(e) => setAnchor(e.currentTarget)}
          startIcon={
            <Iconify
              icon="mage:filter"
              width={14}
              sx={{ color: count ? "text.primary" : "text.subtitle" }}
            />
          }
          endIcon={
            <Iconify
              icon="solar:alt-arrow-down-linear"
              width={11}
              sx={{ color: "text.subtitle" }}
            />
          }
          sx={toolbarButtonSx}
        >
          <Box component="span" sx={compactHiddenSx}>
            Filter
          </Box>
          {count > 0 && (
            <>
              <Box
                component="span"
                sx={{
                  mx: 0.5,
                  color: "text.subtitle",
                  fontWeight: "fontWeightRegular",
                  ...compactHiddenSx,
                }}
              >
                ·
              </Box>
              <Box component="span" sx={{ color: "text.primary" }}>
                {count}
              </Box>
            </>
          )}
        </Button>
      </CustomTooltip>
      <FilterPanel
        anchorEl={anchor}
        open={!!anchor}
        onClose={() => setAnchor(null)}
        filterFields={fields}
        currentFilters={filters}
        onApply={onApply}
        // The AI box isn't wired for run calls; Basic/Query cover the filters.
        showAiFilter={false}
        placement="bottom-start"
      />
    </>
  );
}
