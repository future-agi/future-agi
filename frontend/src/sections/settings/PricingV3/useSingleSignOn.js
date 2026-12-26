import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

/** Whether a provider is on. Null when that cannot be read, undefined until then. */
export default function useSingleSignOn() {
  const { data, isPending } = useQuery({
    queryKey: ["single-sign-on-providers"],
    queryFn: () => axios.get(endpoints.auth.ssoProviders),
    retry: false,
    meta: { errorHandled: true },
  });
  if (isPending) return undefined;
  const providers = data?.data?.result?.results;
  return providers ? providers.some((one) => one.is_enabled) : null;
}
