import type {
  ComponentProps,
  ComponentType,
  ReactNode,
  RefObject,
} from "react";

import ChatSplitPaneJs from "../../components/ChatSplitPane";
import WorkspacePanelsJs from "../WorkspacePanels";
import type { TabWaits, WorkspaceChat } from "./workspaceShell.types";

// JS components that two of these files render. Their `= null` defaults read as the type `null` from TypeScript.

/** What the split pane hands the chat it draws. */
export interface ChatPaneControls {
  collapse: () => void;
  open: boolean;
  collapseRef: RefObject<HTMLButtonElement>;
}

export const ChatSplitPane = ChatSplitPaneJs as unknown as ComponentType<
  Omit<ComponentProps<typeof ChatSplitPaneJs>, "chat" | "openKey"> & {
    chat: (controls: ChatPaneControls) => ReactNode;
    openKey?: string | null;
  }
>;

type PanelsProps = ComponentProps<typeof WorkspacePanelsJs>;

export const WorkspacePanels = WorkspacePanelsJs as unknown as ComponentType<
  Pick<PanelsProps, "env" | "envState" | "tab" | "onTabChange"> &
    Partial<Omit<PanelsProps, "runPlan" | "contractChat" | "tabWaits">> & {
      runPlan?: { keys?: string[]; exclude?: string[] } | null;
      contractChat?: {
        send: WorkspaceChat["send"];
        busy: boolean;
        live: boolean;
      } | null;
      tabWaits?: TabWaits;
    }
>;
