package auth

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"strconv"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/redis/go-redis/v9"
)

const (
	allowanceCacheTTL   = 5 * time.Minute
	allowanceCacheMiss  = "-"
	storageBytesPerGiB  = 1024 * 1024 * 1024
	observeBytesPerGB   = int64(DecimalBytesPerGB)
	allowancesEnvVarKey = "FI_FREE_TIER_ALLOWANCES_JSON"
)

type dimensionEntitlementSpec struct {
	features   []string
	multiplier int64
}

// dimensionEntitlements maps collector metering dimensions to their canonical
// PlanEntitlement feature keys (synced from billing.yaml by sync_billing_config)
// and the multiplier from entitlement display units to the native counter unit
// enforced by CheckUsage / checkQuotaLua.
var dimensionEntitlements = map[string]dimensionEntitlementSpec{
	"storage": {
		features:   []string{"free_storage_gb", "free_storage"},
		multiplier: storageBytesPerGiB,
	},
	"tracing_events": {
		features:   []string{"free_tracing_events", "free_tracing_events_events"},
		multiplier: 1,
	},
	"observe_ingest_gb": {
		features:   []string{"free_observe_ingest_gb", "free_observe_ingest_gb_gb"},
		multiplier: observeBytesPerGB,
	},
}

// newOrgFeature is the usage_planentitlement feature that says whether an
// organization existed before Pricing V2 (written by the usage migration 0049 and by
// ee.cloud.billing.existing_companies). Only value_bool = false makes it a new one. Any
// other organization keeps the monthly allowances of the free plan it joined, which
// are freeTierAllowances, where the plan default is lower now.
const newOrgFeature = "existed_before_pricing_v2"

// parseQuotaAllowance parses a numeric quota limit from Redis (matching
// publish_quotas_for_org float strings like "50000.0", "-1.0", "1e+09", "0").
// Rejects empty strings, non-numbers, NaN, and Inf.
func parseQuotaAllowance(raw string) (int64, bool) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return 0, false
	}
	if iv, err := strconv.ParseInt(trimmed, 10, 64); err == nil {
		return iv, true
	}
	fv, err := strconv.ParseFloat(trimmed, 64)
	if err != nil || math.IsNaN(fv) || math.IsInf(fv, 0) {
		return 0, false
	}
	if fv > float64(math.MaxInt64) || fv < float64(math.MinInt64) {
		return 0, false
	}
	return int64(fv), true
}

func loadEnvAllowanceOverrides() map[string]int64 {
	raw := strings.TrimSpace(os.Getenv(allowancesEnvVarKey))
	if raw == "" {
		return nil
	}
	var parsed map[string]int64
	if err := json.Unmarshal([]byte(raw), &parsed); err != nil {
		return nil
	}
	return parsed
}

func isUndefinedTableError(err error) bool {
	var pgErr *pgconn.PgError
	return errors.As(err, &pgErr) && pgErr.Code == "42P01"
}

func scaleEntitlementValue(valueInt, multiplier int64) int64 {
	if valueInt < 0 {
		return -1
	}
	if valueInt == 0 || multiplier <= 1 {
		return valueInt
	}
	if valueInt > math.MaxInt64/multiplier {
		return math.MaxInt64
	}
	return valueInt * multiplier
}

func entitlementPlanCandidates(plan string) []string {
	if plan == "developer" {
		return []string{"developer", "free"}
	}
	return []string{plan}
}

func allowanceCacheKey(orgID, plan, dimension string) string {
	return fmt.Sprintf("allowance:%s:%s:%s", orgID, plan, dimension)
}

// resolveHardCapAllowance resolves the hard-cap allowance for (orgID, plan, dimension)
// in priority order:
//  1. Per-org Redis quota key quota:{org}:{dimension} (published by Cloud EE,
//     honoring explicit 0 as strict zero cap and <0 as unlimited).
//  2. Process-level static overrides (FI_FREE_TIER_ALLOWANCES_JSON / SetAllowanceOverrides).
//  3. Canonical PostgreSQL usage_planentitlement (per-org override -> plan default),
//     cached in Redis under allowance:{org}:{plan}:{dimension} for 5 minutes. A
//     lower plan default does not apply to an org from before Pricing V2.
//  4. Static freeTierAllowances fallback when no external source defines a cap.
func (m *Metering) resolveHardCapAllowance(
	ctx context.Context,
	orgID, plan, dimension string,
	overrideRaw string,
	hasOverride bool,
) (int64, bool, error) {
	if hasOverride {
		if parsed, ok := parseQuotaAllowance(overrideRaw); ok {
			return parsed, true, nil
		}
	}

	if m.allowanceOverrides != nil {
		if v, ok := m.allowanceOverrides[dimension]; ok {
			return v, true, nil
		}
	}

	if spec, hasSpec := dimensionEntitlements[dimension]; hasSpec && m.pg != nil {
		allowance, found, err := m.lookupEntitlementAllowance(ctx, orgID, plan, dimension, spec)
		if err != nil {
			return 0, false, err
		}
		if found {
			return allowance, true, nil
		}
	}

	allowance, hasAllowance := freeTierAllowances[dimension]
	return allowance, hasAllowance, nil
}

func (m *Metering) lookupEntitlementAllowance(
	ctx context.Context,
	orgID, plan, dimension string,
	spec dimensionEntitlementSpec,
) (int64, bool, error) {
	cacheKey := allowanceCacheKey(orgID, plan, dimension)

	getCtx, cancel := context.WithTimeout(ctx, redisRequestTimeout)
	cached, err := m.rdb.Get(getCtx, cacheKey).Result()
	cancel()
	if err != nil && !errors.Is(err, redis.Nil) {
		return 0, false, counterStoreErr("allowance cache read", err)
	}
	if err == nil && cached != "" {
		if cached == allowanceCacheMiss {
			return 0, false, nil
		}
		if parsed, ok := parseQuotaAllowance(cached); ok {
			return parsed, true, nil
		}
	}

	const q = `SELECT value_int,
			organization_id IS NULL AND NOT EXISTS (
				SELECT 1 FROM usage_planentitlement mark
				WHERE mark.organization_id = $3
				  AND mark.feature = $5
				  AND mark.value_bool = false
			)
		FROM usage_planentitlement
		WHERE deleted = false
		  AND value_int IS NOT NULL
		  AND feature = ANY($1)
		  AND plan = ANY($2)
		  AND (organization_id = $3 OR organization_id IS NULL)
		ORDER BY (organization_id IS NOT NULL) DESC, (plan = $4) DESC, updated_at DESC
		LIMIT 1`

	var (
		valueInt     int64
		keepsOldPlan bool
	)
	pgCtx, pgCancel := context.WithTimeout(ctx, planLookupTimeout)
	err = m.pg.QueryRow(pgCtx, q, spec.features, entitlementPlanCandidates(plan), orgID, plan, newOrgFeature).Scan(&valueInt, &keepsOldPlan)
	pgCancel()
	if err != nil {
		if isUndefinedTableError(err) {
			// Standalone/OSS or minimal test schemas without usage_planentitlement:
			// fall through to default allowances without caching.
			return 0, false, nil
		}
		if errors.Is(err, pgx.ErrNoRows) {
			setCtx, setCancel := context.WithTimeout(ctx, redisRequestTimeout)
			_ = m.rdb.SetEx(setCtx, cacheKey, allowanceCacheMiss, allowanceCacheTTL).Err()
			setCancel()
			return 0, false, nil
		}
		return 0, false, fmt.Errorf("plan entitlement lookup: %w", err)
	}

	allowance := scaleEntitlementValue(valueInt, spec.multiplier)
	if kept := freeTierAllowances[dimension]; keepsOldPlan && allowance >= 0 && allowance < kept {
		allowance = kept
	}
	setCtx, setCancel := context.WithTimeout(ctx, redisRequestTimeout)
	_ = m.rdb.SetEx(setCtx, cacheKey, strconv.FormatInt(allowance, 10), allowanceCacheTTL).Err()
	setCancel()
	return allowance, true, nil
}

// isFromBeforePricingV2 reports whether the organization existed before Pricing
// V2 according to newOrgFeature ("existed_before_pricing_v2"). Only a row with
// value_bool = false marks a newer organization (including deleted rows, matching
// lookupEntitlementAllowance); absent or true counts as pre-Pricing-V2 and keeps
// monthly allowances. The answer is cached in Redis under existing_org:{org} for
// 5 minutes. When PostgreSQL is not configured (m.pg == nil) or the entitlement
// table is absent, it defaults to true without caching.
func (m *Metering) isFromBeforePricingV2(ctx context.Context, orgID string) (bool, error) {
	cacheKey := fmt.Sprintf("existing_org:%s", orgID)

	getCtx, cancel := context.WithTimeout(ctx, redisRequestTimeout)
	cached, err := m.rdb.Get(getCtx, cacheKey).Result()
	cancel()
	if err != nil && !errors.Is(err, redis.Nil) {
		return false, counterStoreErr("existing organization cache read", err)
	}
	if cached != "" {
		return cached == "1", nil
	}

	if m.pg == nil {
		return true, nil
	}

	const q = `SELECT NOT EXISTS (
		SELECT 1 FROM usage_planentitlement
		WHERE organization_id = $1
		  AND feature = $2
		  AND value_bool = false
	)`

	var existing bool
	pgCtx, pgCancel := context.WithTimeout(ctx, planLookupTimeout)
	err = m.pg.QueryRow(pgCtx, q, orgID, newOrgFeature).Scan(&existing)
	pgCancel()
	if err != nil {
		if isUndefinedTableError(err) {
			return true, nil
		}
		return false, fmt.Errorf("existing organization lookup: %w", err)
	}

	value := "0"
	if existing {
		value = "1"
	}
	setCtx, setCancel := context.WithTimeout(ctx, redisRequestTimeout)
	_ = m.rdb.SetEx(setCtx, cacheKey, value, allowanceCacheTTL).Err()
	setCancel()
	return existing, nil
}
