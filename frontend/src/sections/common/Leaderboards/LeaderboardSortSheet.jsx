// Bottom sheet on phones: pick the metric the board is ranked by.
import React from "react";
import PropTypes from "prop-types";
import {
  Button,
  Drawer,
  List,
  ListItemButton,
  ListItemText,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { bestDir, directionHint, metricTitle } from "./metricDisplay";
import { orderWords } from "./leaderboardModel";

// "Fastest first" for a time metric, "Highest first" for a score: the words
// the board's sort chip and desktop sort line use.
const optionWords = (col, dir) => {
  const words = orderWords(col, dir);
  return words.charAt(0).toUpperCase() + words.slice(1);
};

export default function LeaderboardSortSheet({
  open,
  onClose,
  columns,
  sort,
  onSort,
}) {
  return (
    <Drawer
      anchor="bottom"
      open={open}
      onClose={onClose}
      PaperProps={{ "data-testid": "leaderboard-sort-sheet" }}
    >
      <Stack sx={{ p: 2, pb: 1 }}>
        <Typography typography="m1">Sort rows by</Typography>
      </Stack>
      <List disablePadding sx={{ pb: 1 }}>
        {columns.flatMap((c) =>
          ["desc", "asc"].map((dir) => {
            const active = sort?.column === c.key && sort?.dir === dir;
            return (
              <ListItemButton
                key={`${c.key}:${dir}`}
                selected={active}
                data-testid="leaderboard-sort-option"
                data-column={c.key}
                data-dir={dir}
                onClick={() => {
                  onSort?.({ column: c.key, dir });
                  onClose();
                }}
              >
                <ListItemText
                  primary={metricTitle(c)}
                  secondary={[
                    optionWords(c, dir),
                    dir === bestDir(c) && directionHint(c) ? "best" : null,
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                />
                {active && (
                  <Iconify icon="solar:check-circle-linear" width={16} />
                )}
              </ListItemButton>
            );
          }),
        )}
      </List>
      <Stack sx={{ px: 2, pb: 2 }}>
        <Button
          variant="outlined"
          onClick={onClose}
          data-testid="leaderboard-sort-cancel"
        >
          Cancel
        </Button>
      </Stack>
    </Drawer>
  );
}

LeaderboardSortSheet.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  columns: PropTypes.array.isRequired,
  sort: PropTypes.object,
  onSort: PropTypes.func,
};
