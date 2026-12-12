// Keep a query per cache key without scheduling every historical read at
// once. A reader belongs to one mounted list and shares slots across retries.
// Hand the slot directly to the next waiter to avoid races with new reads.
export function boundedReader(fetchItem, limit = 4) {
  let active = 0;
  const waiting = [];
  return async (id, signal) => {
    if (active === limit) await new Promise((resolve) => waiting.push(resolve));
    else active += 1;
    try {
      if (signal?.aborted) return null;
      return await fetchItem(id, signal);
    } finally {
      const next = waiting.shift();
      if (next) next();
      else active -= 1;
    }
  };
}
