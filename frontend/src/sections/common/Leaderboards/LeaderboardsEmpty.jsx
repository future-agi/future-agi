// The first-run list: what a leaderboard looks like (a static example drawn
// here, no data), two starting points, and the one primary button.
import React from "react";
import PropTypes from "prop-types";
import { Box, Button, ButtonBase, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { BestMark } from "./BoardParts";
import { LEADERBOARD_TEMPLATES } from "./leaderboardModel";
import useCanEditLeaderboards, {
  VIEWER_LEADERBOARD_REASON,
} from "./useCanEditLeaderboards";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";

const EXAMPLE = [
  { name: "gpt-4o · concise-v2", score: "95.0%", fill: 0.95 },
  { name: "gpt-4o-mini · concise-v2", score: "88.0%", fill: 0.88 },
  { name: "claude-sonnet · terse-v1", score: "81.0%", fill: 0.81 },
];

function ExamplePreview() {
  return (
    <Box
      role="img"
      aria-label="Example leaderboard: three runs ranked by answer correctness"
      data-testid="leaderboards-empty-preview"
      sx={{
        width: "100%",
        maxWidth: 420,
        border: 1,
        borderColor: "divider",
        borderRadius: 1,
        p: 1.5,
        textAlign: "left",
      }}
    >
      <Typography typography="s3" color="text.secondary" sx={{ mb: 1 }}>
        Example · Answer correctness
      </Typography>
      <Stack gap={1}>
        {EXAMPLE.map((row, i) => (
          <Stack key={row.name} direction="row" alignItems="center" gap={1}>
            {i === 0 ? (
              <BestMark size={14} label="Best run in this example" />
            ) : (
              <Box sx={{ width: 14, height: 14, flexShrink: 0 }} aria-hidden="true" />
            )}
            <Typography typography="s1" noWrap sx={{ width: 170 }}>
              {row.name}
            </Typography>
            <Box
              sx={{
                flex: 1,
                height: 6,
                borderRadius: 0.5,
                bgcolor: "action.hover",
              }}
            >
              <Box
                sx={{
                  width: `${row.fill * 100}%`,
                  height: 1,
                  borderRadius: 0.5,
                  bgcolor: i === 0 ? "text.primary" : "text.disabled",
                }}
              />
            </Box>
            <Typography typography="s1" sx={{ width: 44, textAlign: "right" }}>
              {row.score}
            </Typography>
          </Stack>
        ))}
      </Stack>
    </Box>
  );
}

export default function LeaderboardsEmpty({
  onNew,
  onTemplate,
  readOnly = false,
}) {
  const canEdit = useCanEditLeaderboards();
  return (
    <Stack
      alignItems="center"
      gap={2}
      sx={{ py: 4, px: 2, textAlign: "center" }}
      data-testid="leaderboards-empty"
    >
      <ExamplePreview />
      <Box>
        <Typography variant="subtitle1">No leaderboard yet</Typography>
        <Typography variant="body2" color="text.secondary">
          Pick datasets, the evals to rank by and which runs count. The best run
          rises to the top.
        </Typography>
      </Box>
      {readOnly ? (
        <Typography variant="body2" color="text.secondary">
          You have view access. Ask a member of this workspace to create a
          leaderboard.
        </Typography>
      ) : (
        <>
          <ViewerLock locked={!canEdit} title={VIEWER_LEADERBOARD_REASON}>
            <Button
              variant="contained"
              color="primary"
              size="small"
              disabled={!canEdit}
              startIcon={<Iconify icon="solar:add-linear" width={18} />}
              onClick={onNew}
              sx={{ typography: "body2" }}
            >
              New leaderboard
            </Button>
          </ViewerLock>
          <Stack
            direction={{ xs: "column", sm: "row" }}
            gap={1}
            sx={{ width: "100%", maxWidth: 520 }}
          >
            {LEADERBOARD_TEMPLATES.map((t) => (
              <ButtonBase
                key={t.id}
                disabled={!canEdit}
                onClick={() => onTemplate(t.initial)}
                data-testid={`leaderboards-template-${t.id}`}
                sx={{
                  "&.Mui-disabled": { opacity: 0.6 },
                  flex: 1,
                  display: "block",
                  textAlign: "left",
                  border: 1,
                  borderColor: "divider",
                  borderRadius: 1,
                  p: 1.5,
                  "&:hover": { bgcolor: "action.hover" },
                }}
              >
                <Typography variant="subtitle2">{t.title}</Typography>
                <Typography typography="s3" color="text.secondary">
                  {t.description}
                </Typography>
              </ButtonBase>
            ))}
          </Stack>
        </>
      )}
    </Stack>
  );
}

LeaderboardsEmpty.propTypes = {
  onNew: PropTypes.func.isRequired,
  onTemplate: PropTypes.func.isRequired,
  readOnly: PropTypes.bool,
};
