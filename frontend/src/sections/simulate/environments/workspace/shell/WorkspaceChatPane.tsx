import type { ComponentProps, ComponentType, ReactNode } from "react";
import { Alert } from "@mui/material";

import BuilderConsoleJs from "../../buildEnvironment/console/BuilderConsole";
import { CONSOLE_COPY } from "../../buildEnvironment/build.constants";
import { HELD_FOR_CHECK_STAGE } from "../buildSteps";
import SourceBuilderConsoleJs from "../sources/SourceBuilderConsole";
import type useFixInChat from "../run/readiness/useFixInChat";
import { BUILD_QUESTION_COPY } from "../workspace.constants";
import { ChatSplitPane } from "./typedComponents";
import type { ConsoleDraft } from "./useConsoleDraft";
import type { WorkspaceChat } from "./workspaceShell.types";

// One type for both consoles, so either can be drawn; only the one with sources reads `envId`.
type ConsoleProps = Partial<ComponentProps<typeof BuilderConsoleJs>> & {
  envId?: string;
};
const BuilderConsole =
  BuilderConsoleJs as unknown as ComponentType<ConsoleProps>;
const SourceBuilderConsole =
  SourceBuilderConsoleJs as unknown as ComponentType<ConsoleProps>;

interface WorkspaceChatPaneProps {
  envId: string;
  chat: WorkspaceChat;
  // The chat's turns with a running fix's lines among them.
  fixChat: ReturnType<typeof useFixInChat>;
  // Goes up each time a stopped build asks to be answered; opens a collapsed chat.
  answerOpenCount: number;
  canAttachSources: boolean;
  envLive: boolean;
  // A design build, which takes messages while it builds.
  steeredBuild: boolean;
  // What the frozen chat says while the build is stopped, reading or adding sources; null for an ordinary build.
  frozenCopy: string | null;
  buildStage?: string;
  consoleDraft: ConsoleDraft;
  children: ReactNode;
}

/**
 * The builder chat beside the tabs. A build that isn't steered from its chat
 * freezes it until the environment is live.
 */
export default function WorkspaceChatPane({
  envId,
  chat,
  fixChat,
  answerOpenCount,
  canAttachSources,
  envLive,
  steeredBuild,
  frozenCopy,
  buildStage,
  consoleDraft,
  children,
}: WorkspaceChatPaneProps) {
  const WorkspaceConsole = canAttachSources
    ? SourceBuilderConsole
    : BuilderConsole;
  const frozenByBuild = !envLive && !steeredBuild;
  return (
    <ChatSplitPane
      busy={chat.running || chat.inFlight || chat.waiting || chat.nudgePending}
      openKey={
        fixChat.activeId ||
        (answerOpenCount ? `answer-${answerOpenCount}` : null)
      }
      chat={({ collapse, open, collapseRef }) => (
        <WorkspaceConsole
          key={envId}
          {...(canAttachSources ? { envId } : {})}
          turns={fixChat.turns}
          running={chat.running}
          onSend={chat.send}
          onStop={chat.stop}
          canStop={chat.canStop}
          working={chat.working}
          stopping={chat.stopping}
          // A design build is steered from its chat while it builds.
          frozen={frozenByBuild || chat.frozen}
          frozenReason={
            frozenByBuild
              ? frozenCopy || BUILD_QUESTION_COPY.composerBuildFrozen
              : chat.frozenReason
          }
          preComposer={
            chat.buildInProgressNotice && !envLive ? (
              <Alert severity="info" data-testid="build-in-progress-notice">
                {chat.buildInProgressNotice}
              </Alert>
            ) : undefined
          }
          unavailable={chat.unavailable}
          initialDraft={consoleDraft.consoleDraftRef.current.value}
          onDraftChange={consoleDraft.onConsoleDraftChange}
          emptyMessage={
            frozenByBuild
              ? frozenCopy ||
                (buildStage === HELD_FOR_CHECK_STAGE
                  ? CONSOLE_COPY.emptyHeld
                  : CONSOLE_COPY.emptyBuilding)
              : undefined
          }
          answerWithOptions={chat.answerWithOptions}
          onCollapse={collapse}
          collapseRef={collapseRef}
          active={open}
        />
      )}
    >
      {children}
    </ChatSplitPane>
  );
}
