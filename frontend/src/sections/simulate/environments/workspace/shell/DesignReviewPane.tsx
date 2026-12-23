import { Box } from "@mui/material";

import BuilderConsole from "../../buildEnvironment/console/BuilderConsole";
import ChatSplitPane from "../../components/ChatSplitPane";
import DesignReviewStage from "../designReview/DesignReviewStage";
import type { ConsoleDraft } from "./useConsoleDraft";
import type { SourceReviewStage } from "./useSourceReviewStage";
import type { WorkspaceChat } from "./workspaceShell.types";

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
