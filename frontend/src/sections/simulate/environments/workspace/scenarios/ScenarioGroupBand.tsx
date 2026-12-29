import { memo } from "react";
import {
  IconButton,
  Stack,
  TableCell,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { SCENARIOS_COPY } from "./scenarios.constants";

// The heading row above a group's scenarios.
function ScenarioGroupBand({
  groupId,
  label,
  count,
  colSpan,
  top,
  onHide,
}: {
  groupId: string;
  label: string;
  count: number;
  colSpan: number;
  top: number;
  onHide?: (groupId: string) => void;
}) {
  return (
    <TableRow className="group-band-row">
      <TableCell
        colSpan={colSpan}
        sx={{
          position: "sticky",
          top,
          zIndex: 2,
          bgcolor: "background.paper",
          borderBottom: "1px solid",
          borderColor: "divider",
          height: 32,
          py: 0,
          px: 1.5,
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.75}
          sx={{
            position: "sticky",
            left: 12,
            width: "max-content",
            // The scroll box's visible width, so the hide button never lands past its edge.
            maxWidth: "calc(100cqw - 24px)",
          }}
        >
          <OverflowTooltip title={label}>
            <Typography
              noWrap
              sx={{
                typography: "s3",
                fontWeight: "fontWeightMedium",
                color: "text.primary",
                minWidth: 0,
              }}
            >
              {label}
            </Typography>
          </OverflowTooltip>
          <Typography
            sx={{
              typography: "s3",
              color: "text.tertiary",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {count}
          </Typography>
          {onHide && (
            <Tooltip arrow title={SCENARIOS_COPY.hideGroup}>
              <IconButton
                size="small"
                aria-label={SCENARIOS_COPY.hideGroup}
                onClick={() => onHide(groupId)}
                sx={{
                  color: "text.subtitle",
                  opacity: 0,
                  transition: "opacity 120ms",
                  ".group-band-row:hover &": { opacity: 1 },
                  "&:focus-visible": { opacity: 1 },
                  "&:hover": { color: "text.primary" },
                }}
              >
                <Iconify icon="solar:eye-closed-linear" width={13} />
              </IconButton>
            </Tooltip>
          )}
        </Stack>
      </TableCell>
    </TableRow>
  );
}

export default memo(ScenarioGroupBand);
