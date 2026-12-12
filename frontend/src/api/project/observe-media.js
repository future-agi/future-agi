// Signed URL for media offloaded at ingest (tracer.ObserveMedia).
// GET /tracer/observe-media/<id>/url/ -> {status, result: {url, mime_type, size_bytes, expires_in}}
import { useQuery } from "@tanstack/react-query";
import { apiPath } from "src/api/contracts/api-surface";
import axios from "src/utils/axios";

export const observeMediaUrl = (mediaId) =>
  apiPath("/tracer/observe-media/{media_id}/url/", { media_id: mediaId });

// A signed URL is read again at 80% of its life (never sooner than 1 s), so a
// drawer left open never shows an expired link. A URL with no known life is
// read again every minute.
export const refetchAfterMs = (result) => {
  const life = Number(result?.expires_in);
  if (!Number.isFinite(life) || life <= 0) return 60 * 1000;
  return Math.max(life * 800, 1000);
};

/** The signed URL result for a media id; refetched before the URL expires. */
export function useObserveMediaUrl(mediaId, { enabled = true } = {}) {
  return useQuery({
    queryKey: ["observe-media", "url", mediaId],
    queryFn: () =>
      axios.get(observeMediaUrl(mediaId)).then((res) => res?.data?.result),
    enabled: Boolean(mediaId) && enabled,
    staleTime: 0,
    refetchInterval: (query) => refetchAfterMs(query.state.data),
    retry: false,
  });
}
