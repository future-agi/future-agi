package config

import (
	"fmt"
	"math"
	"math/big"
	"net"
	"strings"
	"time"
)

// OSSBundleActive reports whether hosted/EE model-bundle admission and HTTP
// endpoints should be mounted on this gateway instance. Self-hosted open-source
// installs keep bundle routes and admission completely disabled by default
// unless explicitly opted in via routing.oss_bundle.enabled: true or the hosted
// deployment profile.
func (c *Config) OSSBundleActive() bool {
	return c != nil && (c.IsHosted() || c.Routing.OSSBundle.Enabled)
}

func (c *Config) validateOSSBundle() error {
	ob := c.Routing.OSSBundle
	switch strings.TrimSpace(ob.Mode) {
	case "", "serverless", "hybrid", "dedicated_primary":
	default:
		return fmt.Errorf("routing.oss_bundle.mode must be serverless, hybrid, or dedicated_primary; got %q", ob.Mode)
	}
	if ob.OffPeakStartHourUTC < 0 || ob.OffPeakStartHourUTC > 23 {
		return fmt.Errorf("routing.oss_bundle.off_peak_start_hour_utc must be 0..23, got %d", ob.OffPeakStartHourUTC)
	}
	if ob.OffPeakEndHourUTC < 0 || ob.OffPeakEndHourUTC > 23 {
		return fmt.Errorf("routing.oss_bundle.off_peak_end_hour_utc must be 0..23, got %d", ob.OffPeakEndHourUTC)
	}
	for name, val := range map[string]float64{
		"flash_flip_monthly_usd":    ob.FlashFlipMonthlyUSD,
		"flagship_flip_monthly_usd": ob.FlagshipFlipMonthlyUSD,
		"promo_campaign_cap_usd":    ob.PromoCampaignCapUSD,
		"taste_campaign_cap_usd":    ob.TasteCampaignCapUSD,
		"taste_daily_cap_usd":       ob.TasteDailyCapUSD,
	} {
		if math.IsNaN(val) || math.IsInf(val, 0) || val < 0 {
			return fmt.Errorf("routing.oss_bundle.%s must be a non-negative finite number, got %v", name, val)
		}
	}
	if strings.TrimSpace(ob.PromoExpiresAt) != "" {
		if _, err := time.Parse(time.RFC3339, strings.TrimSpace(ob.PromoExpiresAt)); err != nil {
			return fmt.Errorf("routing.oss_bundle.promo_expires_at must be RFC3339: %w", err)
		}
	}
	for i, tr := range ob.PromoTranches {
		if strings.TrimSpace(tr.ID) == "" {
			return fmt.Errorf("routing.oss_bundle.promo_tranches[%d].id is required", i)
		}
		start, err := time.Parse(time.RFC3339, strings.TrimSpace(tr.Start))
		if err != nil {
			return fmt.Errorf("routing.oss_bundle.promo_tranches[%d].start must be RFC3339: %w", i, err)
		}
		end, err := time.Parse(time.RFC3339, strings.TrimSpace(tr.End))
		if err != nil {
			return fmt.Errorf("routing.oss_bundle.promo_tranches[%d].end must be RFC3339: %w", i, err)
		}
		if !end.After(start) {
			return fmt.Errorf("routing.oss_bundle.promo_tranches[%d].end must be after start", i)
		}
	}
	for _, cidr := range ob.DatacenterCIDRs {
		if _, _, err := net.ParseCIDR(strings.TrimSpace(cidr)); err != nil {
			return fmt.Errorf("routing.oss_bundle.datacenter_cidrs entry %q is invalid: %w", cidr, err)
		}
	}
	for tierID, tc := range ob.Tiers {
		if strings.TrimSpace(tierID) == "" {
			return fmt.Errorf("routing.oss_bundle.tiers key must not be empty")
		}
		if math.IsNaN(tc.PriceUSD) || math.IsInf(tc.PriceUSD, 0) || tc.PriceUSD < 0 {
			return fmt.Errorf("routing.oss_bundle.tiers[%q].price_usd must be non-negative finite", tierID)
		}
		if math.IsNaN(tc.FrontierPoolMonthlyUSD) || math.IsInf(tc.FrontierPoolMonthlyUSD, 0) || tc.FrontierPoolMonthlyUSD < 0 {
			return fmt.Errorf("routing.oss_bundle.tiers[%q].frontier_pool_monthly_usd must be non-negative finite", tierID)
		}
		if math.IsNaN(tc.WeeklyCOGSCapUSD) || math.IsInf(tc.WeeklyCOGSCapUSD, 0) || tc.WeeklyCOGSCapUSD < 0 {
			return fmt.Errorf("routing.oss_bundle.tiers[%q].weekly_cogs_cap_usd must be non-negative finite", tierID)
		}
		if math.IsNaN(tc.PromoWeeklyCOGSCapUSD) || math.IsInf(tc.PromoWeeklyCOGSCapUSD, 0) || tc.PromoWeeklyCOGSCapUSD < 0 {
			return fmt.Errorf("routing.oss_bundle.tiers[%q].promo_weekly_cogs_cap_usd must be non-negative finite", tierID)
		}
		if math.IsNaN(tc.SlowLaneWeeklyCapUSD) || math.IsInf(tc.SlowLaneWeeklyCapUSD, 0) || tc.SlowLaneWeeklyCapUSD < 0 {
			return fmt.Errorf("routing.oss_bundle.tiers[%q].slow_lane_weekly_cap_usd must be non-negative finite", tierID)
		}
		for _, bps := range []struct {
			name string
			val  int64
		}{
			{"window_5h_bps", tc.Window5hBps},
			{"window_weekly_bps", tc.WindowWeeklyBps},
			{"frontier_window_5h_bps", tc.FrontierWindow5hBps},
			{"frontier_window_weekly_bps", tc.FrontierWindowWeeklyBps},
			{"ramped_frontier_window_5h_bps", tc.RampedFrontierWindow5hBps},
			{"promo_window_5h_bps", tc.PromoWindow5hBps},
			{"promo_window_weekly_bps", tc.PromoWindowWeeklyBps},
		} {
			if bps.val < 0 || bps.val > 10000 {
				return fmt.Errorf("routing.oss_bundle.tiers[%q].%s must be in [0,10000], got %d", tierID, bps.name, bps.val)
			}
		}
		for model, capUSD := range tc.ModelMonthlyCapsUSD {
			if strings.TrimSpace(model) == "" {
				return fmt.Errorf("routing.oss_bundle.tiers[%q].model_monthly_caps_usd has empty model key", tierID)
			}
			if math.IsNaN(capUSD) || math.IsInf(capUSD, 0) || capUSD < 0 {
				return fmt.Errorf("routing.oss_bundle.tiers[%q].model_monthly_caps_usd[%q] must be non-negative finite", tierID, model)
			}
		}
	}
	validateTargets := func(kind string, groups map[string][]OSSTargetConfig) error {
		for model, targets := range groups {
			for i, t := range targets {
				if strings.TrimSpace(t.Provider) == "" {
					return fmt.Errorf("routing.oss_bundle.%s[%q][%d].provider is required", kind, model, i)
				}
				if t.MaxConcurrent < 0 || t.Weight < 0 || t.Priority < 0 {
					return fmt.Errorf("routing.oss_bundle.%s[%q][%d]: max_concurrent, weight, and priority must not be negative", kind, model, i)
				}
				if math.IsNaN(t.SaturationRatio) || math.IsInf(t.SaturationRatio, 0) || t.SaturationRatio < 0 || t.SaturationRatio > 1 {
					return fmt.Errorf("routing.oss_bundle.%s[%q][%d].saturation_ratio must be in [0,1], got %v", kind, model, i, t.SaturationRatio)
				}
			}
		}
		return nil
	}
	if err := validateTargets("dedicated_targets", ob.DedicatedTargets); err != nil {
		return err
	}
	if err := validateTargets("serverless_targets", ob.ServerlessTargets); err != nil {
		return err
	}
	for modelID, rc := range ob.ModelRates {
		if strings.TrimSpace(modelID) == "" {
			return fmt.Errorf("routing.oss_bundle.model_rates key must not be empty")
		}
		for field, raw := range map[string]string{
			"prompt_rate_usd":      rc.PromptRateUSD,
			"completion_rate_usd":  rc.CompletionRateUSD,
			"cache_read_rate_usd":  rc.CacheReadRateUSD,
			"cache_write_rate_usd": rc.CacheWriteRateUSD,
			"reasoning_rate_usd":   rc.ReasoningRateUSD,
		} {
			s := strings.TrimSpace(raw)
			if s == "" {
				continue
			}
			r, ok := new(big.Rat).SetString(s)
			if !ok || r.Sign() < 0 {
				return fmt.Errorf("routing.oss_bundle.model_rates[%q].%s must be a non-negative decimal string, got %q", modelID, field, raw)
			}
		}
	}
	return nil
}
