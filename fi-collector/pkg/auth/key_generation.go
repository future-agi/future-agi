package auth

import "sync"

// Fixed stripes fence validation publication without retaining tombstones for
// revoked or unknown keys. A collision can require revalidation, never allow a
// stale result. Cache keys are already SHA-256 digests.
type keyGeneration struct {
	mu    sync.Mutex
	epoch uint64
}

func stripeFor(stripes *[64]keyGeneration, key string) *keyGeneration {
	var stripe uint8
	for i := range key {
		stripe = stripe*31 + key[i]
	}
	return &stripes[stripe%uint8(len(stripes))]
}

func (c *cache) generationFor(key string) *keyGeneration {
	return stripeFor(&c.generations, key)
}

func (c *cache) apiKeyGenerationFor(apiKeyID string) *keyGeneration {
	return stripeFor(&c.apiKeyGenerations, apiKeyID)
}

func (c *cache) keyGeneration(key string) uint64 {
	g := c.generationFor(key)
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.epoch
}

func (c *cache) keyGenerations(key, apiKeyID string) (uint64, uint64) {
	ckEpoch := c.keyGeneration(key)
	if apiKeyID == "" {
		return ckEpoch, 0
	}
	ak := c.apiKeyGenerationFor(apiKeyID)
	ak.mu.Lock()
	defer ak.mu.Unlock()
	return ckEpoch, ak.epoch
}

// publishValidated and invalidation share a lock: checking the epoch and then
// publishing outside that lock would still let an old lookup resurrect a key.
// A nil result is not cached, so arbitrary invalid credentials retain no state.
func (c *cache) publishValidated(key string, result *ResolveResult, epoch uint64) bool {
	return c.publishValidatedWithKey(key, "", result, epoch, 0)
}

func (c *cache) publishValidatedWithKey(key, apiKeyID string, result *ResolveResult, ckEpoch, akEpoch uint64) bool {
	g := c.generationFor(key)
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.epoch != ckEpoch {
		return false
	}
	if apiKeyID != "" {
		ak := c.apiKeyGenerationFor(apiKeyID)
		ak.mu.Lock()
		defer ak.mu.Unlock()
		if ak.epoch != akEpoch {
			return false
		}
	}
	if result != nil {
		c.putPositiveWithAPIKeyID(key, apiKeyID, result)
	}
	return true
}

func (c *cache) invalidateKey(key string) {
	g := c.generationFor(key)
	g.mu.Lock()
	g.epoch++
	val, ok := c.m.LoadAndDelete(key)
	g.mu.Unlock()
	if ok {
		if e, valid := val.(*cacheEntry); valid {
			c.removeAPIKeyIndex(e.apiKeyID, key)
		}
	}
}

func (c *cache) invalidateByAPIKeyID(apiKeyID string) {
	if c == nil || apiKeyID == "" {
		return
	}
	ak := c.apiKeyGenerationFor(apiKeyID)
	ak.mu.Lock()
	ak.epoch++
	c.apiKeyIndexMu.Lock()
	set := c.apiKeyKeys[apiKeyID]
	var keys []string
	if len(set) > 0 {
		keys = make([]string, 0, len(set))
		for k := range set {
			keys = append(keys, k)
		}
		delete(c.apiKeyKeys, apiKeyID)
	}
	c.apiKeyIndexMu.Unlock()
	ak.mu.Unlock()

	for _, ck := range keys {
		c.invalidateKey(ck)
	}
}

// A negative warm refresh may evict only the generation it validated. A late
// negative result must not remove a replacement authenticated after a remap.
func (c *cache) invalidateGeneration(key string, epoch uint64) {
	g := c.generationFor(key)
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.epoch == epoch {
		g.epoch++
		c.m.Delete(key)
	}
}
