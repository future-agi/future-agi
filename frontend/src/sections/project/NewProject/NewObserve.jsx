import {
  Box,
  Button,
  LinearProgress,
  Stack,
  Tab,
  Typography,
} from "@mui/material";
import PropTypes from "prop-types";
import { SegmentedTabs } from "src/components/tabs/tabs";
import React, { useState } from "react";
import { Events, handleOnDocsClicked, trackEvent } from "src/utils/Mixpanel";
import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

import InstructionTitle from "./InstructionTitle";
import InstructionCodeCopy from "./InstructionCodeCopy";
import { useNavigate } from "react-router-dom";
import { useOrganization } from "src/contexts/OrganizationContext";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import CreateApiKey from "src/sections/keys/view/CreateApiKey";
import { canManageKeys } from "src/sections/keys/view/keyAccess";
import ObserveInstruments from "./ObserveInstuments";

const NewObserve = ({
  showPlaceholderHint = false,
  showApiKeyActions = true,
  onSnippetCopy,
} = {}) => {
  const navigate = useNavigate();
  const { currentOrganizationRole } = useOrganization() ?? {};
  const { currentWorkspaceRole } = useWorkspace() ?? {};
  const canCreateKey = canManageKeys(
    currentOrganizationRole,
    currentWorkspaceRole,
  );
  const [openCreateKey, setOpenCreateKey] = useState(false);
  const [languageTab, setLanguageTab] = useState("python");
  const {
    data: keysData,
    isSuccess,
    isLoading,
    error,
    refetch,
  } = useQuery({
    queryKey: ["keys"],
    queryFn: () =>
      axios.get(endpoints.project.getCodeBlockTracer, {
        params: {
          project_type: "observe",
        },
      }),
    select: (d) => d.data?.result,
  });

  const tabOptions = [
    { label: "Python", value: "python", disabled: false },
    { label: "Typescript", value: "typescript", disabled: false },
  ];

  const cleanCode = (code) => {
    if (typeof code !== "string") return "Code not available";
    return code.replace(/^\n+/, "").replace(/\n+$/, "");
  };

  // Helper functions to get the correct code based on active tabs
  const getCodeBySection = (section) => {
    const languageKey = languageTab === "python" ? "Python" : "TypeScript";
    return cleanCode(keysData[section]?.[languageKey]);
  };

  if (!isSuccess || !keysData) return <LinearProgress />;

  return (
    <Box
      sx={{
        width: "100%",
        display: "flex",
        flexDirection: "column",
        gap: 4, // 32px spacing between major sections
      }}
    >
      {/* Installation & Keys Section */}
      <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
        <InstructionTitle
          title="Install Dependencies"
          description="For more instructions, checkout our "
          url="https://docs.futureagi.com/docs/observe"
          urltext="Docs"
          onUrlClick={() => handleOnDocsClicked("observe_page")}
        />

        <InstructionTitle description="Configure your application to send traces to Future AGI" />

        {/* Tab selector for installation */}
        <Box sx={{ mb: 1.5 }}>
          <SegmentedTabs
            value={languageTab}
            onChange={(e, value) => setLanguageTab(value)}
          >
            {tabOptions.map((tab) => (
              <Tab
                key={`config-${tab.value}`}
                label={tab.label}
                value={tab.value}
                disabled={tab.disabled}
              />
            ))}
          </SegmentedTabs>
        </Box>

        <InstructionCodeCopy
          text={getCodeBySection("installation_guide")}
          language={languageTab}
          onCopy={onSnippetCopy}
        />

        {/* API Keys */}
        <Box sx={{ mt: 1.5 }}>
          <Stack
            direction="row"
            alignItems="center"
            justifyContent="space-between"
            flexWrap="wrap"
            gap={1}
          >
            <InstructionTitle
              title="Load API keys"
              description="Use your Future AGI API key and secret key to authenticate traces."
            />
            {showApiKeyActions &&
              (canCreateKey ? (
                <Stack direction="row" spacing={1} alignItems="center">
                  <Button
                    size="small"
                    variant="contained"
                    color="primary"
                    onClick={() => {
                      trackEvent(Events.onboardingStartHereClicked, {
                        surface: "observe_step",
                        action: "create_key",
                      });
                      setOpenCreateKey(true);
                    }}
                  >
                    Create API key
                  </Button>
                  <Button
                    size="small"
                    variant="outlined"
                    onClick={() => navigate("/dashboard/keys")}
                  >
                    Manage keys
                  </Button>
                </Stack>
              ) : (
                <Typography variant="body2" color="text.secondary">
                  Ask an organization admin to create an API key for you.
                </Typography>
              ))}
          </Stack>
          {showPlaceholderHint && (
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ display: "block", mt: 0.5 }}
            >
              Replace YOUR_FI_API_KEY and YOUR_FI_SECRET_KEY with the key you
              just created.
            </Typography>
          )}
        </Box>
        {showApiKeyActions && openCreateKey && (
          <CreateApiKey
            open={openCreateKey}
            onClose={() => setOpenCreateKey(false)}
            refreshGrid={refetch}
            source="observe_step"
          />
        )}

        <InstructionCodeCopy
          text={getCodeBySection("keys")}
          language={languageTab}
          onCopy={() => {
            trackEvent(Events.apikeys);
            onSnippetCopy?.();
          }}
        />
      </Box>

      {/* Telemetry Section with its own tab control */}
      <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
        <InstructionTitle
          title="Setup Telemetry"
          description="Register your application to send traces to this project. The code should be added BEFORE any code execution."
        />

        {/* Separate tab selector for telemetry */}
        <Box sx={{ mb: 1.5 }}>
          <SegmentedTabs
            value={languageTab}
            onChange={(e, value) => setLanguageTab(value)}
          >
            {tabOptions.map((tab) => (
              <Tab
                key={`telemetry-${tab.value}`}
                label={tab.label}
                value={tab.value}
                disabled={tab.disabled}
              />
            ))}
          </SegmentedTabs>
        </Box>

        <InstructionCodeCopy
          text={getCodeBySection("project_add_code")}
          language={languageTab}
          // onCopy={() => trackEvent(Events.setupTelemetryCopied)}
        />
      </Box>

      {/* Instruments Section */}
      <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
        <InstructionTitle
          title="Setup Instrumentation"
          description="Add tracing instrumentation to give you observability into your application."
        />

        <ObserveInstruments
          data={keysData?.instruments}
          isLoading={isLoading}
          isSuccess={isSuccess}
          error={error}
          languageTab={languageTab}
          onLanguageChange={setLanguageTab}
        />
      </Box>
    </Box>
  );
};

NewObserve.propTypes = {
  showPlaceholderHint: PropTypes.bool,
  showApiKeyActions: PropTypes.bool,
  onSnippetCopy: PropTypes.func,
};

export default NewObserve;
