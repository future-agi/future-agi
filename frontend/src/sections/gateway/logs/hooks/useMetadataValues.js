import { useQuery } from "@tanstack/react-query";
import axiosInstance, { endpoints } from "src/utils/axios";

/** Filter picker options observed in recent gateway request logs. */
export default function useMetadataValues({ enabled = true } = {}) {
  return useQuery({
    queryKey: ["requestLogMetadataValues"],
    queryFn: async () => {
      const res = await axiosInstance.get(
        endpoints.gateway.requestLogMetadataValues,
      );
      return res.data?.result;
    },
    enabled,
    staleTime: 60000,
  });
}
