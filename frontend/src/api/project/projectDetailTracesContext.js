import { createContext } from "react";

// When true, project-detail readers inside this subtree share the
// include_has_traces=true query entry requested by ObservePage on the tracing
// route instead of issuing a second plain GET /tracer/project/{id}/ request.
export const ProjectDetailTracesContext = createContext(false);
