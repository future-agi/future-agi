// What the gateway caches (config.example.yaml, "The response cache boundary"),
// said wherever the cache is turned on or measured.
export const CACHE_SCOPE =
  "Only answers that are not streamed are cached. Streamed answers, embeddings and the Responses API always call the model.";
