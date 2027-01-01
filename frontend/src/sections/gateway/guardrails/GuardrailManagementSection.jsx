import React, { useState } from "react";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Skeleton from "@mui/material/Skeleton";
import Stack from "@mui/material/Stack";
import Tab from "@mui/material/Tab";
import { useNavigate, useParams } from "react-router-dom";

import { CustomTabs } from "src/components/tabs/tabs";
import { paths } from "src/routes/paths";

import { GatewayPageFrame } from "../components/frame";
import { useGatewayContext } from "../context/useGatewayContext";
import {
  buildConfigPatch,
  guardrailsForSave,
  isConfigConflict,
  useConfigPatch,
} from "../hooks/useConfigPatch";
import { useOrgConfig } from "../providers/hooks/useOrgConfig";
import GuardrailConfigTab from "../settings/GuardrailConfigTab";
import { badCheckTimeout } from "../settings/valueProblems";
import {
  enabledChecksMissingCredentials,
  MODEL_GUARDRAIL_CHECKS,
} from "./catalog";
import { GUARDRAILS_OFF_BANNER } from "../utils/guardrailPipeline";
import FeedbackSummaryCard from "./FeedbackSummaryCard";
import GuardrailAnalyticsTab from "./GuardrailAnalyticsTab";
import TriggeredRequestsTab from "./logs/TriggeredRequestsTab";
import PoliciesTab from "./PoliciesTab";
import RulesView from "./rules/RulesView";
import GuardrailTestTab from "./test/GuardrailTestTab";
import { useGuardrailsOff } from "./hooks/useGuardrailsOff";

const gr = paths.dashboard.gateway.guardrails;

// Editable Guardrails Configuration view (preserves Fail Open, Save & Activate,
// and live E2E flow GW-E2E-004 on /dashboard/gateway/guardrails/configuration).
const GuardrailConfigurationTab = () => {
  const { data: orgConfig, isLoading } = useOrgConfig();
  const { gatewayId } = useGatewayContext();
  const saveConfig = useConfigPatch({
    action: "Saving guardrails",
    successMessage: "Config saved and activated",
  });
  const [localGuardrails, setLocalGuardrails] = useState(null);
  const [dirty, setDirty] = useState(false);

  const guardrailData = localGuardrails ?? orgConfig?.guardrails ?? {};
  const missingCredentialChecks = enabledChecksMissingCredentials(
    guardrailData,
    MODEL_GUARDRAIL_CHECKS,
  );
  const hasMissingCredentials = missingCredentialChecks.length > 0;
  // The field says what is wrong with the timeout.
  const saveBlocked =
    hasMissingCredentials ||
    badCheckTimeout(guardrailData, orgConfig?.guardrails);

  const handleChange = (updated) => {
    setLocalGuardrails(updated);
    setDirty(true);
  };

  const handleReset = () => {
    setLocalGuardrails(null);
    setDirty(false);
  };

  // Saved as the Org Config editor saves it: a policy-synced checks list stays
  // a list, a rule beside it stays a rule, and untouched entries keep their
  // stored shape, _policy and credentials. Only the guardrails are sent, so
  // this page puts no other setting back that was changed since it was opened.
  const handleSave = () => {
    if (saveBlocked) return;
    const guardrails = guardrailsForSave(
      localGuardrails,
      orgConfig?.guardrails,
    );
    saveConfig.mutate(
      {
        gatewayId,
        patch: buildConfigPatch(orgConfig, { guardrails }, ["guardrails"]),
        saved: orgConfig,
        guardrails,
      },
      {
        // The saved config has been read again by now: show that, not the edit.
        onSuccess: handleReset,
        // The edit was made from guardrails that are not the saved ones now.
        onError: (err) => {
          if (isConfigConflict(err)) handleReset();
        },
      },
    );
  };

  if (isLoading) {
    return (
      <Stack spacing={2}>
        <Skeleton variant="rounded" height={60} />
        <Skeleton variant="rounded" height={50} />
        <Skeleton variant="rounded" height={50} />
      </Stack>
    );
  }

  return (
    <Stack spacing={2}>
      {hasMissingCredentials && (
        <Alert
          severity="error"
          data-testid="guardrail-missing-credentials-alert"
        >
          Configure required credentials before saving:{" "}
          {missingCredentialChecks
            .map((item) => `${item.label} (${item.missingLabels.join(", ")})`)
            .join("; ")}
          .
        </Alert>
      )}
      {dirty && (
        <Alert
          severity="info"
          action={
            <Stack direction="row" spacing={1}>
              <Button
                variant="outlined"
                size="small"
                color="inherit"
                onClick={handleReset}
              >
                Reset
              </Button>
              <Button
                size="small"
                variant="contained"
                color="primary"
                onClick={handleSave}
                disabled={saveConfig.isPending || saveBlocked}
              >
                {saveConfig.isPending ? "Saving…" : "Save and activate"}
              </Button>
            </Stack>
          }
        >
          You have unsaved changes. Save to push guardrail config to the
          gateway.
        </Alert>
      )}
      <GuardrailConfigTab
        guardrails={guardrailData}
        saved={orgConfig?.guardrails}
        onChange={handleChange}
      />
    </Stack>
  );
};

// Views of the org's guardrails: Rules, Configuration (editable fail-open and
// Save & Activate), key-scoped Policies, Analytics, Feedback, Test, and Logs.
const TABS = [
  {
    id: "rules",
    label: "Rules",
    path: gr.root,
    slugs: [undefined, "overview"],
    Content: RulesView,
  },
  {
    id: "configuration",
    label: "Configuration",
    path: gr.configuration,
    slugs: ["configuration"],
    Content: GuardrailConfigurationTab,
  },
  {
    id: "policies",
    label: "Policies",
    path: gr.policies,
    slugs: ["policies"],
    Content: PoliciesTab,
  },
  {
    id: "analytics",
    label: "Analytics",
    path: gr.analytics,
    slugs: ["analytics"],
    Content: GuardrailAnalyticsTab,
  },
  {
    id: "feedback",
    label: "Feedback",
    path: gr.feedback,
    slugs: ["feedback"],
    Content: FeedbackSummaryCard,
  },
  {
    id: "test",
    label: "Test",
    path: gr.playground,
    slugs: ["playground"],
    Content: GuardrailTestTab,
  },
  {
    id: "logs",
    label: "Logs",
    path: gr.logs,
    slugs: ["logs"],
    Content: TriggeredRequestsTab,
  },
];

const GuardrailManagementSection = () => {
  const { tab: slug } = useParams();
  const navigate = useNavigate();
  const { gatewayId, gateway } = useGatewayContext();
  const current = TABS.find((tab) => tab.slugs.includes(slug)) || TABS[0];
  const { Content } = current;
  // Every view says so first while the gateway runs no check.
  const off = useGuardrailsOff(gatewayId);

  return (
    <GatewayPageFrame
      // A Member changes policies too; that tab tells a Viewer itself.
      adminNotice={current.id !== "policies"}
      title="Guardrails"
      description="Checks on the requests through this gateway, before the model is called, and on the model's answer."
    >
      <Box>
        <CustomTabs
          value={current.id}
          onChange={(_, id) =>
            navigate(TABS.find((tab) => tab.id === id).path, { replace: true })
          }
          variant="scrollable"
          scrollButtons={false}
          aria-label="Guardrails views"
        >
          {TABS.map((tab) => (
            <Tab key={tab.id} value={tab.id} label={tab.label} />
          ))}
        </CustomTabs>
      </Box>
      {off && (
        <Alert severity="warning" data-testid="guardrails-off-banner">
          {GUARDRAILS_OFF_BANNER}
        </Alert>
      )}
      {current.id === "test" || current.id === "logs" ? (
        <Content
          gatewayId={gatewayId}
          delegatedPlaygroundAvailable={gateway?.delegatedPlaygroundAvailable}
        />
      ) : (
        <Content gatewayId={gatewayId} />
      )}
    </GatewayPageFrame>
  );
};

export default GuardrailManagementSection;
