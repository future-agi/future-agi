import PropTypes from "prop-types";
import { useSearchParams } from "react-router-dom";
import {
  Box,
  Button,
  IconButton,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import ErrorState from "src/components/error-state/ErrorState";
import { useRlAccess } from "src/api/rl-training/rlAccess";
import { useTrainingRuns } from "src/api/rl-training/trainingRuns";
import {
  useEnvironmentVersions,
  useLockPreview,
} from "src/api/simulate-environments/versions";
import SideDrawer from "../../components/SideDrawer";
import { RL_COPY, RL_SETUP_PARAM } from "./rl.constants";
import RlTrainingGuide, { TextLink } from "./RlTrainingGuide";

// Until the Training runs tab lands this falls back to Overview.
const TRAINING_RUNS_TAB = "rl-training";

export function RlDrawerHeader({ onClose }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.5}
      sx={{
        px: 2.5,
        py: 2,
        borderBottom: 1,
        borderColor: "divider",
        flexShrink: 0,
      }}
    >
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Typography
          component="h2"
          sx={{ typography: "m1", fontWeight: "fontWeightSemiBold" }}
        >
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
  );
}
RlDrawerHeader.propTypes = { onClose: PropTypes.func.isRequired };

/*
  The RL training drawer, open while the URL has ?rlSetup=1 (the header button, the
  release card's row and the empty Training runs list all set it). The lock card's
  actions need the versions read and the lock preview beside rl-access, as the
  Overview's locked-version card does.
*/
export default function RlTrainingDrawer({ env, detailRead }) {
  const [params, setParams] = useSearchParams();
  const open = params.get(RL_SETUP_PARAM) === "1";
  const isVoice = env.surface === "voice";
  const access = useRlAccess(env.id, { enabled: open && !isVoice });
  const channelKnown =
    Boolean(env.surface) ||
    detailRead.isSuccess ||
    access.data?.rlAvailable === true;
  const enabled = open && !isVoice && channelKnown;
  const versions = useEnvironmentVersions(env.id, { enabled });
  const preview = useLockPreview(env.id, { enabled });
  const runs = useTrainingRuns(env.id, { enabled });

  const reads = [
    ...(channelKnown ? [] : [detailRead]),
    access,
    versions,
    preview,
  ];
  const failed = reads.filter((read) => read.isLoadingError);
  const loading = reads.some((read) => read.isPending);

  const leave = (tab) =>
    setParams(
      (current) => {
        const next = new URLSearchParams(current);
        next.delete(RL_SETUP_PARAM);
        if (tab) next.set("tab", tab);
        return next;
      },
      { replace: !tab },
    );
  const close = () => leave();
  const count = runs.data?.namedCount;

  return (
    <SideDrawer
      open={open}
      onClose={close}
      width={{ xs: "100%", md: 640 }}
      hideClose
    >
      <Stack
        role="dialog"
        aria-label={RL_COPY.title}
        sx={{ height: "100%", minHeight: 0 }}
      >
        <RlDrawerHeader onClose={close} />

        <Box
          data-testid="rl-training-body"
          sx={{ flex: 1, minHeight: 0, overflowY: "auto", px: 2.5, py: 2 }}
        >
          {isVoice ? (
            <Box
              sx={{
                border: 1,
                borderColor: "divider",
                borderRadius: 1,
                p: 1.5,
              }}
            >
              <Typography
                sx={{ typography: "s1", fontWeight: "fontWeightMedium" }}
              >
                {RL_COPY.voice.title}
              </Typography>
              <Typography sx={{ typography: "s1", color: "text.tertiary" }}>
                {RL_COPY.voice.body}
              </Typography>
            </Box>
          ) : failed.length > 0 ? (
            <ErrorState
              title={RL_COPY.loadError}
              action={
                <Button
                  variant="outlined"
                  color="inherit"
                  size="small"
                  startIcon={<Iconify icon="solar:refresh-linear" width={14} />}
                  // The footer's runs error hides behind this one, so this Try again covers it.
                  onClick={() =>
                    [...failed, ...(runs.isLoadingError ? [runs] : [])].forEach(
                      (read) => read.refetch(),
                    )
                  }
                >
                  {RL_COPY.retry}
                </Button>
              }
            />
          ) : (
            <RlTrainingGuide
              env={env}
              access={access.data}
              versions={versions.data}
              preview={preview.data}
              loading={loading}
              refreshing={access.isFetching}
              onGo={leave}
            />
          )}
        </Box>

        {!isVoice && (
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
            <Box sx={{ flex: 1, minWidth: 0 }}>
              {/* runs/ waits on rl-access, so the body's error covers it. */}
              {runs.isPending && failed.length ? null : runs.isPending ? (
                <Skeleton
                  variant="rounded"
                  width={120}
                  height={14}
                  sx={{ bgcolor: "divider" }}
                />
              ) : (
                // One Try again at a time: the body's covers runs while the body has failed too.
                <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                  {runs.isLoadingError
                    ? !failed.length && (
                        <>
                          {RL_COPY.footer.loadError}{" "}
                          <TextLink onClick={() => runs.refetch()}>
                            {RL_COPY.retry}
                          </TextLink>
                        </>
                      )
                    : count
                      ? RL_COPY.footer.count(count)
                      : RL_COPY.footer.none}
                </Typography>
              )}
            </Box>
            <TextLink onClick={() => leave(TRAINING_RUNS_TAB)}>
              {RL_COPY.footer.seeRuns}
            </TextLink>
          </Stack>
        )}
      </Stack>
    </SideDrawer>
  );
}
RlTrainingDrawer.propTypes = {
  detailRead: PropTypes.shape({
    isPending: PropTypes.bool,
    isSuccess: PropTypes.bool,
    isLoadingError: PropTypes.bool,
    refetch: PropTypes.func,
  }).isRequired,
  env: PropTypes.shape({
    id: PropTypes.string.isRequired,
    name: PropTypes.string,
    surface: PropTypes.string,
  }).isRequired,
};
