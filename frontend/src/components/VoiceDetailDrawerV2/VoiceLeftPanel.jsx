import React, { Fragment, useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import CompactTabs from "./CompactTabs";
import { ShowComponent } from "src/components/show";
import LoadingStateComponent from "src/components/CallLogsDetailDrawer/LoadingStateComponent";
import { getLoadingStateWithRespectiveStatus } from "src/sections/test-detail/common";
import PathAnalysisView from "./PathAnalysisView";
import TranscriptView from "./TranscriptView";
import VoiceAudioBridge from "./VoiceAudioBridge";
import useVoiceAudioStore from "./voiceAudioStore";
import { hasCallRecording } from "src/sections/test-detail/TestDetailDrawer/callRecording";
import { ACTIVITY_SHAPE, ActivityGroup } from "./ActivityRow";
import { LEFT_PANEL_TAB_SHAPE } from "./constants";

const TABS = {
  TRANSCRIPT: "transcript",
  CHECKLIST: "checklist",
  GRAPH: "graph",
};

const NO_EXTRA_TABS = [];

const PATH_VIEW_MODE = {
  [TABS.CHECKLIST]: "checklist",
  [TABS.GRAPH]: "graph",
};

/**
 * Voice drawer left panel. Top-level tabs:
 *
 *   • Transcript — shows the recording waveform at the top and the
 *     transcript list below. The recording only renders in this tab so
 *     the other three path-analysis tabs get the full panel height.
 *   • Checklist / Timeline / Graph — each is a view mode of the shared
 *     `PathAnalysisView`. Lifting them to the top-level tab bar gives
 *     every view much more vertical space than the nested toggle did.
 *
 * The `VoiceAudioBridge` stays mounted across tab switches (wrapped in
 * a hidden container on non-transcript tabs) so seeking via click from
 * a path view keeps the audio player hydrated.
 */
const VoiceLeftPanel = ({
  data,
  scenarioId,
  embedded = false,
  hidePathTabs = false,
  extraTabs = NO_EXTRA_TABS,
  tab,
  onTabChange,
  errorTurns = null,
  onOpenLogLine = null,
  recordingVariant,
  // Tool calls that ran during a traced call; other hosts pass nothing.
  activity,
  onSelectActivity,
}) => {
  const isSimulate = data?.module === "simulate";
  const clearPendingSeek = useVoiceAudioStore((s) => s.clearPendingSeek);
  useEffect(() => () => clearPendingSeek(), [clearPendingSeek]);
  const [ownTab, setOwnTab] = useState(TABS.TRANSCRIPT);
  // A host that outlives this panel can hold the chosen tab itself.
  const currentTab = tab ?? ownTab;
  const setCurrentTab = onTabChange ?? setOwnTab;

  const { isCallInProgress, message: loadingMessage } =
    getLoadingStateWithRespectiveStatus(
      data?.status,
      data?.simulation_call_type,
    );

  const filteredTranscript = useMemo(() => {
    const transcript = data?.transcript;
    return transcript?.filter((item) => item.speaker_role !== "system");
  }, [data]);
  const hasTranscript = !!filteredTranscript?.length;
  const hasRecording = hasCallRecording(data);

  const callExecutionId =
    data?.call_execution_id || (data?.id !== data?.trace_id ? data?.id : null);
  // A host whose calls have no checklist/graph data yet can hide the tabs.
  const showPathTabs =
    !hidePathTabs &&
    isSimulate &&
    (!!callExecutionId || !!data?.scenario_graph?.nodes?.length);

  const tabs = useMemo(() => {
    const t = [
      {
        label: "Transcript",
        value: TABS.TRANSCRIPT,
        icon: "solar:document-text-linear",
      },
    ];
    if (showPathTabs) {
      t.push({
        label: "Checklist",
        value: TABS.CHECKLIST,
        icon: "solar:list-check-linear",
      });
      t.push({
        label: "Graph",
        value: TABS.GRAPH,
        icon: "solar:graph-linear",
      });
    }
    extraTabs.forEach(({ label, value, icon }) =>
      t.push({ label, value, icon }),
    );
    return t;
  }, [showPathTabs, extraTabs]);

  const selectedTab = tabs.some((tab) => tab.value === currentTab)
    ? currentTab
    : TABS.TRANSCRIPT;
  const isTranscriptTab = selectedTab === TABS.TRANSCRIPT;
  const activeExtraTab = extraTabs.find((tab) => tab.value === selectedTab);
  const isPathTab =
    selectedTab === TABS.CHECKLIST || selectedTab === TABS.GRAPH;

  return (
    <Stack
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        minHeight: 0,
      }}
    >
      {/* Tabs at the top — no chrome above them so all four views get
          the full panel height. Hidden in `embedded` mode (e.g. error-feed
          Overview) where the parent SectionCard already provides chrome. */}
      {!embedded && (
        <Box sx={{ px: 1.25, flexShrink: 0 }}>
          <CompactTabs
            value={selectedTab}
            onChange={(_, value) => setCurrentTab(value)}
            tabs={tabs}
          />
        </Box>
      )}

      {/* Scrollable tab content. `embedded` callers drop internal padding so
          the panel sits flush inside their own container. */}
      <Box
        sx={{
          flex: 1,
          minHeight: 0,
          overflow: "auto",
          px: embedded ? 0 : 1.25,
          pt: embedded ? 0 : 1,
          pb: embedded ? 0 : 1,
          display: "flex",
          flexDirection: "column",
        }}
      >
        <ShowComponent condition={isCallInProgress}>
          <LoadingStateComponent message={loadingMessage} />
        </ShowComponent>

        <ShowComponent condition={!isCallInProgress}>
          <>
            <ShowComponent condition={isTranscriptTab}>
              <Stack gap={1} sx={{ minHeight: 0, flex: 1 }}>
                {/* Recording lives inside the Transcript tab content so
                    it only takes space when the user is on this tab.
                    Audio state survives tab switches because
                    voiceAudioStore queues pending seeks for the next
                    mount — see store.seekTo().

                    With neither a recording nor a transcript the block
                    grows so "No recording found …" sits in the middle. */}
                <Box
                  sx={{
                    flexShrink: 0,
                    ...(hasTranscript || hasRecording || activity?.length
                      ? {}
                      : {
                          flex: 1,
                          minHeight: 0,
                          display: "flex",
                          flexDirection: "column",
                          justifyContent: "center",
                        }),
                  }}
                >
                  <ShowComponent
                    condition={
                      (hasTranscript || hasRecording || !!activity?.length) &&
                      !embedded
                    }
                  >
                    <Typography
                      sx={{
                        fontSize: 11,
                        fontWeight: 600,
                        color: "text.secondary",
                        textTransform: "none",
                        letterSpacing: 0,
                        mb: 0.5,
                      }}
                    >
                      Recording
                    </Typography>
                  </ShowComponent>
                  <VoiceAudioBridge
                    data={data}
                    recordingVariant={recordingVariant}
                  />
                </Box>
                {/* Embedded hosts say this themselves, under their own layout. */}
                <ShowComponent
                  condition={!hasTranscript && hasRecording && !embedded}
                >
                  <Typography
                    sx={{ typography: "s2", color: "text.secondary", mt: 1 }}
                  >
                    No transcript was recorded for this call.
                  </Typography>
                </ShowComponent>
                <ShowComponent condition={hasTranscript}>
                  <Box sx={{ flex: 1, minHeight: 0, display: "flex" }}>
                    <TranscriptView
                      transcript={data?.transcript}
                      hideSystemRows
                      customerName={data?.persona}
                      participants={data?.participants}
                      hasCustomer={data?.has_customer}
                      embedded={embedded}
                      errorTurns={errorTurns}
                      onOpenLogLine={onOpenLogLine}
                      activity={activity}
                      onSelectActivity={onSelectActivity}
                    />
                  </Box>
                </ShowComponent>
                {/* No transcript, but the trace still says what ran. */}
                <ShowComponent
                  condition={!filteredTranscript?.length && !!activity?.length}
                >
                  <Box sx={{ flex: 1, minHeight: 0, overflow: "auto" }}>
                    <ActivityGroup
                      items={activity}
                      onSelect={onSelectActivity}
                    />
                  </Box>
                </ShowComponent>
              </Stack>
            </ShowComponent>
            <ShowComponent condition={isPathTab && showPathTabs}>
              <PathAnalysisView
                data={data}
                scenarioId={scenarioId || data?.scenario_id}
                openedExecutionId={callExecutionId}
                testExecutionId={data?.test_execution_id}
                enabled={isPathTab}
                viewMode={PATH_VIEW_MODE[selectedTab]}
                onRequestTranscript={() => setCurrentTab(TABS.TRANSCRIPT)}
              />
            </ShowComponent>
            {/* A tab that asks to keep its state stays mounted, hidden, while another tab shows. */}
            {extraTabs.map((tab) =>
              tab.keepMounted ? (
                <Box
                  key={tab.value}
                  sx={{ display: tab === activeExtraTab ? "contents" : "none" }}
                >
                  {tab.content}
                </Box>
              ) : tab === activeExtraTab ? (
                <Fragment key={tab.value}>{tab.content}</Fragment>
              ) : null,
            )}
          </>
        </ShowComponent>
      </Box>
    </Stack>
  );
};

VoiceLeftPanel.propTypes = {
  data: PropTypes.object.isRequired,
  scenarioId: PropTypes.string,
  embedded: PropTypes.bool,
  hidePathTabs: PropTypes.bool,
  extraTabs: PropTypes.arrayOf(LEFT_PANEL_TAB_SHAPE),
  tab: PropTypes.string,
  onTabChange: PropTypes.func,
  errorTurns: PropTypes.object,
  onOpenLogLine: PropTypes.func,
  // Which player an attachment recording uses; Voice Observability keeps the
  // default one.
  recordingVariant: PropTypes.oneOf(["voice", "trace"]),
  activity: PropTypes.arrayOf(ACTIVITY_SHAPE),
  onSelectActivity: PropTypes.func,
};

export default VoiceLeftPanel;
