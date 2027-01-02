import React, { Suspense, useMemo, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Helmet } from "react-helmet-async";
import { Outlet, useLocation, useMatch, useNavigate } from "react-router-dom";
import { Box, IconButton, Tab } from "@mui/material";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";
import { CustomTabs } from "src/components/tabs/tabs";
import {
  CAPABILITIES_QUERY_KEY,
  CAPABILITY,
  useFeatureAllowed,
} from "src/hooks/useCapabilities";
import ReturnToTopicBanner from "src/sections/simulate/environments/workspace/ReturnToTopicBanner";
import { CONNECTING_AGENT } from "src/sections/simulate/environments/workspace/returnToTopic";
import { CONNECTED_AGENTS_PATH } from "../../agentsTabs";
import AgentDetailHeader, {
  AgentDetailHeaderSkeleton,
} from "./AgentDetailHeader";
import AgentReadingState from "./AgentReadingState";
import AgentVersionSelect from "src/sections/common/agents/AgentVersionSelect";
import { DETAIL_TABS, agentDetailPath } from "./agentDetailTabs";
import useAgentRoute from "./useAgentRoute";
import ContentSkeleton from "src/components/content-skeleton";

const errorText = (error) =>
  error?.message || error?.detail || "The request failed. Try again.";

/**
 * A connected agent: header and tabs. Each tab is its own route rendered into
 * the Outlet. Every agent gets Versions and Environments — there's no field
 * yet that tells an environment-built agent from an older one — and each tab
 * shows what its API returns.
 */
export default function AgentDetailLayout() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { search } = useLocation();
  const tabSearch = useMemo(() => {
    const v = new URLSearchParams(search).get("v");
    return v ? `?v=${encodeURIComponent(v)}` : "";
  }, [search]);
  const { agentId, agent, query, versionId, selectVersion } = useAgentRoute();
  const { allowed: epochsAllowed } = useFeatureAllowed(CAPABILITY.FIX_MY_AGENT);
  const visibleTabs = useMemo(
    () =>
      DETAIL_TABS.filter(
        (t) =>
          !t.feature ||
          (t.feature === CAPABILITY.FIX_MY_AGENT && epochsAllowed),
      ),
    [epochsAllowed],
  );
  const match = useMatch(`${CONNECTED_AGENTS_PATH}/:agentId/:tab/*`);
  const tab = match?.params.tab;

  // Outlives a change of tab, and no longer: it holds values typed on Values.
  const valuesDraft = useState(null);
  const tabContext = useMemo(() => ({ valuesDraft }), [valuesDraft]);

  const back = () => navigate(CONNECTED_AGENTS_PATH);

  // A failed background refetch keeps the loaded page; only a first load
  // that fails shows the error.
  if (query.isError && !agent) {
    return (
      <Box sx={{ p: 2 }}>
        <IconButton size="small" onClick={back} aria-label="Back">
          <Iconify icon="solar:alt-arrow-left-linear" width={18} />
        </IconButton>
        <ErrorState
          title="Couldn't load this agent"
          detail={errorText(query.error)}
          onRetry={() => {
            query.refetch();
            queryClient.invalidateQueries({ queryKey: CAPABILITIES_QUERY_KEY });
          }}
          sx={{ height: "auto", py: 8 }}
        />
      </Box>
    );
  }

  // Counts arrive with the agent; until then the tabs show their names.
  const tabLabel = (t) => {
    if (!agent) return t.label;
    if (t.id === "versions") return `Versions ${agent.versionCount}`;
    if (t.id === "environments")
      return `Environments ${agent.environmentCount}`;
    return t.label;
  };

  return (
    <>
      <Helmet>
        <title>{agent ? `${agent.name} · Agents` : "Agents"}</title>
      </Helmet>
      <Box
        sx={{
          px: 2,
          pt: 2,
          height: "100%",
          overflow: "auto",
          display: "flex",
          flexDirection: "column",
        }}
      >
        <ReturnToTopicBanner
          environmentId={CONNECTING_AGENT}
          linkedProjectId={agent ? agent.observeProject?.id ?? null : undefined}
        />
        {agent ? (
          <AgentDetailHeader
            agent={agent}
            onBack={back}
            action={
              versionId ? (
                <AgentVersionSelect
                  agentId={agentId}
                  value={versionId}
                  onChange={selectVersion}
                />
              ) : null
            }
          />
        ) : (
          <AgentDetailHeaderSkeleton onBack={back} />
        )}
        {agent && <AgentReadingState agent={agent} />}
        <Box
          sx={{
            borderBottom: "1px solid",
            borderColor: "divider",
            mb: 2,
            flexShrink: 0,
          }}
        >
          <CustomTabs
            sx={{ boxShadow: "none" }}
            value={visibleTabs.some((t) => t.id === tab) ? tab : false}
            onChange={(_, v) =>
              navigate(`${agentDetailPath(agentId, v)}${tabSearch}`)
            }
            variant="scrollable"
            scrollButtons={false}
          >
            {visibleTabs.map((t) => (
              <Tab key={t.id} value={t.id} label={tabLabel(t)} disableRipple />
            ))}
            {/* {COMING_SOON_TABS.map((label) => (
              <Tab
                key={label}
                value={label}
                disabled
                disableRipple
                label={
                  <Stack direction="row" alignItems="center" spacing={0.75}>
                    <span>{label}</span>
                    <ComingSoonChip />
                  </Stack>
                }
              />
            ))} */}
          </CustomTabs>
        </Box>
        <Suspense
          fallback={
            <Box sx={{ display: "flex", justifyContent: "center", p: 4 }}>
              <ContentSkeleton variant="panel" />
            </Box>
          }
        >
          {/* The tab gets the height left below the tabs; taller content
              still scrolls the page. The bottom gap lives on the tab itself,
              so it shows after content that overflows. */}
          <Box sx={{ flex: "1 1 0", minHeight: 0, "& > *": { pb: 2 } }}>
            <Outlet context={tabContext} />
          </Box>
        </Suspense>
      </Box>
    </>
  );
}
