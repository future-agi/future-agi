import PropTypes from "prop-types";
import { useCallback, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { Box, Stack, Tab, Tabs } from "@mui/material";
import { useReadyRlAccess } from "src/api/rl-training/rlAccess";
import { RL_COPY } from "../../workspace/rl/rl.constants";
import RlTrainingGuide from "../../workspace/rl/RlTrainingGuide";
import { READY_CONNECT_PARAM } from "./ReadyAgentConnectSidebar";
import CustomizeTab from "./readyEnvironment/CustomizeTab";
import UseTab from "./readyEnvironment/UseTab";
import WorldTab from "./readyEnvironment/WorldTab";
import { isLockedBenchmark } from "./readyEnvironment/readyWorldText";

/**
 * A ready environment, opened from its card: World, Use with my agent, Customize,
 * and RL training when the ready RL access endpoint reports it trainable.
 */
export default function ReadyEnvironmentPanel({
  item,
  onBusyChange,
  onOtherWorld,
}) {
  const { world } = item;
  const readyAccess = useReadyRlAccess(world.suite?.id);
  const hasRlTraining = Boolean(
    readyAccess.data?.ready && (readyAccess.data.lock?.trainTasks ?? 0) > 0,
  );
  const [params] = useSearchParams();
  const connecting = Boolean(params.get(READY_CONNECT_PARAM));
  const [tab, setTab] = useState(
    connecting ? "start" : item.initialTab || "world",
  );
  const activeTab = connecting ? "start" : tab;
  const [busy, setBusy] = useState(false);
  // A tab stays mounted once opened, so what was typed or picked there is still
  // there on the way back.
  const [opened, setOpened] = useState(() => new Set([tab]));
  const show = (next) => {
    setTab(next);
    setOpened((prev) => (prev.has(next) ? prev : new Set(prev).add(next)));
  };
  const ids = (id) => ({ tab: `ready-tab-${id}`, panel: `ready-panel-${id}` });
  const tabProps = (id) => ({
    value: id,
    id: ids(id).tab,
    "aria-controls": ids(id).panel,
    disabled: busy || connecting,
  });
  const panel = (id, node) =>
    (opened.has(id) || activeTab === id) && (
      <Box
        role="tabpanel"
        id={ids(id).panel}
        aria-labelledby={ids(id).tab}
        hidden={activeTab !== id}
      >
        {node}
      </Box>
    );
  const busyChanged = useCallback(
    (next) => {
      setBusy(next);
      onBusyChange?.(next);
    },
    [onBusyChange],
  );
  return (
    <Stack spacing={2} sx={{ pb: 2.5 }}>
      <Tabs value={activeTab} onChange={(_, v) => show(v)}>
        <Tab label="World" {...tabProps("world")} />
        <Tab label="Use with my agent" {...tabProps("start")} />
        <Tab
          label={isLockedBenchmark(world) ? "Copy to edit" : "Customize"}
          {...tabProps("customize")}
        />
        {hasRlTraining && <Tab label={RL_COPY.title} {...tabProps("rl")} />}
      </Tabs>
      {panel(
        "world",
        <WorldTab
          world={world}
          onUse={() => show("start")}
          onCustomize={() => show("customize")}
        />,
      )}
      {panel(
        "start",
        <UseTab
          world={world}
          onBusyChange={busyChanged}
          onOtherWorld={onOtherWorld}
        />,
      )}
      {panel("customize", <CustomizeTab world={world} />)}
      {hasRlTraining &&
        panel(
          "rl",
          <RlTrainingGuide
            env={{ id: "", name: world.name }}
            access={readyAccess.data}
            ready
          />,
        )}
    </Stack>
  );
}
ReadyEnvironmentPanel.propTypes = {
  item: PropTypes.object.isRequired,
  onBusyChange: PropTypes.func,
  // Back to the ready environments, to pick another.
  onOtherWorld: PropTypes.func,
};
