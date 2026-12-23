import type { ComponentProps, ComponentType } from "react";
import { Box } from "@mui/material";

import BuilderConsole from "../../buildEnvironment/console/BuilderConsole";
import DesignReviewStageJs from "../designReview/DesignReviewStage";
import { ChatSplitPane } from "./typedComponents";
import type { ConsoleDraft } from "./useConsoleDraft";
import type { SourceReviewStage } from "./useSourceReviewStage";
import type { WorkspaceChat } from "./workspaceShell.types";

// Its `= null` defaults read as the type `null` from here.
const DesignReviewStage = DesignReviewStageJs as unknown as ComponentType<
  Omit<ComponentProps<typeof DesignReviewStageJs>, "sources" | "controller"> & {
    sources: SourceReviewStage["designReviewSources"];
    controller: SourceReviewStage["designReview"];
  }
>;

interface DesignReviewPaneProps {
  envId: string;
  chat: WorkspaceChat;
  // Null for a design without any.
  sources: SourceReviewStage["designReviewSources"];
  controller: SourceReviewStage["designReview"];
  consoleDraft: ConsoleDraft;
}

/** The design waiting for approval, beside the builder chat it holds until then. */
export default function DesignReviewPane({
  envId,
  chat,
  sources,
  controller,
  consoleDraft,
}: DesignReviewPaneProps) {
  return (
    <Box sx={{ flex: 1, minHeight: 0 }}>
      <ChatSplitPane
        chat={({ collapse, open, collapseRef }) => (
          <BuilderConsole
            turns={chat.turns}
            running={false}
            onSend={chat.send}
            onStop={chat.stop}
            canStop={false}
            frozen
            frozenReason={controller.state.chatBlockedMessage}
            initialDraft={consoleDraft.consoleDraftRef.current.value}
            onDraftChange={consoleDraft.onConsoleDraftChange}
            emptyMessage={controller.state.chatBlockedMessage}
            answerWithOptions={chat.answerWithOptions}
            onCollapse={collapse}
            collapseRef={collapseRef}
            active={open}
          />
        )}
      >
        <DesignReviewStage
          key={envId}
          envId={envId}
          sources={sources}
          controller={controller}
        />
      </ChatSplitPane>
    </Box>
  );
}
