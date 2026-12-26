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

// existingOrgMarkerFeatures are the PlanEntitlement features whose
// "grandfathered" rows only the Python usage migration 0044 writes, for every
// organization that existed before Pricing V2 (has_saml_sso is not one of them:
// later organizations can get that row too). Such an organization keeps the free
// allowances from before Pricing V2, which are freeTierAllowances. Keep the list
// equal to EXISTING_ORG_MARKER_FEATURES in ee.cloud.billing.entitlements_v2.
var existingOrgMarkerFeatures = []string{
	"has_scim",
	"has_audit_logs",
	"has_custom_roles",
	"has_data_masking",
	"retention_traces_days",
	"retention_gateway_logs_days",
	"retention_eval_results_days",
	"retention_sim_recordings_days",
}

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
//     cached in Redis under allowance:{org}:{plan}:{dimension} for 5 minutes. An
//     organization from before Pricing V2 gets freeTierAllowances instead of the
//     plan default.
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
			organization_id IS NULL AND EXISTS (
				SELECT 1 FROM usage_planentitlement marker
				WHERE marker.organization_id = $3
				  AND marker.plan = 'grandfathered'
				  AND marker.feature = ANY($5)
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
		valueInt         int64
		keepsOldFreePlan bool
	)
	pgCtx, pgCancel := context.WithTimeout(ctx, planLookupTimeout)
	err = m.pg.QueryRow(pgCtx, q, spec.features, entitlementPlanCandidates(plan), orgID, plan,
		existingOrgMarkerFeatures).Scan(&valueInt, &keepsOldFreePlan)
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
	if kept, ok := freeTierAllowances[dimension]; keepsOldFreePlan && ok {
		allowance = kept
	}
	setCtx, setCancel := context.WithTimeout(ctx, redisRequestTimeout)
	_ = m.rdb.SetEx(setCtx, cacheKey, strconv.FormatInt(allowance, 10), allowanceCacheTTL).Err()
	setCancel()
	return allowance, true, nil
}
