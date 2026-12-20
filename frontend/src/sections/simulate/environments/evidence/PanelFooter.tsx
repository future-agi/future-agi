import type { ReactNode } from "react";
import { createPortal } from "react-dom";

// A source panel's one primary action, in the Add scenarios drawer's pinned
// footer beside Cancel. The slot is null until the drawer has mounted it.
export default function PanelFooter({
  slot,
  children,
}: {
  slot: HTMLElement | null;
  children: ReactNode;
}) {
  return slot ? createPortal(children, slot) : null;
}
