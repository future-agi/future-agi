// The model ACL checks the requested ID, not an inferred bare-model alias.
// Unknown/malformed restrictions must not become an unrestricted request.
export const permits = (list, id) =>
  Array.isArray(list) && (!list.length || list.includes(id));

/**
 * The routes that a new key may use, with the model id to send. The gateway takes
 * a plain model name and `provider/model` for separate grants, so a key for the
 * plain name gets a request with that name, not the full id it is refused for.
 */
export function routesForKey(routes, key) {
  const model = (id) =>
    permits(key.allowedModels, id) && permits(key.requestedModels ?? [], id);
  const provider = (route) =>
    permits(key.allowedProviders, route.provider) &&
    permits(key.requestedProviders ?? [], route.provider);
  const seen = new Set();
  return routes.flatMap((route) => {
    if (provider(route) && model(route.id)) return [route];
    if (!route.model || seen.has(route.model) || !model(route.model)) return [];
    seen.add(route.model);
    // The gateway picks the provider for a plain name, so every one that serves
    // it has to be allowed.
    const serving = routes.filter((other) => other.model === route.model);
    if (!serving.every(provider)) return [];
    return [
      {
        ...route,
        id: route.model,
        provider: serving.length === 1 ? route.provider : undefined,
      },
    ];
  });
}
