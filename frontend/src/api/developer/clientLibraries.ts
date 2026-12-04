import { useQuery } from "@tanstack/react-query";

import axios, { endpoints } from "src/utils/axios";
import type {
  ClientLibrariesResponseApi,
  ClientLibraryItemApi,
  ClientMigrationRowApi,
  ClientNoticeApi,
  ClientRegistryEntryApi,
  ClientReplacementApi,
} from "src/generated/api-contracts/api.schemas";

export type ClientLibrariesResponse = ClientLibrariesResponseApi;
export type ClientLibraryItem = ClientLibraryItemApi;
export type ClientNotice = ClientNoticeApi;
export type ClientRegistryEntry = ClientRegistryEntryApi;
export type ClientMigrationRow = ClientMigrationRowApi;
export type ClientReplacement = ClientReplacementApi;

export const CLIENT_LIBRARIES_QUERY_KEY = "developer-client-libraries";

export function useClientLibraries(enabled = true) {
  return useQuery<ClientLibrariesResponse>({
    queryKey: [CLIENT_LIBRARIES_QUERY_KEY],
    enabled,
    queryFn: async () => {
      const { data } = await axios.get<ClientLibrariesResponseApi>(
        endpoints.accounts.clients,
      );
      return data;
    },
    meta: { errorHandled: true },
  });
}
