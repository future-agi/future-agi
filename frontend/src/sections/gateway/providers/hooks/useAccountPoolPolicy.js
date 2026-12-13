import { useCallback, useEffect, useState } from "react";
import { apiPath } from "src/api/contracts/api-surface";
import axios from "src/utils/axios";

export default function useAccountPoolPolicy() {
  const [policy, setPolicy] = useState({});

  useEffect(() => {
    let active = true;
    axios
      .get(apiPath("/agentcc/account-pools/policy/"))
      .then(({ data }) => {
        if (active) setPolicy(data || {});
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, []);

  const setCodexSharing = useCallback(async (allowed) => {
    await axios.put(apiPath("/agentcc/account-pools/policy/"), {
      allow_shared_codex_subscriptions: allowed,
    });
    setPolicy((prev) => ({ ...prev, allow_shared_codex_subscriptions: allowed }));
  }, []);

  const setStrategy = useCallback(async (strategy) => {
    await axios.put(apiPath("/agentcc/account-pools/policy/"), {
      strategy,
    });
    setPolicy((prev) => ({ ...prev, strategy }));
  }, []);

  return { policy, setCodexSharing, setStrategy };
}
