import { paths } from "src/routes/paths";

const gw = paths.dashboard.gateway;

// The budgets page used to have Dashboard, Config, Access and Audit tabs at
// /budgets/:tab. It is one page now, so an old tab URL opens the page that
// shows what the tab showed: Access opens the gateway's API keys (who may call
// the gateway, and under which model and budget limits), Audit opens the
// request logs (recent requests with each one's cost), and any other tab
// opens the budgets page.
export const BUDGETS_TAB_TARGETS = Object.freeze({
  access: gw.keys,
  audit: gw.logs,
});

export function budgetsTabTarget(tab) {
  return Object.prototype.hasOwnProperty.call(BUDGETS_TAB_TARGETS, tab)
    ? BUDGETS_TAB_TARGETS[tab]
    : gw.budgets;
}
