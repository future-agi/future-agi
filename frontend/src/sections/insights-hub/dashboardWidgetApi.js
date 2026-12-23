import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";

// E43: a Topics view added to the workspace's Dashboards › Weekly AI review,
// where it is drawn with the same Topics read.

export const WEEKLY_REVIEW = "Weekly AI review";

/** `{dashboard_id, widget_id, dashboard_name, url}` for the widget added. */
export async function addTopicsWidget({ view, projectId = null, params = {} }) {
  const response = await axios.post(
    apiPath("/tracer/topics/dashboard-widget/"),
    { view, project_id: projectId, params },
  );
  return response?.data?.result ?? null;
}
