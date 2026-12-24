import PropTypes from "prop-types";
import { Box, Skeleton, Stack, Typography } from "@mui/material";
import { withClassicDensity } from "src/theme/classic-density";

// One shape for the loading list, close to the loaded page so nothing jumps:
// a folder rail placeholder (no counts) beside rows on a wide screen, and
// card-shaped placeholders on a phone. The bars take the theme's skeleton
// fill, a solid step up from the page surface in both light and dark.
const BAR_SX = {};

// The folder rail's rows: All, Starred, No folder, a folder and a nested one
// (indent steps as in FolderRail's RailRow).
const RAIL_ROWS = [0, 0, 0, 0, 1];
// On a phone the rail is the stacked All / Starred / No folder block.
const PHONE_RAIL_ROWS = [0, 0, 0];

const Bar = (props) => <Skeleton animation="wave" sx={BAR_SX} {...props} />;

const RowSkeleton = ({ bars }) => (
  <Stack
    direction="row"
    alignItems="center"
    gap={3}
    sx={{ height: 48, borderBottom: 1, borderColor: "divider" }}
  >
    <Bar variant="rounded" width={18} height={18} />
    <Box sx={{ flex: 2, minWidth: 260 }}>
      <Bar width="45%" height={18} />
      <Bar width="70%" height={14} />
    </Box>
    {[...Array(Math.max(1, bars))].map((_, j) => (
      <Bar key={j} sx={{ ...BAR_SX, flex: 0.6 }} height={16} />
    ))}
  </Stack>
);
RowSkeleton.propTypes = { bars: PropTypes.number };

// The table's header row, so the page keeps its shape while it loads.
const HeaderSkeleton = ({ bars }) => (
  <Stack
    data-testid="list-skeleton-header"
    direction="row"
    alignItems="center"
    gap={3}
    sx={{ height: 40, borderBottom: 1, borderColor: "divider" }}
  >
    <Bar variant="rounded" width={18} height={18} />
    <Box sx={{ flex: 2, minWidth: 260 }}>
      <Bar width="20%" height={12} />
    </Box>
    {[...Array(Math.max(1, bars))].map((_, j) => (
      <Bar key={j} sx={{ ...BAR_SX, flex: 0.6 }} height={12} />
    ))}
  </Stack>
);
HeaderSkeleton.propTypes = { bars: PropTypes.number };

const CardSkeleton = () => (
  <Stack
    data-testid="card-skeleton"
    gap={0.75}
    sx={{ p: 1.5, border: 1, borderColor: "divider", borderRadius: 1 }}
  >
    <Bar width="55%" height={18} />
    <Bar width="80%" height={14} />
  </Stack>
);

const DatasetListSkeleton = ({ phone, bars, rail }) => (
  <Stack
    direction={phone ? "column" : "row"}
    gap={1.5}
    aria-busy="true"
    aria-label="Loading datasets"
    sx={{ flex: 1, minWidth: 0 }}
  >
    {rail && (
      <Stack
        data-testid={phone ? "folder-chips-skeleton" : "folder-rail-skeleton"}
        sx={{ width: phone ? "100%" : 208, flexShrink: 0 }}
      >
        {(phone ? PHONE_RAIL_ROWS : RAIL_ROWS).map((depth, i) => (
          <Stack
            // eslint-disable-next-line react/no-array-index-key
            key={i}
            data-testid="folder-rail-skeleton-row"
            direction="row"
            alignItems="center"
            sx={{
              minHeight: 30,
              py: 0.25,
              pr: 1,
              pl: 1 + depth * 1.5,
              gap: 0.75,
            }}
          >
            <Bar variant="rounded" width={16} height={16} />
            <Bar width={`${70 - depth * 15}%`} height={14} />
          </Stack>
        ))}
      </Stack>
    )}
    <Box sx={{ flex: 1, minWidth: 0, px: phone ? 0 : 1 }}>
      <Typography
        role="status"
        sx={{
          fontSize: 12,
          lineHeight: "18px",
          color: "text.secondary",
          ...(phone ? { mb: 1 } : {}),
        }}
      >
        Loading datasets{"\u2026"}
      </Typography>
      {phone ? (
        <Stack gap={1}>
          {[0, 1, 2, 3].map((i) => (
            <CardSkeleton key={i} />
          ))}
        </Stack>
      ) : (
        <>
          <HeaderSkeleton bars={bars} />
          {[...Array(6)].map((_, i) => (
            <RowSkeleton key={i} bars={bars} />
          ))}
        </>
      )}
    </Box>
  </Stack>
);

DatasetListSkeleton.propTypes = {
  phone: PropTypes.bool,
  bars: PropTypes.number,
  rail: PropTypes.bool,
};

// Loading states keep their pre-density look (8px spacing).
export default withClassicDensity(DatasetListSkeleton);
