import { localiseCap } from "src/utils/keymap";

// Falcon AI's key, Cmd/Ctrl+I, bound by FalconAIFab only where the deployment
// allows Falcon AI. It is not a KEYMAP entry: the ? sheet lists every global
// entry on every deployment, so it would name a key that does nothing where
// Falcon AI is not allowed.
export const FALCON_KEY_CAP = localiseCap("⌘I");
export const FALCON_ARIA_KEYSHORTCUTS = "Meta+I Control+I";
