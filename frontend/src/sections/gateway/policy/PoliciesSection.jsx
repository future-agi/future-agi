import React, { useCallback } from "react";
import { Tab } from "@mui/material";
import { useNavigate, useParams } from "react-router-dom";
import { paths } from "src/routes/paths";
import { CustomTabs } from "src/components/tabs/tabs";
import { GatewayPageFrame } from "../components/frame";
import GatewayEmptyState from "../components/GatewayEmptyState";
import AccessTab from "./access/AccessTab";
import DataTab from "./data/DataTab";
import PresetsTab from "./presets/PresetsTab";
import VersionsTab from "./versions/VersionsTab";
import RolloutTab from "./rollout/RolloutTab";

// `available: false` marks a tab this gateway has nothing for yet. While
// every tab is unavailable the page shows one empty state, not a tab bar of
// five identical messages; the tabs come back once one of them has content.
const TABS = [
  { slug: "access", label: "Access", Content: AccessTab, available: false },
  { slug: "data", label: "Data", Content: DataTab, available: false },
  { slug: "presets", label: "Presets", Content: PresetsTab, available: false },
  {
    slug: "versions",
    label: "Versions",
    Content: VersionsTab,
    available: false,
  },
  { slug: "rollout", label: "Rollout", Content: RolloutTab, available: false },
];

const PoliciesSection = () => {
  const { tab: tabSlug } = useParams();
  const navigate = useNavigate();
  const tabIndex = Math.max(
    TABS.findIndex((tab) => tab.slug === tabSlug),
    0,
  );
  const { Content } = TABS[tabIndex];
  const anyAvailable = TABS.some((tab) => tab.available);

  const handleTabChange = useCallback(
    (_, index) =>
      navigate(paths.dashboard.gateway.policies[TABS[index].slug], {
        replace: true,
      }),
    [navigate],
  );

  return (
    <GatewayPageFrame
      title="Policies"
      description="Who can call which models, what data may leave, and how policy changes roll out"
    >
      {anyAvailable ? (
        <>
          <CustomTabs
            value={tabIndex}
            onChange={handleTabChange}
            sx={{ borderBottom: 1, borderColor: "divider" }}
          >
            {TABS.map((tab) => (
              <Tab key={tab.slug} label={tab.label} />
            ))}
          </CustomTabs>
          <Content />
        </>
      ) : (
        <GatewayEmptyState
          title="Not available on this gateway"
          description="This gateway has no policies of its own yet: keys, providers and models are set on their own pages, logging in Gateway settings, and routing on the Routing page."
        />
      )}
    </GatewayPageFrame>
  );
};

export default PoliciesSection;
