import React, { useState } from "react";
import PropTypes from "prop-types";
import { Box, CircularProgress, Stack, Tab, Tabs } from "@mui/material";
import Iconify from "src/components/iconify";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import SaveAgentChangelogTab from "./SaveAgentChangelogTab";
import SaveAgentCodeTab from "./SaveAgentCodeTab";
import { VERSION_DIFF_STATE } from "../hooks/useVersionDiff";

/** Changelog and Code tabs for a version diff, with its loading, error and no-base states. */
export default function VersionDiffTabs({
  state,
  diff,
  fileName,
  onRetry,
  modifiedTitle,
}) {
  const [activeTab, setActiveTab] = useState("changelog");

  let body;
  if (state === VERSION_DIFF_STATE.LOADING) {
    body = (
      <Stack
        alignItems="center"
        justifyContent="center"
        sx={{ py: 6 }}
        data-testid="save-agent-diff-loading"
      >
        <CircularProgress size={24} />
      </Stack>
    );
  } else if (state === VERSION_DIFF_STATE.ERROR) {
    body = (
      <Box data-testid="save-agent-diff-error">
        <ErrorState
          title="Preview unavailable"
          detail="The versions could not be loaded for comparison."
          onRetry={onRetry}
        />
      </Box>
    );
  } else if (state === VERSION_DIFF_STATE.NO_BASE) {
    body = (
      <Box data-testid="save-agent-diff-no-base">
        <EmptyState
          variant="no-results"
          icon="solar:history-linear"
          title="No earlier version to compare"
          description="This version was not created from another version."
        />
      </Box>
    );
  } else if (activeTab === "changelog") {
    body = <SaveAgentChangelogTab entries={diff?.entries} />;
  } else {
    body = (
      <SaveAgentCodeTab
        fileName={fileName}
        currentJson={diff?.currentJson}
        aligned={diff?.aligned}
        totals={diff?.totals}
        perNode={diff?.perNode}
        connectionLines={diff?.connectionLines}
        hasBaseline={diff?.hasBaseline}
        modifiedTitle={modifiedTitle}
      />
    );
  }

  return (
    <Stack gap={1.5}>
      <Tabs
        value={activeTab}
        onChange={(_event, value) => setActiveTab(value)}
        textColor="primary"
        data-testid="save-agent-diff-tabs"
        sx={{ minHeight: 36, borderBottom: 1, borderColor: "divider" }}
      >
        <Tab
          value="changelog"
          label="Changelog"
          icon={<Iconify icon="solar:document-text-linear" width={16} />}
          iconPosition="start"
          data-testid="save-agent-tab-changelog"
          sx={{ minHeight: 36, textTransform: "none" }}
        />
        <Tab
          value="code"
          label="Code"
          icon={<Iconify icon="solar:code-linear" width={16} />}
          iconPosition="start"
          data-testid="save-agent-tab-code"
          sx={{ minHeight: 36, textTransform: "none" }}
        />
      </Tabs>
      <Box sx={{ minHeight: 220 }}>{body}</Box>
    </Stack>
  );
}

VersionDiffTabs.propTypes = {
  state: PropTypes.oneOf(Object.values(VERSION_DIFF_STATE)).isRequired,
  diff: PropTypes.object,
  fileName: PropTypes.string,
  onRetry: PropTypes.func,
  modifiedTitle: PropTypes.string,
};
