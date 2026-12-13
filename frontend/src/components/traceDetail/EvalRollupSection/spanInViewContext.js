import { createContext } from "react";

// The span the drawer already shows, as the Evals tab knows it. A breakdown
// row on that span leaves out View span, which would only reselect it; with
// no provider (null) every row keeps it.
export const SpanInViewContext = createContext(null);
