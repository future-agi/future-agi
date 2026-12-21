package ratelimit

import "github.com/futureagi/agentcc-gateway/internal/metrics"

const (
	metricRejectionsTotal       = "agentcc_ratelimit_rejections_total"
	metricProviderFallbackTotal = "agentcc_ratelimit_provider_fallback_total"
	metricRedisFallbackTotal    = "agentcc_ratelimit_redis_fallback_total"
	metricActiveLeases          = "agentcc_ratelimit_active_leases"
	metricLocalFallback         = "agentcc_ratelimit_local_fallback"
)

func (p *Plugin) metricsRegistry() *metrics.Registry {
	p.mu.RLock()
	reg := p.metrics
	p.mu.RUnlock()
	return reg
}

func (p *Plugin) recordRejection(scopeKind, dimension string) {
	reg := p.metricsRegistry()
	if reg == nil {
		return
	}
	if scopeKind == "" {
		scopeKind = "unknown"
	}
	if dimension == "" {
		dimension = "rpm"
	}
	reg.CounterInc(
		metricRejectionsTotal,
		"Total requests rejected by gateway rate limits",
		map[string]string{"scope": scopeKind, "dimension": dimension},
	)
}

// RecordProviderFallback records a provider capacity rejection that triggered
// routing failover to another candidate provider. Tenant-chosen BYOK provider
// IDs are collapsed to "org_provider" to bound Prometheus label cardinality.
func (p *Plugin) RecordProviderFallback(providerID, dimension string, orgOwned bool) {
	reg := p.metricsRegistry()
	if reg == nil {
		return
	}
	providerLabel := providerID
	if orgOwned {
		providerLabel = "org_provider"
	} else if providerLabel == "" {
		providerLabel = "unknown"
	}
	if dimension == "" {
		dimension = "rpm"
	}
	reg.CounterInc(
		metricProviderFallbackTotal,
		"Total provider capacity hits that triggered failover to another candidate",
		map[string]string{"provider": providerLabel, "dimension": dimension},
	)
}

func (p *Plugin) recordRedisFallback(operation string) {
	if !p.IsDistributed() {
		return
	}
	reg := p.metricsRegistry()
	if reg == nil {
		return
	}
	reg.CounterInc(
		metricRedisFallbackTotal,
		"Total rate-limit operations that fell back from Redis to the local limiter",
		map[string]string{"operation": operation},
	)
}

func (p *Plugin) collectMetrics() []metrics.Family {
	localVal := 0.0
	if !p.isRedisHealthy() {
		localVal = 1.0
	}
	leases := float64(p.activeLeases.Load())
	if leases < 0 {
		leases = 0
	}
	return []metrics.Family{
		{
			Name:    metricActiveLeases,
			Help:    "Current in-flight concurrency rate-limit leases held by this gateway pod",
			Type:    "gauge",
			Samples: []metrics.Sample{{Value: leases}},
		},
		{
			Name:    metricLocalFallback,
			Help:    "1 when rate limiting is running on the local in-memory limiter (no Redis or Redis circuit open), 0 when Redis is healthy",
			Type:    "gauge",
			Samples: []metrics.Sample{{Value: localVal}},
		},
	}
}
