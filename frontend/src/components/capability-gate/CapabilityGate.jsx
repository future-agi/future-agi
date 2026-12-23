import { Suspense } from "react";
import PropTypes from "prop-types";
import Button from "@mui/material/Button";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";
import Iconify from "src/components/iconify";
import { CAPABILITY, useCapabilities } from "src/hooks/useCapabilities";
import ContentSkeleton from "src/components/content-skeleton";
import lazyWithRetry from "src/utils/lazyWithRetry";

// The upgrade preview only shows when a feature is locked, so it loads then.
const OSSUpgradeGate = lazyWithRetry(
  () => import("src/components/oss-upgrade-gate"),
);

const CONTACT_URL = "https://futureagi.com/talk-to-human";

const CAPABILITY_PREVIEW = Object.freeze({
  [CAPABILITY.ERROR_FEED]: "errorFeed",
  [CAPABILITY.FALCON_AI]: "falconAI",
  [CAPABILITY.INSTANT_EVAL]: "instantEval",
  [CAPABILITY.INSIGHTS]: "insights",
  [CAPABILITY.FIX_MY_AGENT]: "fixMyAgent",
  [CAPABILITY.OPTIMIZATION]: "optimization",
  [CAPABILITY.DATA_MASKING]: "dataMasking",
  [CAPABILITY.PROTECT]: "protect",
});

const GateLoading = () => (
  <Stack
    alignItems="center"
    justifyContent="center"
    sx={{ height: 1, minHeight: 240 }}
  >
    <ContentSkeleton variant="panel" />
  </Stack>
);

// `label` names the feature in the fallback, so a user never reads its key.
// `preview` names the upgrade card to show when it differs from the
// feature's own: Topics is granted by Insights but has its own card.
export default function CapabilityGate({ feature, label, preview, children }) {
  const { data, isLoading, isError, refetch } = useCapabilities();

  if (isLoading) {
    return <GateLoading />;
  }

  // A transient /api/capabilities/ failure is not a denial — showing the
  // upsell here would misread a network blip as "your plan lacks this".
  // Offer a neutral retry instead.
  if (isError) {
    return (
      <Stack
        alignItems="center"
        justifyContent="center"
        spacing={2}
        sx={{ height: 1, minHeight: 240, px: 3, textAlign: "center" }}
      >
        <Iconify
          icon="solar:cloud-cross-linear"
          sx={{ width: 43, height: 43, color: "text.secondary" }}
        />
        <Typography variant="body1">
          Couldn&apos;t verify feature access.
        </Typography>
        <Typography variant="body2" color="text.secondary">
          Check your connection and try again.
        </Typography>
        <Button variant="outlined" color="inherit" onClick={() => refetch()}>
          Retry
        </Button>
      </Stack>
    );
  }

  const featureData = data?.features?.[feature];
  const allowed = featureData?.allowed === true;

  if (allowed) {
    return children;
  }

  const reasonCode = featureData?.reason_code;

  const previewFeature = preview ?? CAPABILITY_PREVIEW[feature];
  if (previewFeature) {
    return (
      <Suspense fallback={<GateLoading />}>
        <OSSUpgradeGate feature={previewFeature} reasonCode={reasonCode} />
      </Suspense>
    );
  }

  return (
    <Stack
      alignItems="center"
      justifyContent="center"
      spacing={2}
      sx={{ height: 1, minHeight: 480, px: 3, textAlign: "center" }}
    >
      <Iconify
        icon="solar:rocket-linear"
        sx={{ width: 64, height: 64, color: "primary.main" }}
      />
      <Typography variant="h5">This feature requires an upgrade.</Typography>
      <Typography variant="body2" color="text.secondary" sx={{ maxWidth: 480 }}>
        {label
          ? `${label} is not included in your current license. Upgrade to unlock this feature.`
          : reasonCode
            ? `Access to "${feature}" is restricted: ${reasonCode}.`
            : `"${feature}" is not included in your current license. Upgrade to unlock this feature.`}
      </Typography>
      <Button
        variant="contained"
        color="primary"
        href={CONTACT_URL}
        target="_blank"
        rel="noopener"
      >
        Contact us to upgrade
      </Button>
    </Stack>
  );
}

CapabilityGate.propTypes = {
  feature: PropTypes.string.isRequired,
  label: PropTypes.string,
  preview: PropTypes.string,
  children: PropTypes.node,
};
