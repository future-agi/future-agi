import { useCallback, useEffect, useState } from "react";
import { apiPath } from "src/api/contracts/api-surface";
import axios from "src/utils/axios";

export default function useAccountPools() {
  const [accounts, setAccounts] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const fetchAccounts = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const { data } = await axios.get(apiPath("/agentcc/account-pools/"));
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
    const { data } = await axios.post(apiPath("/agentcc/account-pools/oauth/start/"), {
      provider,
      label,
      scope,
      redirect_uri: redirectUri || `${window.location.origin}/dashboard/gateway/accounts`,
    });
    return data;
  }, []);

  const togglePaused = useCallback(
    async (accountId, paused) => {
      await axios.patch(
        apiPath("/agentcc/account-pools/{account_id}/", { account_id: accountId }),
        { paused },
      );
      await fetchAccounts();
    },
    [fetchAccounts],
  );

  const refreshOAuth = useCallback(
    async (accountId) => {
      await axios.post(
        apiPath("/agentcc/account-pools/{account_id}/oauth/refresh/", { account_id: accountId }),
      );
      await fetchAccounts();
    },
    [fetchAccounts],
  );

  const updateAccount = useCallback(
    async (accountId, patch) => {
      await axios.patch(
        apiPath("/agentcc/account-pools/{account_id}/", { account_id: accountId }),
        patch,
      );
      await fetchAccounts();
    },
    [fetchAccounts],
  );

  const saveOAuthClient = useCallback(async (config) => {
    const { data } = await axios.put(apiPath("/agentcc/account-pools/oauth/client-config/"), config);
    return data;
  }, []);

  const removeAccount = useCallback(
    async (accountId) => {
      await axios.delete(
        apiPath("/agentcc/account-pools/{account_id}/", { account_id: accountId }),
      );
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
    updateAccount,
    saveOAuthClient,
    refreshOAuth,
    removeAccount,
  };
}
