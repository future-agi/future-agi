import { useMutation, useQuery } from "@tanstack/react-query";
import { getImageWorld, reviewImageWorld } from "./containerImageWorlds";

export const imageWorldKey = (id: string | null) =>
  ["harness-image-world", id] as const;

// Read once, for the form that continues from it: no refetch may replace what the person is reviewing.
export function useImageWorldToResume(id: string | null) {
  return useQuery({
    queryKey: imageWorldKey(id),
    queryFn: ({ signal }) => getImageWorld(id, { signal }),
    enabled: Boolean(id),
    retry: false,
    staleTime: Infinity,
    gcTime: 0,
    networkMode: "always",
    meta: { errorHandled: true },
  });
}

interface ImageWorldReview {
  id: string;
  section: string;
  approved: boolean;
  personal_data_actions?: Record<string, string>;
}

export function useReviewImageWorld() {
  return useMutation({
    mutationFn: ({
      id,
      section,
      approved,
      personal_data_actions,
    }: ImageWorldReview) =>
      reviewImageWorld(id, { section, approved, personal_data_actions }),
    networkMode: "always",
    meta: { errorHandled: true },
  });
}
