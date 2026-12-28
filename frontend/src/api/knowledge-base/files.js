import { useMutation, useQuery } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { endpoints } from "src/utils/axios";

/** Fetch a fresh authenticated attachment without caching file contents. */
export const useDownloadKnowledgeBaseFile = () =>
  useMutation({
    mutationFn: async ({ kbId, fileId }) => {
      const response = await axios.get(endpoints.knowledge.downloadFile(kbId), {
        params: { file_id: fileId },
        responseType: "blob",
      });
      return response.data;
    },
    retry: false,
    meta: { errorHandled: true },
  });

// The knowledge base list every picker reads. It comes from the picker route,
// which returns every knowledge base of the organization as {id, name}, with
// no pages, and accepts search and status (true keeps only the knowledge bases
// that finished indexing, "indexed" every one with at least one indexed file,
// the rule for synthetic data). The table route (endpoints.knowledge.list)
// returns 10 rows unless asked for more and refuses status with a 400, so a
// picker reading it showed only the 10 newest, or nothing at all.
export const useKnowledgeBaseList = (search_text, options, newPayload = {}) => {
  const payload = {};
  const queryKey = ["knowledge-base"];

  if (search_text?.length) {
    payload.search = search_text;
    queryKey.push(search_text);
  }

  const addToPayloadAndKey = (key, value) => {
    if (value !== undefined && value !== null) {
      payload[key] = value;
      queryKey.push(key, value);
    }
  };

  Object.entries(newPayload).forEach(([key, value]) => {
    addToPayloadAndKey(key, value);
  });

  return useQuery({
    queryKey,
    queryFn: () =>
      axios.get(endpoints.knowledge.pickerList, {
        params: {
          ...payload,
        },
      }),
    select: (d) => d?.data?.result?.table_data,
    staleTime: 1 * 60 * 1000, // 1 min stale time
    ...options,
  });
};

export const useKnowledgeBaseDropdownList = (search_text, options) => {
  const params = {};
  const queryKey = ["knowledge-base", "dropdown"];

  if (search_text?.length) {
    params.search = search_text;
    queryKey.push(search_text);
  }

  return useQuery({
    queryKey,
    queryFn: () =>
      axios.get(endpoints.knowledge.dropdownList, {
        params,
      }),
    select: (d) => d?.data?.result?.table_data,
    staleTime: 1 * 60 * 1000,
    ...options,
  });
};
