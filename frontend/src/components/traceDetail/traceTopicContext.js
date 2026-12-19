import { createContext } from "react";

// The topic of the trace an opener shows in the trace drawer, when it knows
// it (an Ask answer's row in the Insights hub): {name, href}, or null. The
// drawer's header shows it as a chip leading to the topic, as the session
// drawer does. Context, so the opener needn't thread it through the drawer.
export const TraceTopicContext = createContext(null);
