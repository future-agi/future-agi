import { endpoints, readQuery } from "src/utils/axios";

// GET /tracer/embedding-projection/ → {status, result}. The result is
// {status: "pending" | "ready" | "failed", stale, method, sample_size, sample_limit, points}.
export const fetchProjection = async (
  projectId,
  startDate,
  endDate,
  signal,
) => {
  const response = await readQuery(endpoints.project.embeddingProjection(), {
    params: { project_id: projectId, start_date: startDate, end_date: endDate },
    signal,
  });
  return response?.data?.result;
};
