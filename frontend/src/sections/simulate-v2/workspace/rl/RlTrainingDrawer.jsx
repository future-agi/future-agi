import PropTypes from "prop-types";
import {
  Box,
  IconButton,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import SideDrawer from "../../components/SideDrawer";
import { rlRunCountOf } from "../../_mock/rlRuns";
import { benchGraderOf } from "../../_mock/rlBenchmark";
import RlTrainingGuide from "./RlTrainingGuide";
import { TextLink } from "./RlParts";

/*
  The RL training drawer, opened from the header's RL training button (next
  to Run simulation), the release card's RL row and the empty Training runs
  list. One view: Connect your trainer (plain instructions). Try a task was
  removed 9 Dec. The runs themselves live in Runs › Training runs; the footer goes
  there.
*/
export default function RlTrainingDrawer({
  open,
  onClose,
  env,
  envState,
  patch,
  onGo,
  onSeeRuns,
}) {
  const count = rlRunCountOf(envState) || 0;
  const bench = benchGraderOf(env);
  return (
    <SideDrawer open={open} onClose={onClose} width={{ xs: "100%", md: 640 }}>
      <Stack sx={{ height: "100%" }}>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.5}
          sx={{ px: 2.5, py: 2, borderBottom: 1, borderColor: "divider" }}
        >
          <Box flex={1} minWidth={0}>
            <Typography
              sx={{ fontSize: 16, lineHeight: "24px", fontWeight: 600 }}
            >
              RL training
            </Typography>
            <Typography
              sx={{ fontSize: 13, lineHeight: "20px", color: "text.tertiary" }}
            >
              {bench
                ? `Train a model with your own trainer. ${bench.name}'s grader scores each attempt.`
                : "Train a model with your own trainer. Each attempt scores 1 if it passes, 0 if not."}
            </Typography>
          </Box>
          <IconButton size="small" onClick={onClose} aria-label="Close">
            <Iconify icon="solar:close-linear" width={16} />
          </IconButton>
        </Stack>

        <Box sx={{ px: 2.5, py: 2, flex: 1, minHeight: 0, overflowY: "auto" }}>
          {open && (
            <RlTrainingGuide
              key={env.id}
              env={env}
              envState={envState}
              patch={patch}
              onGo={(tab) => {
                onClose();
                onGo(tab);
              }}
            />
          )}
        </Box>

        <Stack
          direction="row"
          alignItems="center"
          sx={{ px: 2.5, py: 1.5, borderTop: 1, borderColor: "divider" }}
        >
          <Typography
            sx={{ typography: "s2", color: "text.secondary", flex: 1 }}
          >
            {count
              ? `${count} training run${count === 1 ? "" : "s"} · open one to score it on the test split`
              : "Runs your trainer sends show in Runs › Training runs"}
          </Typography>
          <TextLink onClick={onSeeRuns} sx={{ typography: "s2" }}>
            See training runs
          </TextLink>
        </Stack>
      </Stack>
    </SideDrawer>
  );
}
RlTrainingDrawer.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
  patch: PropTypes.func,
  onGo: PropTypes.func.isRequired,
  onSeeRuns: PropTypes.func.isRequired,
};
