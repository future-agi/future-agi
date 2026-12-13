import { useCallback, useEffect, useState } from "react";
import { apiPath } from "src/api/contracts/api-surface";
import axios from "src/utils/axios";

export default function useAccountPoolAnalytics({ range = "7d", scope = "all", accountPoolId = "" } = {}) {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const fetchAnalytics = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const params = { range, scope };
      if (accountPoolId) {
        params.account_pool_id = accountPoolId;
      }
      const res = await axios.get(apiPath("/agentcc/account-pools/analytics/"), { params });
      setData(res.data || null);
    } catch (err) {
      setError(err?.error?.message || err?.message || "Failed to load account analytics.");
    } finally {
      setLoading(false);
    }
  }, [range, scope, accountPoolId]);

  useEffect(() => {
    fetchAnalytics();
  }, [fetchAnalytics]);

  return { data, loading, error, refetch: fetchAnalytics };
}
