import axios, { endpoints } from "src/utils/axios";

// The list answers 10 models unless asked for more, and looks up each row's
// volume, so a page stays small enough to answer quickly.
const PAGE_SIZE = 50;

// Every custom model, newest first, as `{results}`. AI Providers, the keys
// drawer and Get started share this read: each shows, counts and searches the
// whole list, and one cached answer serves all three.
export const customModelsQuery = {
  queryKey: ["customModals"],
  queryFn: async () => {
    const results = [];
    for (let page = 1; ; page += 1) {
      const { data } = await axios.get(
        endpoints.settings.customModal.getCustomModal,
        { params: { page, limit: PAGE_SIZE } },
      );
      results.push(...(data?.results ?? []));
      if (!data?.next) return { results };
    }
  },
};
