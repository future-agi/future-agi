import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import {
  Box,
  IconButton,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import SideDrawer from "../../components/SideDrawer";
import { rlRunCountOf } from "../../_mock/rlRuns";
import RlTrainingGuide from "./RlTrainingGuide";
import RlTryPanel from "./RlTryPanel";
import { TextLink } from "./RlParts";

/*
  The RL training drawer, opened from the header's RL training button (next
  to Run simulation), the release card's RL row and the empty Training runs
  list. Two views, switched like Run from code's: Connect your trainer (plain
  instructions) and Try a task (play one task before spending credits on a
  run). The runs themselves live in Runs › Training runs; the footer goes
  there.
*/
const VIEWS = [
  { id: "connect", label: "Connect your trainer" },
  { id: "try", label: "Try a task" },
];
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
  const [view, setView] = useState("connect");
  useEffect(() => {
    if (open) setView("connect");
  }, [open]);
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
              Train a model on this environment with your own trainer.
            </Typography>
          </Box>
          <IconButton size="small" onClick={onClose} aria-label="Close">
            <Iconify icon="solar:close-linear" width={16} />
          </IconButton>
        </Stack>

        <Box sx={{ px: 2.5, py: 2, flex: 1, minHeight: 0, overflowY: "auto" }}>
          <ToggleButtonGroup
            exclusive
            size="small"
            value={view}
            onChange={(_, v) => v && setView(v)}
            aria-label="RL training view"
            sx={{ mb: 2.5 }}
          >
            {VIEWS.map((v) => (
              <ToggleButton key={v.id} value={v.id}>
                {v.label}
              </ToggleButton>
            ))}
          </ToggleButtonGroup>
          {open && view === "connect" && (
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
          {open && view === "try" && (
            <RlTryPanel
              key={env.id}
              env={env}
              envState={envState}
              patch={patch}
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
