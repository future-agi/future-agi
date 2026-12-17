import React from "react";
import PropTypes from "prop-types";
import { Box, Button, Stack, Typography } from "@mui/material";
import { Link as RouterLink, useNavigate, useParams } from "react-router-dom";
import { useRunConfigs } from "src/api/develop/r2";
import PageHeader from "src/components/page-header";
import Section from "src/components/section";
import BackButton from "../develop-detail/Common/BackButton";

const TAB_LABELS = {
  data: "Data",
  matrix: "Matrix",
  paths: "Paths",
  summary: "Summary",
};
const CLASSIC_TITLES = {
  data: "Data isn’t available for classic experiments",
  matrix: "Matrix isn't available for classic experiments",
  paths: "Paths isn't available for classic experiments",
  summary: "Summary isn’t available for classic experiments",
};
const CLASSIC_BODY =
  "Classic experiments save answers but don't have run results. Go back to Experiments and use Side by side for tasks with saved answers.";
const MIXED_BODY =
  "This selection includes a classic experiment, which has no run results. Open the other run on its own to see its results.";
const FALLBACK_BODY =
  "This selection includes a classic experiment with no run results. Go back to Experiments and choose a run.";

const PRIMARY_SX = { minHeight: 44 };

function BackToExperiments({ to, secondary = false }) {
  if (secondary) {
    return (
      <Button component={RouterLink} to={to} variant="text" sx={PRIMARY_SX}>
        Back to Experiments
      </Button>
    );
  }
  return (
    <Button component={RouterLink} to={to} variant="contained" sx={PRIMARY_SX}>
      Back to Experiments
    </Button>
  );
}

BackToExperiments.propTypes = {
  to: PropTypes.string.isRequired,
  secondary: PropTypes.bool,
};

function MixedSelection({
  dataset,
  tab,
  title,
  nativeRunIds,
  experimentsHref,
}) {
  const catalog = useRunConfigs(dataset, {
    // Error ownership belongs only to this shell, not the native catalog.
    queryKey: ["develop", "compare-blocked-run-catalog", dataset],
    meta: { errorHandled: true },
  });
  const solo = catalog.isSuccess
    ? nativeRunIds.find((id) =>
        catalog.data?.results?.some(({ run_id }) => run_id === id),
      )
    : undefined;
  const soloHref = solo
    ? `/dashboard/develop/${dataset}/compare/${tab}?${new URLSearchParams({ runs: solo })}`
    : null;
  return (
    <Section
      title={title}
      // K3: while the catalog is pending the MIXED body stays, with the solo
      // action disabled and Back to Experiments usable; only a failure or no
      // match switches to the choose-a-run fallback.
      description={solo || catalog.isPending ? MIXED_BODY : FALLBACK_BODY}
    >
      <Stack direction="row" useFlexGap flexWrap="wrap" gap={1}>
        {soloHref ? (
          <Button
            component={RouterLink}
            to={soloHref}
            variant="contained"
            sx={PRIMARY_SX}
          >
            Open run on its own
          </Button>
        ) : (
          <>
            {catalog.isPending && (
              <Button variant="contained" disabled sx={PRIMARY_SX}>
                Open run on its own
              </Button>
            )}
            <BackToExperiments
              to={experimentsHref}
              secondary={catalog.isPending}
            />
          </>
        )}
      </Stack>
    </Section>
  );
}

MixedSelection.propTypes = {
  dataset: PropTypes.string.isRequired,
  tab: PropTypes.string.isRequired,
  title: PropTypes.string.isRequired,
  nativeRunIds: PropTypes.arrayOf(PropTypes.string).isRequired,
  experimentsHref: PropTypes.string.isRequired,
};

export default function CompareBlockedState({ tab, nativeRunIds }) {
  const { dataset } = useParams();
  const navigate = useNavigate();
  const experimentsHref = `/dashboard/develop/${dataset}?tab=experiments`;
  const label = TAB_LABELS[tab];
  const mixed = nativeRunIds.length > 0;
  const title =
    mixed && (tab === "data" || tab === "summary")
      ? `This selection can’t be compared in ${label}`
      : CLASSIC_TITLES[tab];

  return (
    <Box
      sx={{
        flex: 1,
        minWidth: 0,
        bgcolor: "background.paper",
        px: { xs: 2, sm: 3 },
        py: 2,
        "& :is(a, button):focus-visible": {
          outline: (theme) => `2px solid ${theme.palette.border.focus}`,
          outlineOffset: 2,
        },
      }}
    >
      <PageHeader
        title="Compare runs"
        back={
          <Box
            sx={{
              // Back is a full 44 px target on a phone.
              "@media (max-width: 599.95px)": {
                "& .MuiButton-root": { minHeight: 44, minWidth: 44 },
              },
            }}
          >
            <BackButton onBack={() => navigate(experimentsHref)} />
          </Box>
        }
      />
      <Typography
        variant="s1"
        component="p"
        color="text.secondary"
        sx={{ mb: 3 }}
      >
        {label}
      </Typography>
      <Box sx={{ maxWidth: 520 }}>
        {mixed ? (
          <MixedSelection
            dataset={dataset}
            tab={tab}
            title={title}
            nativeRunIds={nativeRunIds}
            experimentsHref={experimentsHref}
          />
        ) : (
          <Section title={title} description={CLASSIC_BODY}>
            <BackToExperiments to={experimentsHref} />
          </Section>
        )}
      </Box>
    </Box>
  );
}

CompareBlockedState.propTypes = {
  tab: PropTypes.oneOf(Object.keys(TAB_LABELS)).isRequired,
  nativeRunIds: PropTypes.arrayOf(PropTypes.string).isRequired,
};
