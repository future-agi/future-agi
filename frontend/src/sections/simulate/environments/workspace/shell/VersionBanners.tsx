import type { ComponentProps, ComponentType, ReactNode } from "react";

import useSimulationAccess from "../../hooks/useSimulationAccess";
import { BUILD_STATUS } from "../../myEnvironments.constants";
import AgentMoveBanner from "../AgentMoveBanner";
import ContinueFixingBanner from "../ContinueFixingBanner";
import VersionBarJs from "../VersionBar";
import WorkspaceDraftBar from "../drafts/WorkspaceDraftBar";
import useWorkspaceTab, {
  AGENT_VERSIONS_PARAM,
} from "../helpers/useWorkspaceTab";
import type {
  WorkspaceChat,
  WorkspaceEnv,
  WorkspaceEnvState,
} from "./workspaceShell.types";

// Its `action = null` default reads as the type `null` from here.
const VersionBar = VersionBarJs as unknown as ComponentType<
  Omit<ComponentProps<typeof VersionBarJs>, "action"> & { action: ReactNode }
>;

interface VersionBannersProps {
  env: WorkspaceEnv;
  envState: WorkspaceEnvState;
  chat: WorkspaceChat;
  // A finished turn's save may still be landing.
  chatSaving?: boolean;
  locked: boolean;
  onReview: () => void;
}

/** Above the tabs: the versions in use with their unsaved changes, and what to do next about them. */
export default function VersionBanners({
  env,
  envState,
  chat,
  chatSaving,
  locked,
  onReview,
}: VersionBannersProps) {
  const { setTab } = useWorkspaceTab();
  const { canEdit } = useSimulationAccess();
  return (
    <>
      <VersionBar
        env={env}
        envState={envState}
        building={env.buildStatus === BUILD_STATUS.BUILDING}
        onHistory={(kind: string) => setTab("versions", { kind })}
        action={
          <WorkspaceDraftBar
            env={env}
            busy={Boolean(chat.running || chat.draftsBlocked || chatSaving)}
            canEdit={canEdit && !locked}
            onOpenTab={setTab}
            rebuilding={chat.rebuildHold}
            onReview={onReview}
          />
        }
      />
      <AgentMoveBanner
        env={env}
        onOpenAgentVersions={() =>
          setTab("overview", { [AGENT_VERSIONS_PARAM]: "open" })
        }
      />
      <ContinueFixingBanner ready={env.buildStatus === BUILD_STATUS.READY} />
    </>
  );
}
