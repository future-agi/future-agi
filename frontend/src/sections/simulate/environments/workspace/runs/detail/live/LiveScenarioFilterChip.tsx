import { memo } from "react";
import { Box, Chip, Stack, type ChipProps } from "@mui/material";

interface LiveScenarioFilterChipProps {
  option: { id: string; label: string; chipColor: ChipProps["color"] };
  isActive: boolean;
  count: number;
  onSelect: (filterId: string) => void;
}

function LiveScenarioFilterChip({
  option,
  isActive,
  count,
  onSelect,
}: LiveScenarioFilterChipProps) {
  const isPlainActive = isActive && option.chipColor === "default";

  return (
    <Chip
      size="small"
      clickable
      variant={isActive ? "filled" : "outlined"}
      color={isActive ? option.chipColor : "default"}
      aria-pressed={isActive}
      data-testid={`live-scenario-filter-${option.id}`}
      onClick={() => onSelect(option.id)}
      label={
        <Stack direction="row" alignItems="center" spacing={0.5}>
          <Box component="span">{option.label}</Box>
          <Box
            component="span"
            sx={{ fontVariantNumeric: "tabular-nums", opacity: 0.75 }}
          >
            {count}
          </Box>
        </Stack>
      }
      sx={{
        borderColor: isPlainActive ? "border.strong" : undefined,
        color: isPlainActive ? "text.primary" : undefined,
      }}
    />
  );
}

export default memo(LiveScenarioFilterChip);
