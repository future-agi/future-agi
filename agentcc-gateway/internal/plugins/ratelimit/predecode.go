package ratelimit

import (
	"context"
	"strconv"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// CheckPreDecodeRPM performs a non-consuming check of body-independent RPM/RPS
// counters for key before the HTTP request body is decoded. When a counter is
// already at or above its configured limit, it returns the same 429 APIError
// that ProcessRequest would return; otherwise it returns nil so the normal
// pipeline executes and accounts for the request atomically.
func (p *Plugin) CheckPreDecodeRPM(ctx context.Context, key *auth.APIKey) *models.APIError {
	if p == nil || !p.cfg.Enabled || key == nil {
		return nil
	}

	orgID := key.Metadata["org_id"]
	orgRL := p.resolvePreDecodeOrgConfig(key.Metadata, orgID)

	keyID := key.ID
	realKeyID := keyID
	keyOwnRPM, keyOwnTPM, onlyTighten := key.RateLimitRPM, key.RateLimitTPM, key.LimitsOnlyTighten()
	if p.keyStore != nil && keyID != "" {
		keyOwnRPM, keyOwnTPM, onlyTighten = p.keyStore.OwnLimits(keyID)
	}
	keyNames := preDecodeKeyNames(key)
	if onlyTighten && (keyOwnRPM > 0 || keyOwnTPM > 0) {
		everyRPM, everyTPM := preDecodeLimitsOfEveryKey(key.Metadata, orgRL, p.cfg.GlobalRPM, keyNames...)
		keyOwnRPM, keyOwnTPM = unlessLooser(keyOwnRPM, everyRPM), unlessLooser(keyOwnTPM, everyTPM)
	}
	if keyID == "" {
		keyID = "global"
	}

	var (
		reader  redisstate.UsageReader
		queries []redisstate.CounterQuery
		limits  []int64
		metas   []checkMeta
	)
	add := func(counterKey string, limit, windowSec int64, meta checkMeta) {
		if limit <= 0 {
			return
		}
		queries = append(queries, redisstate.CounterQuery{
			Key:           counterKey,
			WindowSeconds: windowSec,
		})
		limits = append(limits, limit)
		metas = append(metas, meta)
	}

	switch {
	case orgRL != nil && orgID != "":
		r, ok := p.multi.(redisstate.UsageReader)
		if !ok {
			return nil
		}
		reader = r
		orgBucket := orgRL.EffectiveOrgBucket()
		add(redisstate.OrgScopeKey(orgID, "rpm"), int64(orgBucket.RPM), redisstate.RPMWindowSeconds,
			checkMeta{name: limitOrgRPM, scopeKind: tenant.RateLimitScopeOrg, scopeHeader: "org", dimension: dimRPM})
		add(redisstate.OrgScopeKey(orgID, "rps"), int64(orgBucket.RPS), redisstate.RPSWindowSeconds,
			checkMeta{name: limitOrgRPS, scopeKind: tenant.RateLimitScopeOrg, scopeHeader: "org", dimension: dimRPS})

		var keyBucket tenant.RateLimitBucket
		if realKeyID != "" {
			keyBucket = orgRL.ResolveBucket(tenant.RateLimitScopeKey, keyNames...)
		}
		effKeyRPM := int64(keyOwnRPM)
		effKeyRPMName := limitKeyOwn
		if effKeyRPM == 0 && keyBucket.RPM > 0 {
			effKeyRPM, effKeyRPMName = int64(keyBucket.RPM), limitPerKeyRPM
		}
		if effKeyRPM == 0 && p.cfg.GlobalRPM > 0 {
			effKeyRPM, effKeyRPMName = int64(p.cfg.GlobalRPM), limitNodeRPM
		}
		keyScopeHeader := "key:" + keyID
		counterKeyID := realKeyID
		if counterKeyID == "" {
			counterKeyID = keyID
		}
		if realKeyID != "" && len(orgRL.Keys) > 0 {
			for _, candidate := range keyNames {
				if _, ok := orgRL.Keys[candidate]; ok {
					counterKeyID = candidate
					break
				}
			}
		}
		add(redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeKey, counterKeyID, "rpm"), effKeyRPM, redisstate.RPMWindowSeconds,
			checkMeta{name: effKeyRPMName, scopeKind: tenant.RateLimitScopeKey, scopeHeader: keyScopeHeader, dimension: dimRPM})
		if realKeyID != "" {
			add(redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeKey, counterKeyID, "rps"), int64(keyBucket.RPS), redisstate.RPSWindowSeconds,
				checkMeta{name: limitKeyRPS, scopeKind: tenant.RateLimitScopeKey, scopeHeader: keyScopeHeader, dimension: dimRPS})
		}

	case p.unifiedKeyTPM && keyOwnTPM > 0:
		r, ok := p.multi.(redisstate.UsageReader)
		if !ok {
			return nil
		}
		reader = r
		rpm, source := resolveSimpleKeyRPM(key.Metadata, keyOwnRPM, p.cfg.GlobalRPM)
		rpmKey := requestWindowKey(keyID)
		if orgID != "" {
			rpmKey = redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeKey, keyID, "rpm")
		}
		add(rpmKey, int64(rpm), redisstate.RPMWindowSeconds,
			checkMeta{name: source, scopeKind: tenant.RateLimitScopeKey, scopeHeader: "key:" + keyID, dimension: dimRPM})

	default:
		r, ok := p.limiter.(redisstate.UsageReader)
		if !ok {
			return nil
		}
		reader = r
		rpm, source := resolveSimpleKeyRPM(key.Metadata, keyOwnRPM, p.cfg.GlobalRPM)
		add(keyID, int64(rpm), redisstate.RPMWindowSeconds,
			checkMeta{name: source, scopeKind: tenant.RateLimitScopeKey, scopeHeader: "key:" + keyID, dimension: dimRPM})
	}

	if len(queries) == 0 {
		return nil
	}

	var (
		counts []int64
		resets []int
		err    error
	)
	if rr, ok := reader.(redisstate.CounterResetReader); ok {
		counts, resets, err = rr.ReadCountersWithReset(ctx, queries, limits)
	} else {
		counts, err = reader.ReadCounters(ctx, queries)
	}
	if err != nil || len(counts) != len(queries) {
		return nil
	}

	nowSec := time.Now().Unix()
	for i, count := range counts {
		if count < limits[i] {
			continue
		}
		var resetSeconds int
		if i < len(resets) && resets[i] > 0 {
			resetSeconds = resets[i]
		} else {
			w := queries[i].WindowSeconds
			if w <= 0 {
				w = redisstate.RPMWindowSeconds
			}
			resetSeconds = int(w - (nowSec % w))
		}
		if resetSeconds < 1 {
			resetSeconds = 1
		}
		p.recordRejection(metas[i].scopeKind, metas[i].dimension)
		return rateLimitExceeded(metas[i].name, metas[i].scopeHeader, metas[i].dimension, limits[i], 0, resetSeconds)
	}
	return nil
}

func (p *Plugin) resolvePreDecodeOrgConfig(meta map[string]string, orgID string) *tenant.RateLimitConfig {
	if orgID == "" {
		return nil
	}
	p.mu.RLock()
	store := p.tenantStore
	p.mu.RUnlock()
	if store != nil {
		if orgCfg := store.Get(orgID); orgCfg != nil {
			if orgCfg.RateLimiting != nil && orgCfg.RateLimiting.Enabled && orgCfg.RateLimiting.HasAnyLimits() {
				return orgCfg.RateLimiting
			}
			return nil
		}
	}
	orgRPM := parsePositiveMetaInt(meta, metaOrgRPM)
	perKeyRPM := parsePositiveMetaInt(meta, metaPerKeyRPM)
	if orgRPM <= 0 && perKeyRPM <= 0 {
		return nil
	}
	return &tenant.RateLimitConfig{
		Enabled:   true,
		GlobalRPM: orgRPM,
		PerKeyRPM: perKeyRPM,
	}
}

func resolveSimpleKeyRPM(meta map[string]string, keyOwnRPM, globalRPM int) (int, limitName) {
	if keyOwnRPM > 0 {
		return keyOwnRPM, limitKeyOwn
	}
	if n := parsePositiveMetaInt(meta, metaPerKeyRPM); n > 0 {
		return n, limitPerKeyRPM
	}
	return globalRPM, limitNodeRPM
}

func preDecodeLimitsOfEveryKey(meta map[string]string, orgRL *tenant.RateLimitConfig, nodeRPM int, names ...string) (rpm, tpm int) {
	if orgRL == nil {
		if n := parsePositiveMetaInt(meta, metaPerKeyRPM); n > 0 {
			return n, 0
		}
	}
	return limitsOfEveryKey(orgRL, nodeRPM, names...)
}

func preDecodeKeyNames(key *auth.APIKey) []string {
	names := make([]string, 0, 3)
	for _, n := range []string{key.ID, key.Name, key.KeyPrefix} {
		if n != "" {
			names = append(names, n)
		}
	}
	return names
}

func parsePositiveMetaInt(meta map[string]string, k string) int {
	if meta == nil {
		return 0
	}
	v := meta[k]
	if v == "" {
		return 0
	}
	n, err := strconv.Atoi(v)
	if err != nil || n <= 0 {
		return 0
	}
	return n
}
