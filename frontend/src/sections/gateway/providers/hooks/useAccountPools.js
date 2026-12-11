import { useCallback, useEffect, useState } from "react";
import axios from "src/utils/axios";

const BASE = "/agentcc/account-pools";

export default function useAccountPools() {
  const [accounts, setAccounts] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const fetchAccounts = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const { data } = await axios.get(BASE);
      setAccounts(Array.isArray(data?.accounts) ? data.accounts : []);
    } catch (err) {
      setError(err?.error?.message || err?.message || "Failed to load connected accounts.");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchAccounts();
  }, [fetchAccounts]);

  const startOAuth = useCallback(async ({ provider, label, scope = "personal", redirectUri }) => {
    const { data } = await axios.post(`${BASE}/oauth/start`, {
      provider,
      label,
      scope,
      redirect_uri: redirectUri || `${window.location.origin}/dashboard/gateway/accounts`,
    });
    return data;
  }, []);

  const togglePaused = useCallback(
    async (accountId, paused) => {
      await axios.patch(`${BASE}/${encodeURIComponent(accountId)}`, { paused });
      await fetchAccounts();
    },
    [fetchAccounts],
  );

  const refreshOAuth = useCallback(
    async (accountId) => {
      await axios.post(`${BASE}/${encodeURIComponent(accountId)}/oauth/refresh`);
      await fetchAccounts();
    },
    [fetchAccounts],
  );

  const removeAccount = useCallback(
    async (accountId) => {
      await axios.delete(`${BASE}/${encodeURIComponent(accountId)}`);
      await fetchAccounts();
    },
    [fetchAccounts],
  );

  return {
    accounts,
    loading,
    error,
    refetch: fetchAccounts,
    startOAuth,
    togglePaused,
    refreshOAuth,
    removeAccount,
  };
}
