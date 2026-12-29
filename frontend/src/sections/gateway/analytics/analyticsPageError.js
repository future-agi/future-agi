import { createContext } from "react";

// True while the Analytics page itself shows that Analytics could not be
// loaded: the page's one error block (with its one Try again, which also
// reloads the panel) speaks for a panel whose first load failed too.
export const AnalyticsPageErrorContext = createContext(false);

// The API's code for a range whose query took too long. Its message says to
// choose a shorter range, so it is shown instead of "try again".
export const READ_TIMEOUT_CODE = "query_timeout";
