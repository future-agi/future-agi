import PropTypes from "prop-types";
import { Box, Skeleton, Stack, useMediaQuery } from "@mui/material";
import { withStockDensity } from "src/theme/stock-density";

const FIGURES = 12;

function Bar({ sx, ...size }) {
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  return (
    <Skeleton
      variant="rounded"
      animation={reduceMotion ? false : "wave"}
      {...size}
      sx={{ bgcolor: "divider", flexShrink: 0, ...sx }}
    />
  );
}
Bar.propTypes = { sx: PropTypes.object };

// A tab row, with the hairline the real tabs sit on.
function TabsBar({ tabs }) {
  return (
    <Stack
      direction="row"
      spacing={2}
      alignItems="center"
      sx={{ height: 33, borderBottom: "1px solid", borderColor: "divider" }}
    >
      {tabs.map((width, i) => (
        <Bar key={i} width={width} height={12} />
      ))}
    </Stack>
  );
}
TabsBar.propTypes = { tabs: PropTypes.arrayOf(PropTypes.number).isRequired };

/**
 * The voice drawer loading, shaped like the call it becomes: the recording and
 * transcript on the left, the call's chips, tabs and figures on the right.
 */
function VoiceDrawerSkeleton({ leftWidth }) {
  const lastRowStart = Math.floor((FIGURES - 1) / 4) * 4;
  return (
    <Box
      aria-label="Loading call"
      aria-busy
      sx={{ flex: 1, display: "flex", minHeight: 0, overflow: "hidden" }}
    >
      <Stack
        sx={{
          width: `${leftWidth}%`,
          minWidth: 0,
          borderRight: "1px solid",
          borderColor: "divider",
        }}
      >
        <Box sx={{ px: 1.25 }}>
          <TabsBar tabs={[72, 48]} />
        </Box>
        <Stack spacing={1} sx={{ px: 1.25, pt: 1, minHeight: 0 }}>
          <Bar width={64} height={12} />
          <Bar height={150} />
          <Stack direction="row" justifyContent="space-between">
            <Bar width={32} height={32} />
            <Bar width={96} height={32} />
          </Stack>
          <Bar height={10} />
          <Stack direction="row" spacing={1}>
            <Bar height={32} sx={{ flex: 1 }} />
            <Bar width={180} height={32} />
          </Stack>
          {[90, 70, 85, 60].map((width, i) => (
            <Stack key={i} spacing={0.75} sx={{ px: 1.75, py: 1.25 }}>
              <Bar width={90} height={10} />
              <Bar width={`${width}%`} height={12} />
            </Stack>
          ))}
        </Stack>
      </Stack>
      {/* The resize handle's column. */}
      <Box sx={{ width: 8, flexShrink: 0 }} />
      <Stack sx={{ flex: 1, minWidth: 0 }}>
        {/* The call's details: Actions, then its chips over two lines. */}
        <Stack spacing={0.75} sx={{ px: 1.25, py: 1 }}>
          <Bar width={64} height={24} sx={{ alignSelf: "flex-end" }} />
          <Stack direction="row" flexWrap="wrap" useFlexGap gap={0.5}>
            {[104, 124, 96, 112, 184, 192].map((width) => (
              <Bar key={width} width={width} height={22} />
            ))}
          </Stack>
        </Stack>
        <Box sx={{ px: 1.25 }}>
          <TabsBar tabs={[88, 48, 64, 40, 64]} />
        </Box>
        <Box sx={{ px: 1.25, py: 1 }}>
          <Box
            sx={{
              display: "grid",
              gridTemplateColumns: "repeat(4, minmax(0, 1fr))",
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
            }}
          >
            {Array.from({ length: FIGURES }, (_, i) => (
              <Stack
                key={i}
                spacing={0.75}
                sx={{
                  p: 1.5,
                  borderRight: (i + 1) % 4 ? "1px solid" : 0,
                  borderBottom: i < lastRowStart ? "1px solid" : 0,
                  borderColor: "divider",
                }}
              >
                <Bar width="55%" height={10} />
                <Bar width="40%" height={16} />
              </Stack>
            ))}
          </Box>
        </Box>
      </Stack>
    </Box>
  );
}
VoiceDrawerSkeleton.propTypes = {
  // The left panel's share of the width, in percent, as the loaded drawer splits it.
  leftWidth: PropTypes.number.isRequired,
};

export default withStockDensity(VoiceDrawerSkeleton);
