import { FAB_GUTTER_PX } from "src/sections/common/ux/useFabGutter";

// Falcon's launcher is 40 px tall, 16 px from the viewport bottom. Leave an
// additional 8 px gap so the last chip or action can scroll past the launcher.
export const ASSISTANT_BOTTOM_CLEARANCE = `${FAB_GUTTER_PX + 8}px`;
