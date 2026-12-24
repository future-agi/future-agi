import React, { useMemo } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Tab from "@mui/material/Tab";
import Tabs from "@mui/material/Tabs";
import { useSearchParams } from "react-router-dom";

import { useCanManageDeployments } from "src/sections/omega/code/manageRole";

import AccessApiSettingsSection from "./AccessApiSettingsSection";
import ActivityUsageSettingsSection from "./ActivityUsageSettingsSection";
import AutomationHooksSettingsSection from "./AutomationHooksSettingsSection";
import DomainsNetworkSettingsSection from "./DomainsNetworkSettingsSection";
import EnvironmentAdvancedSection from "./EnvironmentAdvancedSection";
import GeneralSettingsSection from "./GeneralSettingsSection";
import HealthAlertsSettingsSection from "./HealthAlertsSettingsSection";
import ResourcesSettingsSection from "./ResourcesSettingsSection";

const SETTINGS_SUBTABS = [
  { id: "scaling", label: "Scaling & Tracing" },
  { id: "general", label: "General" },
  { id: "environment", label: "Environment & Groups" },
  { id: "resources", label: "Resources & Limits" },
  { id: "health", label: "Health & Alerts" },
  { id: "domains", label: "Domains & Network" },
  { id: "access", label: "Access & API" },
  { id: "automation", label: "Automation & Hooks" },
  { id: "activity", label: "Activity & Usage" },
];

const VALID_IDS = new Set(SETTINGS_SUBTABS.map((t) => t.id));

export default function DeploymentSettingsSections({
  deployment,
  onUpdated,
  canManageOverride,
  children,
}) {
  const [searchParams, setSearchParams] = useSearchParams();
  const roleCanManage = useCanManageDeployments();
  const canManage =
    typeof canManageOverride === "boolean" ? canManageOverride : roleCanManage;

  const requested = searchParams.get("section") || "scaling";
  const active = VALID_IDS.has(requested) ? requested : "scaling";

  const handleSelect = (_, nextId) => {
    const nextParams = new URLSearchParams(searchParams);
    if (nextId === "scaling") {
      nextParams.delete("section");
    } else {
      nextParams.set("section", nextId);
    }
    setSearchParams(nextParams, { replace: true });
  };

  const sectionContent = useMemo(() => {
    switch (active) {
      case "general":
        return (
          <GeneralSettingsSection
            deployment={deployment}
            canManage={canManage}
            onUpdated={onUpdated}
          />
        );
      case "environment":
        return (
          <EnvironmentAdvancedSection
            deployment={deployment}
            canManage={canManage}
            onUpdated={onUpdated}
          />
        );
      case "resources":
        return (
          <ResourcesSettingsSection
            deployment={deployment}
            canManage={canManage}
            onUpdated={onUpdated}
          />
        );
      case "health":
        return (
          <HealthAlertsSettingsSection
            deployment={deployment}
            canManage={canManage}
            onUpdated={onUpdated}
          />
        );
      case "domains":
        return (
          <DomainsNetworkSettingsSection
            deployment={deployment}
            canManage={canManage}
            onUpdated={onUpdated}
          />
        );
      case "access":
        return (
          <AccessApiSettingsSection
            deployment={deployment}
            canManage={canManage}
            onUpdated={onUpdated}
          />
        );
      case "automation":
        return (
          <AutomationHooksSettingsSection
            deployment={deployment}
            canManage={canManage}
            onUpdated={onUpdated}
          />
        );
      case "activity":
        return (
          <ActivityUsageSettingsSection
            deployment={deployment}
            canManage={canManage}
            onUpdated={onUpdated}
          />
        );
      case "scaling":
      default:
        return children;
    }
  }, [active, canManage, children, deployment, onUpdated]);

  return (
    <Box
      data-testid="deployment-settings-sections"
      sx={{ display: "flex", flexDirection: "column", gap: 2 }}
    >
      <Box sx={{ borderBottom: "1px solid", borderColor: "divider" }}>
        <Tabs
          value={active}
          onChange={handleSelect}
          variant="scrollable"
          scrollButtons="auto"
          aria-label="Deployment settings categories"
        >
          {SETTINGS_SUBTABS.map((tab) => (
            <Tab
              key={tab.id}
              value={tab.id}
              label={tab.label}
              data-testid={`settings-subtab-${tab.id}`}
              disableRipple
            />
          ))}
        </Tabs>
      </Box>
      <Box data-testid={`settings-subpanel-${active}`}>{sectionContent}</Box>
    </Box>
  );
}

DeploymentSettingsSections.propTypes = {
  deployment: PropTypes.object.isRequired,
  onUpdated: PropTypes.func,
  canManageOverride: PropTypes.bool,
  children: PropTypes.node,
};
