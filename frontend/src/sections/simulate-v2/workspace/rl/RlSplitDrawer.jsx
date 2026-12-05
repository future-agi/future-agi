import PropTypes from "prop-types";
import { Box, Button, IconButton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import SideDrawer from "../../components/SideDrawer";
import {
  LOCK_NEEDS_BOTH,
  canLockSplit,
  moveSplitPatch,
  splitOf,
} from "../../_mock/release";
import { fairExamOf } from "../../_mock/fairExam";
import { scenarioTitle } from "../../_mock/scenarios";
import RlFairExam from "./RlFairExam";
import { TextLink } from "./RlParts";

const GROUPS = [
  { id: "train", label: "Train", hint: "Your trainer practises on these" },
  { id: "test", label: "Test", hint: "Held back to grade the trained model" },
];

/*
  Review split, without leaving the RL training tab: the scenarios grouped
  into Train and Test, each with one move. Moves are allowed until the lock;
  a locked split is read-only. The Scenarios tab still has the full table.
*/
export default function RlSplitDrawer({
  open,
  onClose,
  env,
  envState,
  patch,
  version,
  onOpenScenarios,
}) {
  const split = splitOf(envState);
  const byId = new Map((envState?.scenarios || []).map((s) => [s.id, s]));
  const moves = envState?.rlSplitMoves || {};
  const canMove = !!patch && !split.locked;
  const both = canLockSplit(envState);
  /* Before the lock only: a locked split is what it is. */
  const issues = split.locked ? [] : fairExamOf(env, envState, split);
  const move = (id, to) => patch(moveSplitPatch(envState, [id], to));

  return (
    <SideDrawer open={open} onClose={onClose} width={560}>
      <Box sx={{ height: "100%", display: "flex", flexDirection: "column" }}>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1.75,
            borderBottom: 1,
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Box flex={1} minWidth={0}>
            <Typography noWrap sx={{ typography: "m3", fontWeight: 600 }}>
              Review split
            </Typography>
            <Typography
              noWrap
              sx={{ typography: "s2", color: "text.secondary" }}
            >
              {[
                `Train ${split.train.length}`,
                `Test ${split.test.length}`,
                split.moved ? `${split.moved} moved by you` : null,
                split.locked ? `locked in ${version}` : null,
              ]
                .filter(Boolean)
                .join(" · ")}
            </Typography>
          </Box>
          <IconButton size="small" onClick={onClose} aria-label="Close">
            <Iconify icon="solar:close-linear" width={20} />
          </IconButton>
        </Stack>

        <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}>
          <Stack spacing={2}>
            <RlFairExam issues={issues} />
            {GROUPS.map((g) => {
              const ids = split[g.id];
              const to = g.id === "train" ? "test" : "train";
              return (
                <Box
                  key={g.id}
                  sx={{ border: 1, borderColor: "divider", borderRadius: 1 }}
                >
                  <Stack
                    direction="row"
                    alignItems="baseline"
                    spacing={1}
                    sx={{
                      px: 1.5,
                      py: 1,
                      borderBottom: ids.length ? 1 : 0,
                      borderColor: "divider",
                    }}
                  >
                    <Typography sx={{ typography: "s2", fontWeight: 600 }}>
                      {`${g.label} · ${ids.length}`}
                    </Typography>
                    <Typography
                      sx={{ typography: "s3", color: "text.tertiary" }}
                    >
                      {g.hint}
                    </Typography>
                  </Stack>
                  {ids.length === 0 && (
                    <Typography
                      sx={{
                        typography: "s3",
                        color: "text.tertiary",
                        px: 1.5,
                        pb: 1,
                      }}
                    >
                      None yet
                    </Typography>
                  )}
                  {ids.map((id, i) => {
                    const s = byId.get(id);
                    const title =
                      scenarioTitle(s?.title) || s?.name || s?.task || id;
                    const moved = moves[id] === g.id;
                    return (
                      <Stack
                        key={id}
                        direction="row"
                        alignItems="center"
                        spacing={1.5}
                        sx={{
                          px: 1.5,
                          minHeight: 36,
                          borderTop: i ? 1 : 0,
                          borderColor: "divider",
                        }}
                      >
                        <Typography
                          noWrap
                          sx={{ typography: "s2", flex: 1, minWidth: 0 }}
                        >
                          {title}
                        </Typography>
                        {moved && (
                          <Typography
                            sx={{
                              typography: "s3",
                              color: "text.tertiary",
                              flexShrink: 0,
                            }}
                          >
                            Moved by you
                          </Typography>
                        )}
                        {canMove && (
                          <TextLink
                            onClick={() => move(id, to)}
                            sx={{ typography: "s3", flexShrink: 0 }}
                          >
                            {`Move to ${to}`}
                          </TextLink>
                        )}
                      </Stack>
                    );
                  })}
                </Box>
              );
            })}
          </Stack>
        </Box>

        <Stack
          direction="row"
          alignItems="center"
          spacing={1.5}
          sx={{
            px: 2.5,
            py: 1.5,
            borderTop: 1,
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Typography
            sx={{
              typography: "s3",
              flex: 1,
              minWidth: 0,
              color:
                !both && !split.locked ? "status.danger.fg" : "text.tertiary",
            }}
          >
            {split.locked
              ? "Locked · moves apply to the next lock"
              : !both
                ? LOCK_NEEDS_BOTH
                : "Moves apply when you lock"}
          </Typography>
          {onOpenScenarios && (
            <TextLink onClick={onOpenScenarios} sx={{ typography: "s3" }}>
              Open in Scenarios
            </TextLink>
          )}
          <Button
            size="small"
            variant="contained"
            color="primary"
            onClick={onClose}
          >
            Done
          </Button>
        </Stack>
      </Box>
    </SideDrawer>
  );
}
RlSplitDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  env: PropTypes.object,
  envState: PropTypes.object.isRequired,
  /* Null for a read-only viewer: no moves. */
  patch: PropTypes.func,
  version: PropTypes.string.isRequired,
  onOpenScenarios: PropTypes.func,
};
