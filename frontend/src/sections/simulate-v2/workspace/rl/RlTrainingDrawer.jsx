import PropTypes from "prop-types";
import { Box, IconButton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import SideDrawer from "../../components/SideDrawer";
import { rlRunCountOf } from "../../_mock/rlRuns";
import RlTrainingGuide from "./RlTrainingGuide";
import { TextLink } from "./RlParts";
import { RL_COPY } from "./rlCopy";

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
            <Typography component="h2" sx={{ typography: "m1", fontWeight: 600 }}>
              {RL_COPY.title}
            </Typography>
            <Typography sx={{ typography: "s1", color: "text.tertiary" }}>
              {RL_COPY.subtitle}
            </Typography>
          </Box>
          <IconButton size="small" onClick={onClose} aria-label="Close">
            <Iconify icon="solar:close-linear" width={14} />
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
            {count ? RL_COPY.footer.count(count) : RL_COPY.footer.none}
          </Typography>
          <TextLink onClick={onSeeRuns} sx={{ typography: "s2" }}>
            {RL_COPY.footer.seeRuns}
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
