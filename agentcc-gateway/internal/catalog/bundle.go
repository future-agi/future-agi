package catalog

import (
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"math/big"
	"net/netip"
	"sort"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routerbilling"
)

// BundleTier identifies an operator-configured model bundle tier.
type BundleTier string

// BundleModelClass categorizes every model for bundle entitlement and isolation.
type BundleModelClass string

const (
	BundleClassOSSFlash    BundleModelClass = "oss_flash"
	BundleClassOSSFlagship BundleModelClass = "oss_flagship"
	BundleClassOSSPremium  BundleModelClass = "oss_premium"
	BundleClassFrontier    BundleModelClass = "frontier_bundle"
	BundleClassExcluded    BundleModelClass = "excluded_from_bundle"
)

// Bundle payload & discount technical invariants.
const (
	BundleMaxOutputTokens       = 16384
	BundleSlowFallbackMaxTokens = 2048
	BundleDefaultOffPeakFactor  = 0.5
	BundleDefaultEvalFlexFactor = 0.5
	// BundlePoolFullUnits is 100.0000000% of one seat's shared normalized OSS
	// pool (Vercel-style ONE shared weighted pool per seat).
	BundlePoolFullUnits int64 = 1_000_000_000
	// BundlePaidMaxMediaParts bounds multimodal attachments on paid bundle tiers.
	BundlePaidMaxMediaParts = 20
	// BundlePaidMaxMediaBytes bounds total raw inline media bytes on paid tiers (20 MiB).
	BundlePaidMaxMediaBytes = 20 << 20
)

// Bundle admission errors (all fail-closed).
var (
	ErrUnknownBundleTier          = errors.New("catalog: unknown or unconfigured bundle tier")
	ErrBundleModelExcluded        = errors.New("catalog: model is excluded from bundle funding")
	ErrBundleModelNotInTier       = errors.New("catalog: model is not included in bundle tier")
	ErrBundleEndpointExcluded     = errors.New("catalog: endpoint is excluded from bundle funding")
	ErrBundleContextExceeded      = errors.New("catalog: prompt context exceeds tier context limit")
	ErrBundleMultimodalBlocked    = errors.New("catalog: multimodal attachments are not allowed on this bundle tier")
	ErrBundleSeatRequired         = errors.New("catalog: per-seat bundle requires org_id and user_id seat attribution")
	ErrBundlePromoExpired         = errors.New("catalog: promotional bundle grant has expired")
	ErrStaticKeyBlockedOnFreeTier = errors.New("catalog: raw static API keys are not allowed on this bundle tier")
	ErrDatacenterIPBlocked        = errors.New("catalog: datacenter IP blocked for interactive bundle token")
	ErrInvalidBillingMode         = errors.New("catalog: invalid or unreadable billing_mode")
	ErrBundleHoldInvalid          = errors.New("catalog: invalid pre-flight bundle hold parameters")
)

// BundleTierPolicy defines the resolved caps, windows, and concurrency limits
// for an operator-configured bundle tier.
type BundleTierPolicy struct {
	Tier                      BundleTier
	DisplayName               string
	PriceMicros               int64
	IsPromo                   bool
	IsTasteTier               bool
	AllowStaticAPIKey         bool
	AllowSlowLane             bool
	SlowLaneWeeklyCapMicros   int64 // weekly wholesale COGS ceiling for slow-lane fallback (0 fails closed unless SlowLaneWeeklyUncapped)
	SlowLaneWeeklyUncapped    bool  // explicit opt-in required when SlowLaneWeeklyCapMicros == 0
	MaxContextTokens          int   // 0 = model's native limit
	MaxOutputTokens           int
	SlowFallbackMaxOutput     int
	DailyRequestLimit         int64
	Window5hRequestLimit      int64
	Window5hBps               int64 // e.g., 2500 = 25% of shared pool; 0 requires Window5hUncapped
	Window5hUncapped          bool  // explicit opt-in for no 5h spend cap on operator-configured tiers
	WindowWeeklyBps           int64 // e.g., 5000 = 50% of shared pool (non-carryover)
	WeeklyCOGSCapMicros       int64 // per-seat unweighted wholesale COGS cap per week (0 fails closed unless WeeklyCOGSUncapped)
	WeeklyCOGSUncapped        bool  // explicit opt-in required when WeeklyCOGSCapMicros == 0
	Concurrency               int64
	FrontierPoolMonthlyMicros int64
	FrontierWindow5hBps       int64
	FrontierWindow5hUncapped  bool
	FrontierWindowWeeklyBps   int64
	FrontierConcurrency       int64
	OSSModelMonthlyCapsMicros map[string]int64
	AllowedClasses            map[BundleModelClass]bool
	PromoLabel                string
	AutoChargeAfterPromo      *bool
}

// BundleTierPolicySpec configures one bundle tier in a BundlePolicyRegistry.
// All commercial limits and pricing MUST be provided explicitly via deployment
// configuration; public gateway code defines zero hardcoded commercial defaults.
type BundleTierPolicySpec struct {
	Tier                           BundleTier
	DisplayName                    string
	PriceMicros                    int64
	IsTasteTier                    bool
	AllowStaticAPIKey              bool
	AllowSlowLane                  bool
	SlowLaneWeeklyCapMicros        int64
	SlowLaneWeeklyUncapped         bool
	MaxContextTokens               int
	MaxOutputTokens                int
	SlowFallbackMaxOutput          int
	DailyRequestLimit              int64
	Window5hRequestLimit           int64
	Window5hBps                    int64
	Window5hUncapped               bool
	WindowWeeklyBps                int64
	WeeklyCOGSCapMicros            int64
	WeeklyCOGSUncapped             bool
	Concurrency                    int64
	FrontierPoolMonthlyMicros      int64
	FrontierWindow5hBps            int64
	FrontierWindow5hUncapped       bool
	FrontierWindowWeeklyBps        int64
	FrontierConcurrency            int64
	FrontierRampDays               int
	RampedConcurrency              int64
	RampedFrontierWindow5hBps      int64
	RampedFrontierWindow5hUncapped bool
	OSSModelMonthlyCapsMicros      map[string]int64
	AllowedClasses                 []BundleModelClass
	PromoAllowStaticAPIKey         *bool
	PromoAllowSlowLane             *bool
	PromoMaxContextTokens          int
	PromoWindow5hBps               int64
	PromoWindowWeeklyBps           int64
	PromoWeeklyCOGSCapMicros       int64
	PromoWeeklyCOGSUncapped        bool
	PromoConcurrency               int64
	PromoLabel                     string
	AutoChargeAfterPromo           *bool
}

// BundleModelRateOverride allows operator config to override per-token decimal
// USD rates for a canonical bundle model.
type BundleModelRateOverride struct {
	PromptRateUSD     string
	CompletionRateUSD string
	CacheReadRateUSD  string
	CacheWriteRateUSD string
	ReasoningRateUSD  string
}

// BundlePromoTranche defines one operator-configured non-carryover
// promotional budget window [Start, End) in UTC.
type BundlePromoTranche struct {
	ID    string
	Start time.Time
	End   time.Time
}

// BundlePolicyRegistry resolves operator-configured tier policies, optional
// config-driven model rate overrides, and optional promotional tranche windows.
// A nil or empty registry fails closed.
type BundlePolicyRegistry struct {
	specs         map[BundleTier]BundleTierPolicySpec
	rateOverrides map[string]BundleModelRateOverride
	promoTranches []BundlePromoTranche
}

// NewBundlePolicyRegistry constructs a config-driven BundlePolicyRegistry.
func NewBundlePolicyRegistry(specs map[BundleTier]BundleTierPolicySpec) *BundlePolicyRegistry {
	cp := make(map[BundleTier]BundleTierPolicySpec, len(specs))
	for tier, spec := range specs {
		t := BundleTier(strings.ToLower(strings.TrimSpace(string(tier))))
		if t == "" {
			t = BundleTier(strings.ToLower(strings.TrimSpace(string(spec.Tier))))
		}
		if t == "" {
			continue
		}
		spec.Tier = t
		if spec.OSSModelMonthlyCapsMicros != nil {
			caps := make(map[string]int64, len(spec.OSSModelMonthlyCapsMicros))
			for m, v := range spec.OSSModelMonthlyCapsMicros {
				caps[strings.ToLower(strings.TrimSpace(m))] = v
			}
			spec.OSSModelMonthlyCapsMicros = caps
		}
		if spec.AllowedClasses != nil {
			spec.AllowedClasses = append([]BundleModelClass(nil), spec.AllowedClasses...)
		}
		cp[t] = spec
	}
	return &BundlePolicyRegistry{specs: cp}
}

// SetModelRateOverrides installs deployment-configured per-token rate overrides
// on top of the verified Dec 31, 2026 reference rate card.
func (r *BundlePolicyRegistry) SetModelRateOverrides(overrides map[string]BundleModelRateOverride) {
	if r == nil || len(overrides) == 0 {
		return
	}
	cp := make(map[string]BundleModelRateOverride, len(overrides))
	for k, v := range overrides {
		canon := strings.ToLower(strings.TrimSpace(k))
		if spec, ok := ClassifyBundleModel(canon); ok {
			canon = spec.CanonicalID
		}
		if canon != "" {
			cp[canon] = v
		}
	}
	r.rateOverrides = cp
}

// SetPromoTranches installs operator-configured promotional tranche windows.
func (r *BundlePolicyRegistry) SetPromoTranches(tranches []BundlePromoTranche) {
	if r == nil {
		return
	}
	cp := make([]BundlePromoTranche, 0, len(tranches))
	for _, tr := range tranches {
		id := strings.TrimSpace(tr.ID)
		if id == "" || !tr.End.After(tr.Start) {
			continue
		}
		cp = append(cp, BundlePromoTranche{
			ID:    id,
			Start: tr.Start.UTC(),
			End:   tr.End.UTC(),
		})
	}
	r.promoTranches = cp
}

// PromoTranches returns a copy of the configured promotional tranche schedule.
func (r *BundlePolicyRegistry) PromoTranches() []BundlePromoTranche {
	if r == nil || len(r.promoTranches) == 0 {
		return nil
	}
	return append([]BundlePromoTranche(nil), r.promoTranches...)
}

// TierPriority returns a config-driven precedence score for tier (used when
// resolving multiple bundle keys for one seat without hardcoding commercial SKU
// names). Higher price / Frontier-enabled / non-taste tiers rank higher.
func (r *BundlePolicyRegistry) TierPriority(tier BundleTier) int {
	if r == nil {
		return 0
	}
	key := BundleTier(strings.ToLower(strings.TrimSpace(string(tier))))
	spec, ok := r.specs[key]
	if !ok {
		return 0
	}
	rank := 1
	if !spec.IsTasteTier {
		rank += 10
	}
	if spec.FrontierPoolMonthlyMicros > 0 {
		rank += 1_000_000
	}
	if spec.PriceMicros > 0 {
		usd := int(spec.PriceMicros / 1_000_000)
		if usd > 500_000 {
			usd = 500_000
		}
		rank += usd
	}
	return rank
}

// ApplyRateOverrides overlays any deployment-configured rate overrides onto spec.
func (r *BundlePolicyRegistry) ApplyRateOverrides(spec BundleModelSpec) BundleModelSpec {
	if r == nil || len(r.rateOverrides) == 0 {
		return spec
	}
	ov, ok := r.rateOverrides[spec.CanonicalID]
	if !ok {
		return spec
	}
	if s := strings.TrimSpace(ov.PromptRateUSD); s != "" {
		spec.PromptRateUSD = s
	}
	if s := strings.TrimSpace(ov.CompletionRateUSD); s != "" {
		spec.CompletionRateUSD = s
	}
	if s := strings.TrimSpace(ov.CacheReadRateUSD); s != "" {
		spec.CacheReadRateUSD = s
	}
	if s := strings.TrimSpace(ov.CacheWriteRateUSD); s != "" {
		spec.CacheWriteRateUSD = s
	}
	if s := strings.TrimSpace(ov.ReasoningRateUSD); s != "" {
		spec.ReasoningRateUSD = s
	}
	return spec
}

// Policy resolves the effective BundleTierPolicy for tier, applying optional
// promotional overrides and account-age velocity ramp rules. Fails closed with
// ErrUnknownBundleTier when r is nil or tier is not configured.
func (r *BundlePolicyRegistry) Policy(tier BundleTier, isPromo bool, accountAgeDays int) (BundleTierPolicy, error) {
	if r == nil {
		return BundleTierPolicy{}, fmt.Errorf("%w: %q", ErrUnknownBundleTier, tier)
	}
	key := BundleTier(strings.ToLower(strings.TrimSpace(string(tier))))
	spec, ok := r.specs[key]
	if !ok {
		return BundleTierPolicy{}, fmt.Errorf("%w: %q", ErrUnknownBundleTier, tier)
	}
	caps := make(map[string]int64, len(spec.OSSModelMonthlyCapsMicros))
	for k, v := range spec.OSSModelMonthlyCapsMicros {
		caps[k] = v
	}
	classes := make(map[BundleModelClass]bool, len(spec.AllowedClasses))
	for _, c := range spec.AllowedClasses {
		classes[c] = true
	}
	maxOut := spec.MaxOutputTokens
	if maxOut <= 0 {
		maxOut = BundleMaxOutputTokens
	}
	slowMaxOut := spec.SlowFallbackMaxOutput
	if slowMaxOut <= 0 {
		slowMaxOut = BundleSlowFallbackMaxTokens
	}
	frontierConc := spec.FrontierConcurrency
	if frontierConc <= 0 {
		frontierConc = spec.Concurrency
	}
	pol := BundleTierPolicy{
		Tier:                      spec.Tier,
		DisplayName:               spec.DisplayName,
		PriceMicros:               spec.PriceMicros,
		IsTasteTier:               spec.IsTasteTier,
		AllowStaticAPIKey:         spec.AllowStaticAPIKey,
		AllowSlowLane:             spec.AllowSlowLane,
		SlowLaneWeeklyCapMicros:   spec.SlowLaneWeeklyCapMicros,
		SlowLaneWeeklyUncapped:    spec.SlowLaneWeeklyUncapped,
		MaxContextTokens:          spec.MaxContextTokens,
		MaxOutputTokens:           maxOut,
		SlowFallbackMaxOutput:     slowMaxOut,
		DailyRequestLimit:         spec.DailyRequestLimit,
		Window5hRequestLimit:      spec.Window5hRequestLimit,
		Window5hBps:               spec.Window5hBps,
		Window5hUncapped:          spec.Window5hUncapped,
		WindowWeeklyBps:           spec.WindowWeeklyBps,
		WeeklyCOGSCapMicros:       spec.WeeklyCOGSCapMicros,
		WeeklyCOGSUncapped:        spec.WeeklyCOGSUncapped,
		Concurrency:               spec.Concurrency,
		FrontierPoolMonthlyMicros: spec.FrontierPoolMonthlyMicros,
		FrontierWindow5hBps:       spec.FrontierWindow5hBps,
		FrontierWindow5hUncapped:  spec.FrontierWindow5hUncapped,
		FrontierWindowWeeklyBps:   spec.FrontierWindowWeeklyBps,
		FrontierConcurrency:       frontierConc,
		OSSModelMonthlyCapsMicros: caps,
		AllowedClasses:            classes,
		PromoLabel:                spec.PromoLabel,
		AutoChargeAfterPromo:      spec.AutoChargeAfterPromo,
	}
	if spec.FrontierRampDays > 0 && accountAgeDays >= spec.FrontierRampDays {
		pol.FrontierWindow5hBps = spec.RampedFrontierWindow5hBps
		if spec.RampedFrontierWindow5hUncapped || spec.RampedFrontierWindow5hBps == 0 {
			pol.FrontierWindow5hUncapped = true
		}
		if spec.RampedConcurrency > 0 {
			pol.Concurrency = spec.RampedConcurrency
			pol.FrontierConcurrency = spec.RampedConcurrency
		}
	}
	if isPromo {
		pol.IsPromo = true
		pol.PriceMicros = 0
		if spec.PromoAllowStaticAPIKey != nil {
			pol.AllowStaticAPIKey = *spec.PromoAllowStaticAPIKey
		} else {
			pol.AllowStaticAPIKey = false
		}
		if spec.PromoAllowSlowLane != nil {
			pol.AllowSlowLane = *spec.PromoAllowSlowLane
		} else {
			pol.AllowSlowLane = false
		}
		if spec.PromoMaxContextTokens > 0 {
			pol.MaxContextTokens = spec.PromoMaxContextTokens
		}
		if spec.PromoWindow5hBps > 0 {
			pol.Window5hBps = spec.PromoWindow5hBps
			pol.Window5hUncapped = false
		}
		if spec.PromoWindowWeeklyBps > 0 {
			pol.WindowWeeklyBps = spec.PromoWindowWeeklyBps
		}
		if spec.PromoWeeklyCOGSCapMicros > 0 {
			pol.WeeklyCOGSCapMicros = spec.PromoWeeklyCOGSCapMicros
			pol.WeeklyCOGSUncapped = false
		} else {
			pol.WeeklyCOGSUncapped = spec.PromoWeeklyCOGSUncapped
		}
		if spec.PromoConcurrency > 0 {
			pol.Concurrency = spec.PromoConcurrency
		}
		if pol.AutoChargeAfterPromo == nil {
			f := false
			pol.AutoChargeAfterPromo = &f
		}
	}
	return pol, nil
}

// BundleModelSpec describes a canonical bundle model, its classification, ZDR
// status, discount factors, and decimal USD per-token pricing for exact
// routerbilling-aligned pre-flight holds.
type BundleModelSpec struct {
	CanonicalID          string
	DisplayName          string
	Class                BundleModelClass
	ZDRVerified          bool
	OffPeakFactor        float64
	EvalFlexFactor       float64
	SlowFallbackEligible bool
	PromptRateUSD        string // USD per token (exact decimal string)
	CompletionRateUSD    string // USD per token
	CacheReadRateUSD     string // USD per token
	CacheWriteRateUSD    string // USD per token
	ReasoningRateUSD     string // USD per token
	Aliases              []string
}

// bundleModels is the authoritative canonical model catalog for bundle admission,
// calibrated to verified Dec 31, 2026 list rates (overridable via deployment
// config routing.oss_bundle.model_rates).
var bundleModels = map[string]BundleModelSpec{
	"glm-5.3-flash": {
		CanonicalID:          "glm-5.3-flash",
		DisplayName:          "GLM-5.3 Flash",
		Class:                BundleClassOSSFlash,
		ZDRVerified:          true,
		OffPeakFactor:        BundleDefaultOffPeakFactor,
		EvalFlexFactor:       BundleDefaultEvalFlexFactor,
		SlowFallbackEligible: true,
		PromptRateUSD:        "0.00000015",
		CompletionRateUSD:    "0.00000050",
		CacheReadRateUSD:     "0.00000003",
		CacheWriteRateUSD:    "0.00000015",
		ReasoningRateUSD:     "0.00000050",
		Aliases:              []string{"z-ai/glm-5.3-flash", "zai-org/glm-5.3-flash", "zhipu/glm-5.3-flash", "glm-5-3-flash"},
	},
	"deepseek-v4.1-flash": {
		CanonicalID:          "deepseek-v4.1-flash",
		DisplayName:          "DeepSeek V4.1 Flash",
		Class:                BundleClassOSSFlash,
		ZDRVerified:          true,
		OffPeakFactor:        BundleDefaultOffPeakFactor,
		EvalFlexFactor:       BundleDefaultEvalFlexFactor,
		SlowFallbackEligible: true,
		PromptRateUSD:        "0.00000015",
		CompletionRateUSD:    "0.00000060",
		CacheReadRateUSD:     "0.000000003",
		CacheWriteRateUSD:    "0.00000015",
		ReasoningRateUSD:     "0.00000060",
		Aliases:              []string{"deepseek/deepseek-v4.1-flash", "deepseek-ai/deepseek-v4.1-flash", "deepseek-v4-1-flash", "deepseek-v4.1-flash-1017", "deepseek/deepseek-v4.1-flash-1017", "deepseek-ai/deepseek-v4.1-flash-1017"},
	},
	"glm-5.3": {
		CanonicalID:       "glm-5.3",
		DisplayName:       "GLM-5.3",
		Class:             BundleClassOSSFlagship,
		ZDRVerified:       true,
		OffPeakFactor:     BundleDefaultOffPeakFactor,
		EvalFlexFactor:    BundleDefaultEvalFlexFactor,
		PromptRateUSD:     "0.00000140",
		CompletionRateUSD: "0.00000440",
		CacheReadRateUSD:  "0.00000026",
		CacheWriteRateUSD: "0.00000140",
		ReasoningRateUSD:  "0.00000440",
		Aliases:           []string{"z-ai/glm-5.3", "zai-org/glm-5.3", "zhipu/glm-5.3", "glm-5-3"},
	},
	"kimi-k3.1-pro": {
		CanonicalID:       "kimi-k3.1-pro",
		DisplayName:       "Kimi K3.1 Pro",
		Class:             BundleClassOSSFlagship,
		ZDRVerified:       true,
		OffPeakFactor:     BundleDefaultOffPeakFactor,
		EvalFlexFactor:    BundleDefaultEvalFlexFactor,
		PromptRateUSD:     "0.00000200",
		CompletionRateUSD: "0.00001000",
		CacheReadRateUSD:  "0.00000020",
		CacheWriteRateUSD: "0.00000200",
		ReasoningRateUSD:  "0.00001000",
		Aliases:           []string{"moonshotai/kimi-k3.1-pro", "moonshot/kimi-k3.1-pro", "kimi-k3-1-pro"},
	},
	"glm-5.4": {
		CanonicalID:       "glm-5.4",
		DisplayName:       "GLM-5.4",
		Class:             BundleClassOSSPremium,
		ZDRVerified:       true,
		OffPeakFactor:     BundleDefaultOffPeakFactor,
		EvalFlexFactor:    BundleDefaultEvalFlexFactor,
		PromptRateUSD:     "0.00000140",
		CompletionRateUSD: "0.00000440",
		CacheReadRateUSD:  "0.00000026",
		CacheWriteRateUSD: "0.00000140",
		ReasoningRateUSD:  "0.00000440",
		Aliases:           []string{"z-ai/glm-5.4", "zai-org/glm-5.4", "zhipu/glm-5.4", "glm-5-4"},
	},
	"claude-opus-5.5": {
		CanonicalID:       "claude-opus-5.5",
		DisplayName:       "Claude Opus 5.5",
		Class:             BundleClassFrontier,
		ZDRVerified:       false,
		OffPeakFactor:     1.0,
		EvalFlexFactor:    1.0,
		PromptRateUSD:     "0.00000400",
		CompletionRateUSD: "0.00002000",
		CacheReadRateUSD:  "0.00000040",
		CacheWriteRateUSD: "0.00000500",
		ReasoningRateUSD:  "0.00002000",
		Aliases:           []string{"anthropic/claude-opus-5.5", "anthropic/claude-opus-5-5", "claude-opus-5-5", "opus-5.5"},
	},
	"claude-opus-5.6": {
		CanonicalID:       "claude-opus-5.6",
		DisplayName:       "Claude Opus 5.6",
		Class:             BundleClassFrontier,
		ZDRVerified:       false,
		OffPeakFactor:     1.0,
		EvalFlexFactor:    1.0,
		PromptRateUSD:     "0.00000400",
		CompletionRateUSD: "0.00002000",
		CacheReadRateUSD:  "0.00000040",
		CacheWriteRateUSD: "0.00000500",
		ReasoningRateUSD:  "0.00002000",
		Aliases:           []string{"anthropic/claude-opus-5.6", "anthropic/claude-opus-5-6", "claude-opus-5-6", "opus-5.6"},
	},
	"claude-fable-5": {
		CanonicalID:       "claude-fable-5",
		DisplayName:       "Claude Fable 5",
		Class:             BundleClassFrontier,
		ZDRVerified:       false,
		OffPeakFactor:     1.0,
		EvalFlexFactor:    1.0,
		PromptRateUSD:     "0.00001000",
		CompletionRateUSD: "0.00005000",
		CacheReadRateUSD:  "0.00000100",
		CacheWriteRateUSD: "0.00001250",
		ReasoningRateUSD:  "0.00005000",
		Aliases:           []string{"anthropic/claude-fable-5", "fable-5"},
	},
	"claude-fable-5-1": {
		CanonicalID:       "claude-fable-5-1",
		DisplayName:       "Claude Fable 5.1",
		Class:             BundleClassFrontier,
		ZDRVerified:       false,
		OffPeakFactor:     1.0,
		EvalFlexFactor:    1.0,
		PromptRateUSD:     "0.00001000",
		CompletionRateUSD: "0.00005000",
		CacheReadRateUSD:  "0.00000100",
		CacheWriteRateUSD: "0.00001250",
		ReasoningRateUSD:  "0.00005000",
		Aliases:           []string{"claude-fable-5.1", "anthropic/claude-fable-5-1", "anthropic/claude-fable-5.1", "fable-5.1"},
	},
	"claude-fable-5-2": {
		CanonicalID:       "claude-fable-5-2",
		DisplayName:       "Claude Fable 5.2",
		Class:             BundleClassFrontier,
		ZDRVerified:       false,
		OffPeakFactor:     1.0,
		EvalFlexFactor:    1.0,
		PromptRateUSD:     "0.00001000",
		CompletionRateUSD: "0.00005000",
		CacheReadRateUSD:  "0.00000100",
		CacheWriteRateUSD: "0.00001250",
		ReasoningRateUSD:  "0.00005000",
		Aliases:           []string{"claude-fable-5.2", "anthropic/claude-fable-5-2", "anthropic/claude-fable-5.2", "fable-5.2"},
	},
	"gpt-6.3-astra": {
		CanonicalID:       "gpt-6.3-astra",
		DisplayName:       "GPT-6.3 Astra",
		Class:             BundleClassFrontier,
		ZDRVerified:       false,
		OffPeakFactor:     1.0,
		EvalFlexFactor:    1.0,
		PromptRateUSD:     "0.00000800",
		CompletionRateUSD: "0.00004000",
		CacheReadRateUSD:  "0.00000080",
		CacheWriteRateUSD: "0.00000800",
		ReasoningRateUSD:  "0.00004000",
		Aliases:           []string{"openai/gpt-6.3-astra", "openai/gpt-6-3-astra", "gpt-6-3-astra"},
	},
	"gemini-3-pro": {
		CanonicalID:       "gemini-3-pro",
		DisplayName:       "Gemini 3 Pro",
		Class:             BundleClassFrontier,
		ZDRVerified:       false,
		OffPeakFactor:     1.0,
		EvalFlexFactor:    1.0,
		PromptRateUSD:     "0.00000200",
		CompletionRateUSD: "0.00001200",
		CacheReadRateUSD:  "0.00000020",
		CacheWriteRateUSD: "0.00000200",
		ReasoningRateUSD:  "0.00001200",
		Aliases:           []string{"google/gemini-3-pro", "gemini/gemini-3-pro"},
	},
	"grok-4.7": {
		CanonicalID:       "grok-4.7",
		DisplayName:       "Grok 4.7",
		Class:             BundleClassFrontier,
		ZDRVerified:       false,
		OffPeakFactor:     1.0,
		EvalFlexFactor:    1.0,
		PromptRateUSD:     "0.00000200",
		CompletionRateUSD: "0.00000600",
		CacheReadRateUSD:  "0.00000050",
		CacheWriteRateUSD: "0.00000200",
		ReasoningRateUSD:  "0.00000600",
		Aliases:           []string{"x-ai/grok-4.7", "xai/grok-4.7"},
	},
	"grok-5": {
		CanonicalID:       "grok-5",
		DisplayName:       "Grok 5",
		Class:             BundleClassFrontier,
		ZDRVerified:       false,
		OffPeakFactor:     1.0,
		EvalFlexFactor:    1.0,
		PromptRateUSD:     "0.00000300",
		CompletionRateUSD: "0.00001500",
		CacheReadRateUSD:  "0.00000030",
		CacheWriteRateUSD: "0.00000300",
		ReasoningRateUSD:  "0.00001500",
		Aliases:           []string{"x-ai/grok-5", "xai/grok-5"},
	},
}

var bundleModelAliasIndex map[string]string

func init() {
	bundleModelAliasIndex = make(map[string]string, len(bundleModels)*4)
	for canonical, spec := range bundleModels {
		bundleModelAliasIndex[canonical] = canonical
		for _, alias := range spec.Aliases {
			bundleModelAliasIndex[strings.ToLower(alias)] = canonical
		}
	}
}

// BundleModels returns a deterministic, sorted copy of every canonical model in
// the bundle catalog.
func BundleModels() []BundleModelSpec {
	keys := make([]string, 0, len(bundleModels))
	for k := range bundleModels {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	out := make([]BundleModelSpec, 0, len(keys))
	for _, k := range keys {
		spec := bundleModels[k]
		if len(spec.Aliases) > 0 {
			spec.Aliases = append([]string(nil), spec.Aliases...)
		}
		out = append(out, spec)
	}
	return out
}

// AllowsModel reports whether this policy is permitted to fund spec.
// OSS bundle classes strictly require ZDR verification; Frontier models remain
// subject to gateway body-stripping ZDR controls without claiming upstream ZDR.
func (p BundleTierPolicy) AllowsModel(spec BundleModelSpec) bool {
	if spec.Class == BundleClassExcluded {
		return false
	}
	if IsOSSBundleClass(spec.Class) && !spec.ZDRVerified {
		return false
	}
	return p.AllowedClasses[spec.Class]
}

// AllowsFrontier reports whether this policy includes the Frontier pool.
func (p BundleTierPolicy) AllowsFrontier() bool {
	return p.AllowedClasses[BundleClassFrontier] && p.FrontierPoolMonthlyMicros > 0
}

// HasOSSPool reports whether this policy includes any OSS bundle class.
func (p BundleTierPolicy) HasOSSPool() bool {
	return p.AllowedClasses[BundleClassOSSFlash] ||
		p.AllowedClasses[BundleClassOSSFlagship] ||
		p.AllowedClasses[BundleClassOSSPremium]
}

// MonthlyCapMicros returns the monthly USD-micro cap for spec under policy.
func (p BundleTierPolicy) MonthlyCapMicros(spec BundleModelSpec) int64 {
	if spec.Class == BundleClassFrontier {
		return p.FrontierPoolMonthlyMicros
	}
	return p.OSSModelMonthlyCapsMicros[spec.CanonicalID]
}

// Window5hCapMicros returns the rolling 5h micro cap for spec (0 = no 5h cap).
func (p BundleTierPolicy) Window5hCapMicros(spec BundleModelSpec) int64 {
	monthly := p.MonthlyCapMicros(spec)
	if monthly <= 0 {
		return 0
	}
	bps := p.Window5hBps
	if spec.Class == BundleClassFrontier {
		bps = p.FrontierWindow5hBps
	}
	if bps <= 0 {
		return 0
	}
	return (monthly * bps) / 10000
}

// WindowWeeklyCapMicros returns the weekly non-carryover tranche micro cap for spec.
func (p BundleTierPolicy) WindowWeeklyCapMicros(spec BundleModelSpec) int64 {
	monthly := p.MonthlyCapMicros(spec)
	if monthly <= 0 {
		return 0
	}
	bps := p.WindowWeeklyBps
	if spec.Class == BundleClassFrontier {
		bps = p.FrontierWindowWeeklyBps
	}
	if bps <= 0 {
		return 0
	}
	return (monthly * bps) / 10000
}

// TotalWindow5hCapMicros returns the aggregate 5h spend micro cap across all
// 5h-capped pools configured on this tier (0 if the tier has no 5h spend cap).
func (p BundleTierPolicy) TotalWindow5hCapMicros() int64 {
	var total int64
	if p.Window5hBps > 0 {
		for _, capMicros := range p.OSSModelMonthlyCapsMicros {
			if capMicros > 0 {
				total += (capMicros * p.Window5hBps) / 10000
			}
		}
	}
	if p.FrontierPoolMonthlyMicros > 0 && p.FrontierWindow5hBps > 0 {
		total += (p.FrontierPoolMonthlyMicros * p.FrontierWindow5hBps) / 10000
	}
	return total
}

// TotalWindowWeeklyCapMicros returns the aggregate weekly non-carryover spend
// micro cap across all configured pools on this tier.
func (p BundleTierPolicy) TotalWindowWeeklyCapMicros() int64 {
	var total int64
	if p.WindowWeeklyBps > 0 {
		for _, capMicros := range p.OSSModelMonthlyCapsMicros {
			if capMicros > 0 {
				total += (capMicros * p.WindowWeeklyBps) / 10000
			}
		}
	}
	if p.FrontierPoolMonthlyMicros > 0 && p.FrontierWindowWeeklyBps > 0 {
		total += (p.FrontierPoolMonthlyMicros * p.FrontierWindowWeeklyBps) / 10000
	}
	return total
}

// TierBadges returns the public model-tier badges for this policy.
func (p BundleTierPolicy) TierBadges(slowLaneActive bool) []string {
	badges := make([]string, 0, 3)
	if p.HasOSSPool() {
		badges = append(badges, "oss_pass")
	}
	if p.AllowsFrontier() {
		badges = append(badges, "max")
	}
	if slowLaneActive {
		badges = append(badges, "fallback")
	}
	return badges
}

// ModelBadge returns the public tier badge for a canonical model or pool key.
func (p BundleTierPolicy) ModelBadge(modelID string, slowLaneActive bool) string {
	if slowLaneActive {
		return "fallback"
	}
	if strings.EqualFold(strings.TrimSpace(modelID), "frontier") {
		return "max"
	}
	if spec, ok := ClassifyBundleModel(modelID); ok && spec.Class == BundleClassFrontier {
		return "max"
	}
	return "oss_pass"
}

// ---------------------------------------------------------------------------
// Anti-Model-Confusion Classifier & Pool-Scoped Auto Resolution
// ---------------------------------------------------------------------------

var excludedModelTokens = []string{
	"sora", "veo", "kling", "runway", "pika", "luma", "video",
	"dall-e", "dalle", "gpt-image", "imagen", "flux", "midjourney", "stable-diffusion", "sdxl", "image-gen",
	"realtime", "whisper", "tts-", "-tts", "audio-preview", "gpt-4o-audio",
	"deep-research", "deep_research", "sonar-deep",
}

// USDToSharedPoolUnits converts a model's weighted USD micro spend into
// normalized shared-pool units (100% = BundlePoolFullUnits = 1_000_000_000)
// using exact ceiling integer arithmetic:
//
//	pool_units = ceil(usd_micros * 1_000_000_000 / model_allowance_micros)
//
// Any positive usdMicros consumes at least 1 unit; an unconfigured/non-positive
// modelAllowanceMicros fails closed with ErrBundleHoldInvalid.
func USDToSharedPoolUnits(usdMicros, modelAllowanceMicros int64) (int64, error) {
	if usdMicros < 0 || modelAllowanceMicros <= 0 {
		return 0, ErrBundleHoldInvalid
	}
	if usdMicros == 0 {
		return 0, nil
	}
	num := new(big.Int).Mul(big.NewInt(usdMicros), big.NewInt(BundlePoolFullUnits))
	den := big.NewInt(modelAllowanceMicros)
	// Ceiling division: (num + den - 1) / den
	num.Add(num, new(big.Int).Sub(den, big.NewInt(1)))
	num.Quo(num, den)
	if !num.IsInt64() {
		return math.MaxInt64, nil
	}
	units := num.Int64()
	if units < 1 {
		units = 1
	}
	return units, nil
}

// OSSWindow5hCapUnits returns the shared OSS pool 5h rolling cap in normalized
// pool units (0 when Window5hBps == 0).
func (p BundleTierPolicy) OSSWindow5hCapUnits() int64 {
	if p.Window5hBps <= 0 {
		return 0
	}
	return (BundlePoolFullUnits * p.Window5hBps) / 10000
}

// OSSWindowWeeklyCapUnits returns the shared OSS pool weekly non-carryover cap
// in normalized pool units (0 when WindowWeeklyBps == 0).
func (p BundleTierPolicy) OSSWindowWeeklyCapUnits() int64 {
	if p.WindowWeeklyBps <= 0 {
		return 0
	}
	return (BundlePoolFullUnits * p.WindowWeeklyBps) / 10000
}

// allowedOSSVendorPrefixes are the only upstream vendor/provider prefixes that
// may appear before an OSS bundle model ID.
var allowedOSSVendorPrefixes = map[string]bool{
	"z-ai": true, "zai-org": true, "zhipu": true, "deepseek": true, "deepseek-ai": true,
	"moonshotai": true, "moonshot": true,
	"parasail": true, "nebius": true, "fireworks": true, "together": true, "deepinfra": true,
	"sglang": true, "sglang_dedicated": true, "oss": true,
}

var allowedFrontierVendorPrefixes = map[string]bool{
	"anthropic": true, "openai": true, "google": true, "gemini": true, "x-ai": true, "xai": true,
	"bedrock": true, "vertex": true,
}

// ClassifyBundleModel maps raw to its canonical BundleModelSpec. Any unknown,
// malformed, smuggled (e.g., "parasail/claude-opus-5.5" or variant-suffixed
// ":free"), or excluded modality model fails closed to BundleClassExcluded.
func ClassifyBundleModel(raw string) (BundleModelSpec, bool) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" || len(trimmed) > 200 || strings.ContainsAny(trimmed, " \t\r\n?#\\@") || strings.Contains(trimmed, "..") || strings.Contains(trimmed, "//") {
		return BundleModelSpec{CanonicalID: trimmed, Class: BundleClassExcluded}, false
	}
	lower := strings.ToLower(trimmed)

	// Explicitly excluded modalities (video, image, realtime audio, deep-research).
	for _, tok := range excludedModelTokens {
		if strings.Contains(lower, tok) {
			return BundleModelSpec{CanonicalID: lower, Class: BundleClassExcluded}, false
		}
	}

	// Refuse variant suffixes like ":free", ":nitro", ":extended" on bundle
	// admission so callers cannot confuse pricing or bypass tier pools.
	if strings.Contains(lower, ":") {
		return BundleModelSpec{CanonicalID: lower, Class: BundleClassExcluded}, false
	}

	// Exact or known alias lookup.
	if canonical, ok := bundleModelAliasIndex[lower]; ok {
		return bundleModels[canonical], true
	}

	// Single-prefix vendor check with strict anti-confusion verification:
	// an OSS provider prefix MUST NEVER carry a Frontier model, and a Frontier
	// provider prefix MUST NEVER smuggle an unknown model.
	if slash := strings.IndexByte(lower, '/'); slash > 0 && strings.LastIndexByte(lower, '/') == slash {
		prefix := lower[:slash]
		base := lower[slash+1:]
		if canonical, ok := bundleModelAliasIndex[base]; ok {
			spec := bundleModels[canonical]
			if IsOSSBundleClass(spec.Class) && allowedOSSVendorPrefixes[prefix] {
				return spec, true
			}
			if spec.Class == BundleClassFrontier && allowedFrontierVendorPrefixes[prefix] {
				return spec, true
			}
			// Prefix/class mismatch (e.g., "parasail/claude-opus-5.5") -> reject!
			return BundleModelSpec{CanonicalID: lower, Class: BundleClassExcluded}, false
		}
	}

	// Fail closed: any unknown model is excluded from bundle funding.
	return BundleModelSpec{CanonicalID: lower, Class: BundleClassExcluded}, false
}

// IsOSSBundleClass reports whether class is one of the 3 ZDR OSS bundle classes.
func IsOSSBundleClass(class BundleModelClass) bool {
	switch class {
	case BundleClassOSSFlash, BundleClassOSSFlagship, BundleClassOSSPremium:
		return true
	default:
		return false
	}
}

// IsBundleAutoModel reports whether requestedModel asks the gateway (or an
// upstream router like openrouter/auto) to choose a model automatically.
func IsBundleAutoModel(requestedModel string) bool {
	s := strings.ToLower(strings.TrimSpace(requestedModel))
	if s == "" {
		return false
	}
	switch s {
	case "auto", "agentcc/auto", "omega-default", "omega/auto", "openrouter/auto", "openrouter/auto-beta",
		"openrouter/pareto-code", "openrouter/bodybuilder", "typesafe/jev-router", "nvidia/switchyard":
		return true
	}
	if routerbilling.FamilyMember(s) {
		return true
	}
	return strings.HasSuffix(s, "/auto")
}

// ResolveAutoModel resolves auto / omega-default / openrouter/auto strictly
// within the policy's allowed model classes. It NEVER widens an OSS-only tier
// into Frontier or proprietary models.
func (p BundleTierPolicy) ResolveAutoModel(preference string, complexity int) (BundleModelSpec, error) {
	pref := strings.ToLower(strings.TrimSpace(preference))
	if p.AllowedClasses[BundleClassFrontier] {
		switch {
		case (pref == "cost" || complexity <= 10) && p.AllowedClasses[BundleClassOSSFlash]:
			return bundleModels["glm-5.3-flash"], nil
		case pref == "quality" || complexity > 25:
			return bundleModels["claude-opus-5.5"], nil
		case p.AllowedClasses[BundleClassOSSFlagship]:
			return bundleModels["glm-5.3"], nil
		default:
			return bundleModels["claude-opus-5.5"], nil
		}
	}
	if p.AllowedClasses[BundleClassOSSFlagship] || p.AllowedClasses[BundleClassOSSPremium] {
		switch {
		case (pref == "cost" || complexity <= 10) && p.AllowedClasses[BundleClassOSSFlash]:
			return bundleModels["glm-5.3-flash"], nil
		case pref == "quality" && complexity > 20 && p.AllowedClasses[BundleClassOSSPremium]:
			return bundleModels["glm-5.4"], nil
		case p.AllowedClasses[BundleClassOSSFlagship]:
			return bundleModels["glm-5.3"], nil
		default:
			return bundleModels["glm-5.4"], nil
		}
	}
	if p.AllowedClasses[BundleClassOSSFlash] {
		if pref == "quality" || complexity > 15 {
			return bundleModels["deepseek-v4.1-flash"], nil
		}
		return bundleModels["glm-5.3-flash"], nil
	}
	return BundleModelSpec{}, fmt.Errorf("%w: tier %q has no allowed auto model classes", ErrBundleModelNotInTier, p.Tier)
}

// SlowFallbackModel returns the canonical Flash OSS model for slow-lane fallback.
func SlowFallbackModel() BundleModelSpec {
	return bundleModels["glm-5.3-flash"]
}

// ---------------------------------------------------------------------------
// Worst-Case Pre-Flight Hold (aligned with routerbilling/hold.go)
// ---------------------------------------------------------------------------

// BundleHoldEstimate holds exact worst-case micro-USD reservations.
type BundleHoldEstimate struct {
	BundleHoldMicros   int64   // weighted by OffPeak / EvalFlex for user quota windows
	CampaignHoldMicros int64   // unweighted wholesale USD liability for global campaign caps
	WalletHoldMicros   int64   // unweighted USD liability if drawing from opt-in paid wallet
	FactorApplied      float64 // 1.0 or 0.5
}

// EstimateBundleHold computes the worst-case pre-flight hold using exact
// math/big.Rat decimal math aligned with routerbilling.Bound:
// inputRate = max(Prompt, CacheRead, CacheWrite), outputRate = max(Completion, Reasoning).
func EstimateBundleHold(spec BundleModelSpec, caps routerbilling.Caps, offPeak, evalFlex bool) (BundleHoldEstimate, error) {
	if spec.Class == BundleClassExcluded || caps.InputTokens < 0 || caps.InputTokens > 10_000_000 ||
		caps.MaxTokens <= 0 || caps.MaxTokens > BundleMaxOutputTokens || caps.N != 1 {
		return BundleHoldEstimate{}, ErrBundleHoldInvalid
	}
	inRate, err := maxRatDecimal(spec.PromptRateUSD, spec.CacheReadRateUSD, spec.CacheWriteRateUSD)
	if err != nil {
		return BundleHoldEstimate{}, fmt.Errorf("%w: %v", ErrBundleHoldInvalid, err)
	}
	outRate, err := maxRatDecimal(spec.CompletionRateUSD, spec.ReasoningRateUSD)
	if err != nil {
		return BundleHoldEstimate{}, fmt.Errorf("%w: %v", ErrBundleHoldInvalid, err)
	}
	totalUSD := new(big.Rat).Mul(inRate, big.NewRat(int64(caps.InputTokens), 1))
	totalUSD.Add(totalUSD, new(big.Rat).Mul(outRate, big.NewRat(int64(caps.MaxTokens*caps.N), 1)))

	unweighted, err := ratUSDToMicros(totalUSD)
	if err != nil || unweighted <= 0 {
		return BundleHoldEstimate{}, ErrBundleHoldInvalid
	}

	factor := effectiveBurnFactor(spec, offPeak, evalFlex)
	weighted := applyBurnFactorMicros(unweighted, factor)
	return BundleHoldEstimate{
		BundleHoldMicros:   weighted,
		CampaignHoldMicros: unweighted,
		WalletHoldMicros:   unweighted,
		FactorApplied:      factor,
	}, nil
}

// BundleNormalizedUsage is the canonical, cross-harness (Chat, Anthropic
// Messages, OpenAI Responses) token usage breakdown used for bundle settlement.
type BundleNormalizedUsage struct {
	InputTokens     int
	UncachedInput   int
	CachedInput     int
	CacheWriteInput int
	OutputTokens    int // non-reasoning completion tokens
	ReasoningTokens int
	HasUsage        bool
}

// NormalizeBundleUsage extracts uncached prompt, cache-read, cache-write,
// visible completion, and reasoning tokens from a provider Usage object across
// OpenAI Chat, Anthropic /v1/messages, and OpenAI /v1/responses dialects.
func NormalizeBundleUsage(u *models.Usage) BundleNormalizedUsage {
	if u == nil {
		return BundleNormalizedUsage{}
	}
	inTok := max(0, u.PromptTokens)
	outTok := max(0, u.CompletionTokens)

	// Parse nested details defensively in case ParseDetails() was not called yet.
	cachedTok := max(0, u.PromptDetails.CachedTokens)
	cacheWriteTok := max(0, u.PromptDetails.CacheWriteTokens)
	reasonTok := max(0, u.CompletionDetails.ReasoningTokens)

	if u.CacheCreationInputTokens > cacheWriteTok {
		cacheWriteTok = u.CacheCreationInputTokens
	}
	if u.CacheCreation != nil {
		splitSum := max(0, u.CacheCreation.FiveMinuteTokens) + max(0, u.CacheCreation.OneHourTokens)
		if splitSum > cacheWriteTok {
			cacheWriteTok = splitSum
		}
	}
	if u.PromptTokensDetails != nil && len(*u.PromptTokensDetails) > 0 {
		var det struct {
			CachedTokens             int `json:"cached_tokens"`
			CacheReadInputTokens     int `json:"cache_read_input_tokens"`
			CacheWriteTokens         int `json:"cache_write_tokens"`
			CacheCreationInputTokens int `json:"cache_creation_input_tokens"`
		}
		if json.Unmarshal(*u.PromptTokensDetails, &det) == nil {
			if det.CachedTokens > cachedTok {
				cachedTok = det.CachedTokens
			}
			if det.CacheReadInputTokens > cachedTok {
				cachedTok = det.CacheReadInputTokens
			}
			if det.CacheWriteTokens > cacheWriteTok {
				cacheWriteTok = det.CacheWriteTokens
			}
			if det.CacheCreationInputTokens > cacheWriteTok {
				cacheWriteTok = det.CacheCreationInputTokens
			}
		}
	}
	if u.CompletionTokensDetails != nil && len(*u.CompletionTokensDetails) > 0 {
		var det struct {
			ReasoningTokens int `json:"reasoning_tokens"`
		}
		if json.Unmarshal(*u.CompletionTokensDetails, &det) == nil && det.ReasoningTokens > reasonTok {
			reasonTok = det.ReasoningTokens
		}
	}
	if len(u.Extra) > 0 {
		for _, k := range []string{"cache_creation_input_tokens", "cache_write_tokens"} {
			if raw, ok := u.Extra[k]; ok {
				var v int
				if json.Unmarshal(raw, &v) == nil && v > cacheWriteTok {
					cacheWriteTok = v
				}
			}
		}
		for _, k := range []string{"cache_read_input_tokens", "cached_tokens"} {
			if raw, ok := u.Extra[k]; ok {
				var v int
				if json.Unmarshal(raw, &v) == nil && v > cachedTok {
					cachedTok = v
				}
			}
		}
		if raw, ok := u.Extra["reasoning_tokens"]; ok {
			var v int
			if json.Unmarshal(raw, &v) == nil && v > reasonTok {
				reasonTok = v
			}
		}
	}

	// Reconcile uncached prompt tokens without dropping or double-billing cache_write:
	// PromptTokens in canonical Usage includes cached + cache_write, except when
	// an upstream reports cache_write outside prompt_tokens.
	if cachedTok > inTok && inTok > 0 {
		cachedTok = inTok
	}
	uncachedInput := inTok - cachedTok - cacheWriteTok
	if uncachedInput < 0 {
		uncachedInput = 0
	}

	// Reconcile visible completion vs reasoning tokens:
	// OpenAI/Responses include reasoning_tokens inside completion_tokens;
	// if total_tokens proves reasoning was additive (or reasoning > completion),
	// keep visible completion separate so neither dimension is under-billed.
	visibleOut := outTok
	if reasonTok > 0 {
		additiveReasoning := (u.TotalTokens >= inTok+outTok+reasonTok) || (reasonTok > outTok)
		if !additiveReasoning {
			visibleOut = outTok - reasonTok
		}
	}

	hasUsage := inTok > 0 || cachedTok > 0 || cacheWriteTok > 0 || visibleOut > 0 || reasonTok > 0 || u.TotalTokens > 0
	return BundleNormalizedUsage{
		InputTokens:     uncachedInput + cachedTok + cacheWriteTok,
		UncachedInput:   uncachedInput,
		CachedInput:     cachedTok,
		CacheWriteInput: cacheWriteTok,
		OutputTokens:    visibleOut,
		ReasoningTokens: reasonTok,
		HasUsage:        hasUsage,
	}
}

// ComputeBundleSettlementNormalized calculates exact actual micros on completion
// or mid-stream disconnect across ALL token dimensions: uncached input,
// cache_read, cache_write, visible completion, and reasoning tokens.
func ComputeBundleSettlementNormalized(spec BundleModelSpec, u BundleNormalizedUsage, offPeak, evalFlex bool) (bundleMicros, campaignMicros, walletMicros int64, err error) {
	if u.UncachedInput < 0 || u.CachedInput < 0 || u.CacheWriteInput < 0 || u.OutputTokens < 0 || u.ReasoningTokens < 0 {
		return 0, 0, 0, ErrBundleHoldInvalid
	}
	promptRate, err := parseRatDecimal(spec.PromptRateUSD)
	if err != nil {
		return 0, 0, 0, err
	}
	cacheReadRate, err := parseRatDecimal(spec.CacheReadRateUSD)
	if err != nil {
		return 0, 0, 0, err
	}
	cacheWriteRate, err := parseRatDecimal(spec.CacheWriteRateUSD)
	if err != nil {
		return 0, 0, 0, err
	}
	if cacheWriteRate.Sign() == 0 {
		cacheWriteRate = promptRate
	}
	completionRate, err := parseRatDecimal(spec.CompletionRateUSD)
	if err != nil {
		return 0, 0, 0, err
	}
	reasoningRate, err := parseRatDecimal(spec.ReasoningRateUSD)
	if err != nil {
		return 0, 0, 0, err
	}
	if reasoningRate.Sign() == 0 {
		reasoningRate = completionRate
	}

	totalUSD := new(big.Rat).Mul(promptRate, big.NewRat(int64(u.UncachedInput), 1))
	totalUSD.Add(totalUSD, new(big.Rat).Mul(cacheReadRate, big.NewRat(int64(u.CachedInput), 1)))
	totalUSD.Add(totalUSD, new(big.Rat).Mul(cacheWriteRate, big.NewRat(int64(u.CacheWriteInput), 1)))
	totalUSD.Add(totalUSD, new(big.Rat).Mul(completionRate, big.NewRat(int64(u.OutputTokens), 1)))
	totalUSD.Add(totalUSD, new(big.Rat).Mul(reasoningRate, big.NewRat(int64(u.ReasoningTokens), 1)))

	unweighted, err := ratUSDToMicros(totalUSD)
	if err != nil {
		return 0, 0, 0, err
	}
	if unweighted == 0 {
		return 0, 0, 0, nil
	}
	factor := effectiveBurnFactor(spec, offPeak, evalFlex)
	weighted := applyBurnFactorMicros(unweighted, factor)
	return weighted, unweighted, unweighted, nil
}

// ComputeBundleSettlement calculates exact actual micros on completion or
// mid-stream disconnect (incorporating prompt-cache read discount and off-peak
// / eval-flex burn factor). For cache_write support, prefer
// ComputeBundleSettlementNormalized.
func ComputeBundleSettlement(spec BundleModelSpec, inputTokens, cachedInputTokens, outputTokens, reasoningTokens int, offPeak, evalFlex bool) (bundleMicros, campaignMicros, walletMicros int64, err error) {
	if inputTokens < 0 || cachedInputTokens < 0 || outputTokens < 0 || reasoningTokens < 0 {
		return 0, 0, 0, ErrBundleHoldInvalid
	}
	if cachedInputTokens > inputTokens {
		cachedInputTokens = inputTokens
	}
	return ComputeBundleSettlementNormalized(spec, BundleNormalizedUsage{
		InputTokens:     inputTokens,
		UncachedInput:   inputTokens - cachedInputTokens,
		CachedInput:     cachedInputTokens,
		OutputTokens:    outputTokens,
		ReasoningTokens: reasoningTokens,
		HasUsage:        inputTokens > 0 || outputTokens > 0 || reasoningTokens > 0,
	}, offPeak, evalFlex)
}

func effectiveBurnFactor(spec BundleModelSpec, offPeak, evalFlex bool) float64 {
	factor := 1.0
	if offPeak && spec.OffPeakFactor > 0 && spec.OffPeakFactor < factor {
		factor = spec.OffPeakFactor
	}
	if evalFlex && spec.EvalFlexFactor > 0 && spec.EvalFlexFactor < factor {
		factor = spec.EvalFlexFactor
	}
	return factor
}

func applyBurnFactorMicros(micros int64, factor float64) int64 {
	if micros <= 0 {
		return 0
	}
	if factor >= 1.0 {
		return micros
	}
	// Exact ceiling for 0.5x (or arbitrary factor in (0,1)): never rounds a positive
	// cost down to 0.
	if factor == 0.5 {
		res := (micros + 1) / 2
		if res < 1 {
			return 1
		}
		return res
	}
	r := new(big.Rat).SetFloat64(factor)
	if r == nil || r.Sign() <= 0 {
		return micros
	}
	prod := new(big.Rat).Mul(big.NewRat(micros, 1), r)
	n := new(big.Int).Add(prod.Num(), new(big.Int).Sub(prod.Denom(), big.NewInt(1)))
	n.Quo(n, prod.Denom())
	if !n.IsInt64() || n.Int64() < 1 {
		return 1
	}
	return n.Int64()
}

func parseRatDecimal(s string) (*big.Rat, error) {
	s = strings.TrimSpace(s)
	if s == "" {
		return new(big.Rat), nil
	}
	r, ok := new(big.Rat).SetString(s)
	if !ok || r.Sign() < 0 {
		return nil, fmt.Errorf("invalid decimal rate %q", s)
	}
	return r, nil
}

func maxRatDecimal(vals ...string) (*big.Rat, error) {
	best := new(big.Rat)
	for _, s := range vals {
		r, err := parseRatDecimal(s)
		if err != nil {
			return nil, err
		}
		if r.Cmp(best) > 0 {
			best = r
		}
	}
	return best, nil
}

func ratUSDToMicros(usd *big.Rat) (int64, error) {
	scaled := new(big.Rat).Mul(usd, big.NewRat(1_000_000, 1))
	// Round half-up to match routerbilling/amount.go
	n := new(big.Int).Mul(scaled.Num(), big.NewInt(2))
	n.Add(n, scaled.Denom())
	n.Quo(n, new(big.Int).Mul(scaled.Denom(), big.NewInt(2)))
	if n.Sign() < 0 || !n.IsInt64() {
		return 0, ErrBundleHoldInvalid
	}
	return n.Int64(), nil
}

// ---------------------------------------------------------------------------
// Payload Clamps & Endpoint Exclusions
// ---------------------------------------------------------------------------

// BundleClampResult reports the effective clamped limits applied to a request.
type BundleClampResult struct {
	N                int
	MaxTokens        int
	ContextTokens    int
	ClampedN         bool
	ClampedMaxTokens bool
}

// ClampChatRequest enforces mandatory bundle payload bounds in place:
//   - forces n = 1 (and strips best_of / extra n)
//   - caps max_tokens & max_completion_tokens <= MaxOutputTokens (or SlowFallbackMaxOutput),
//     setting an explicit upper bound when omitted so pre-flight holds are exact
//   - rejects prompt context > MaxContextTokens when configured
func (p BundleTierPolicy) ClampChatRequest(slowFallback bool, req *models.ChatCompletionRequest, estimatedInputTokens int) (BundleClampResult, error) {
	if req == nil {
		return BundleClampResult{}, ErrBundleHoldInvalid
	}
	if p.MaxContextTokens > 0 && estimatedInputTokens > p.MaxContextTokens {
		return BundleClampResult{}, fmt.Errorf("%w: estimated %d tokens > %d limit", ErrBundleContextExceeded, estimatedInputTokens, p.MaxContextTokens)
	}

	outCap := p.MaxOutputTokens
	if outCap <= 0 {
		outCap = BundleMaxOutputTokens
	}
	if slowFallback {
		outCap = p.SlowFallbackMaxOutput
		if outCap <= 0 {
			outCap = BundleSlowFallbackMaxTokens
		}
	}

	res := BundleClampResult{
		N:             1,
		ContextTokens: estimatedInputTokens,
	}

	// Force n = 1 and strip best_of / extra n smuggling.
	if req.N == nil || *req.N != 1 {
		if req.N != nil && *req.N != 1 {
			res.ClampedN = true
		}
		one := 1
		req.N = &one
	}
	if req.Extra != nil {
		if _, ok := req.Extra["n"]; ok {
			delete(req.Extra, "n")
			res.ClampedN = true
		}
		if _, ok := req.Extra["best_of"]; ok {
			delete(req.Extra, "best_of")
			res.ClampedN = true
		}
		delete(req.Extra, "max_output_tokens")
	}

	effectiveOut := 0
	if req.MaxCompletionTokens != nil && *req.MaxCompletionTokens > 0 {
		effectiveOut = *req.MaxCompletionTokens
		if effectiveOut > outCap {
			v := outCap
			req.MaxCompletionTokens = &v
			effectiveOut = outCap
			res.ClampedMaxTokens = true
		}
	}
	if req.MaxTokens != nil && *req.MaxTokens > 0 {
		if *req.MaxTokens > outCap {
			v := outCap
			req.MaxTokens = &v
			res.ClampedMaxTokens = true
		}
		if effectiveOut == 0 || *req.MaxTokens < effectiveOut {
			effectiveOut = *req.MaxTokens
		}
	}
	if effectiveOut == 0 {
		v := outCap
		req.MaxTokens = &v
		effectiveOut = outCap
	} else {
		// Equalize dual max-token fields so an upstream honoring the larger
		// field cannot generate beyond the pre-flight hold sized on effectiveOut.
		if req.MaxCompletionTokens != nil && *req.MaxCompletionTokens > effectiveOut {
			v := effectiveOut
			req.MaxCompletionTokens = &v
			res.ClampedMaxTokens = true
		}
		if req.MaxTokens != nil && *req.MaxTokens > effectiveOut {
			v := effectiveOut
			req.MaxTokens = &v
			res.ClampedMaxTokens = true
		}
	}
	res.MaxTokens = effectiveOut
	return res, nil
}

// CheckBundleEndpointAllowed enforces fail-closed endpoint admission for bundle
// funding: OpenAI Chat Completions (/v1/chat/completions), Anthropic Messages
// (/v1/messages for Claude Code), and OpenAI Responses (/v1/responses for Codex
// CLI) are admitted through the same bundle quota engine. Legacy /v1/completions,
// /v1/embeddings, /v1/rerank, /v1/messages/count_tokens, /v1beta/*, audio,
// image, video, and realtime endpoints are strictly refused.
func CheckBundleEndpointAllowed(path, endpointType string) error {
	p := strings.ToLower(strings.TrimSpace(path))
	et := strings.ToLower(strings.TrimSpace(endpointType))
	if et != "" {
		switch et {
		case "chat", "anthropic_messages", "responses":
		default:
			return fmt.Errorf("%w: endpoint_type %q", ErrBundleEndpointExcluded, et)
		}
	}
	if p != "" {
		switch p {
		case "/v1/chat/completions", "/v1/messages", "/v1/responses":
		default:
			return fmt.Errorf("%w: path %q", ErrBundleEndpointExcluded, p)
		}
	}
	return nil
}

// ---------------------------------------------------------------------------
// Surface, Static Key, Billing Mode & Datacenter ASN/CIDR Gate
// ---------------------------------------------------------------------------

// BundleCallerAuth captures trusted authentication facts for bundle admission.
// These MUST be populated exclusively from authenticated credentials / verified
// fe1 envelopes, never from untrusted caller metadata or headers.
type BundleCallerAuth struct {
	Tier                   BundleTier
	IsPromo                bool
	AuthMethod             string // "static_api_key", "tui_jwt", "fe1_envelope"
	Surface                string // "omega_tui", "omega_eval", "console", "api"
	ClientIP               string
	ClientASN              uint32
	HasVerifiedFE1Envelope bool
	BillingMode            keyscope.BillingMode
	BillingModeSet         bool
	AccountAgeDays         int
	EvalFlex               bool
	Interactive            bool
}

// CheckSurfaceAndKey enforces:
//  1. Invalid platform billing_mode fails closed.
//  2. Raw static API keys are strictly blocked when policy.AllowStaticAPIKey is false.
//  3. Datacenter ASN/CIDR gate blocks cloud/hosting IPs on non-static-key interactive
//     tiers, bypassed ONLY for cryptographically verified internal fe1 envelopes.
func (p BundleTierPolicy) CheckSurfaceAndKey(caller BundleCallerAuth, dcGate *DatacenterIPGate) error {
	if caller.BillingModeSet && !caller.BillingMode.Valid() {
		return fmt.Errorf("%w: %q", ErrInvalidBillingMode, caller.BillingMode.String())
	}
	if !p.AllowStaticAPIKey && caller.AuthMethod == "static_api_key" && !caller.HasVerifiedFE1Envelope {
		return fmt.Errorf("%w: tier=%s promo=%v", ErrStaticKeyBlockedOnFreeTier, p.Tier, p.IsPromo)
	}
	if !p.AllowStaticAPIKey && dcGate != nil {
		if err := dcGate.Check(caller.ClientIP, caller.ClientASN, caller.HasVerifiedFE1Envelope); err != nil {
			return err
		}
	}
	return nil
}

// defaultDatacenterCIDRs covers major cloud/hosting IPv4 blocks commonly used
// by headless scraper/farm bots against free tiers. Operators can extend this
// list via routing.oss_bundle.datacenter_cidrs.
var defaultDatacenterCIDRs = []string{
	// AWS EC2 major ranges
	"3.0.0.0/8",
	"13.32.0.0/11",
	"18.128.0.0/9",
	"52.0.0.0/10",
	"54.64.0.0/10",
	// Google Cloud Platform
	"34.64.0.0/10",
	"35.184.0.0/13",
	"35.192.0.0/12",
	// Microsoft Azure
	"20.0.0.0/10",
	"40.64.0.0/10",
	// DigitalOcean / Hetzner / OVH / Vultr
	"104.131.0.0/16",
	"134.209.0.0/16",
	"138.68.0.0/16",
	"159.65.0.0/16",
	"165.227.0.0/16",
	"95.216.0.0/16",
	"135.181.0.0/16",
	"51.38.0.0/16",
	"45.32.0.0/16",
}

// defaultDatacenterASNs covers major cloud/hosting ASNs.
var defaultDatacenterASNs = []uint32{
	16509,  // Amazon AWS
	14618,  // Amazon AWS
	15169,  // Google Cloud
	396982, // Google Cloud
	8075,   // Microsoft Azure
	14061,  // DigitalOcean
	24940,  // Hetzner
	16276,  // OVH
	20473,  // Vultr / Choopa
	63949,  // Akamai / Linode
	31898,  // Oracle Cloud
}

// DatacenterIPGate blocks datacenter/cloud IPs and ASNs on free interactive TUI
// tokens, while bypassing exclusively for internal signed fe1 Console/Eval envelopes.
type DatacenterIPGate struct {
	prefixes []netip.Prefix
	asns     map[uint32]bool
}

// NewDatacenterIPGate builds a gate preloaded with major cloud CIDRs/ASNs plus
// any operator-supplied extra CIDRs and ASNs.
func NewDatacenterIPGate(extraCIDRs []string, extraASNs []uint32) (*DatacenterIPGate, error) {
	g := &DatacenterIPGate{
		asns: make(map[uint32]bool, len(defaultDatacenterASNs)+len(extraASNs)),
	}
	for _, asn := range defaultDatacenterASNs {
		g.asns[asn] = true
	}
	for _, asn := range extraASNs {
		if asn > 0 {
			g.asns[asn] = true
		}
	}
	allCIDRs := append(append([]string(nil), defaultDatacenterCIDRs...), extraCIDRs...)
	for _, raw := range allCIDRs {
		raw = strings.TrimSpace(raw)
		if raw == "" {
			continue
		}
		pfx, err := netip.ParsePrefix(raw)
		if err != nil {
			return nil, fmt.Errorf("invalid datacenter CIDR %q: %w", raw, err)
		}
		g.prefixes = append(g.prefixes, pfx)
	}
	return g, nil
}

// IsDatacenterIP reports whether ipStr matches a blocked datacenter CIDR.
// Handles plain IPv4/IPv6, IPv4-mapped IPv6 (::ffff:a.b.c.d), bracketed IPv6,
// and host:port strings so callers passing RemoteAddr cannot bypass checks.
func (g *DatacenterIPGate) IsDatacenterIP(ipStr string) bool {
	if g == nil {
		return false
	}
	raw := strings.TrimSpace(ipStr)
	if raw == "" {
		return false
	}
	var addr netip.Addr
	if ap, err := netip.ParseAddrPort(raw); err == nil {
		addr = ap.Addr()
	} else {
		raw = strings.TrimPrefix(strings.TrimSuffix(raw, "]"), "[")
		parsed, err := netip.ParseAddr(raw)
		if err != nil {
			return false
		}
		addr = parsed
	}
	addr = addr.Unmap()
	for _, pfx := range g.prefixes {
		if pfx.Contains(addr) {
			return true
		}
	}
	return false
}

// Check enforces the datacenter ASN/CIDR block unless hasVerifiedFE1 is true.
func (g *DatacenterIPGate) Check(ipStr string, asn uint32, hasVerifiedFE1 bool) error {
	if g == nil || hasVerifiedFE1 {
		return nil
	}
	if asn > 0 && g.asns[asn] {
		return fmt.Errorf("%w: ASN %d", ErrDatacenterIPBlocked, asn)
	}
	if g.IsDatacenterIP(ipStr) {
		return fmt.Errorf("%w: IP %s", ErrDatacenterIPBlocked, ipStr)
	}
	return nil
}

// ---------------------------------------------------------------------------
// Weekly Non-Carryover Tranche Windows
// ---------------------------------------------------------------------------

func lastValidPromoTranche(tranches []BundlePromoTranche) (BundlePromoTranche, bool) {
	var last BundlePromoTranche
	found := false
	for _, tr := range tranches {
		if tr.ID == "" || !tr.End.After(tr.Start) {
			continue
		}
		if !found || tr.End.UTC().After(last.End.UTC()) {
			last = BundlePromoTranche{
				ID:    tr.ID,
				Start: tr.Start.UTC(),
				End:   tr.End.UTC(),
			}
			found = true
		}
	}
	return last, found
}

// LastPromoTrancheEnd returns the latest UTC end timestamp among valid
// configured promotional tranches.
func LastPromoTrancheEnd(tranches []BundlePromoTranche) (time.Time, bool) {
	last, ok := lastValidPromoTranche(tranches)
	if !ok {
		return time.Time{}, false
	}
	return last.End.UTC(), true
}

// BundleWeekWindowForScheduleWithExpiry returns the epoch-scoped non-carryover
// weekly tranche identifier ("<window>:promo" vs "<window>:paid") and exact UTC
// reset timestamp for now.
//
// When isPromo is true and now is inside or past the final configured tranche
// (e.g., an extended promotional campaign), it stays pinned to
// "<lastTranche.ID>:promo" instead of falling back to ISO-week buckets so no
// fresh weekly allowance is granted, and resets at max(lastTranche.End, effectivePromoExpiry).
func BundleWeekWindowForScheduleWithExpiry(now time.Time, isPromo bool, tranches []BundlePromoTranche, effectivePromoExpiry time.Time) (string, time.Time) {
	u := now.UTC()
	epoch := "paid"
	if isPromo {
		epoch = "promo"
		last, hasLast := lastValidPromoTranche(tranches)
		for _, tr := range tranches {
			if tr.ID != "" && !u.Before(tr.Start.UTC()) && u.Before(tr.End.UTC()) {
				resetsAt := tr.End.UTC()
				if hasLast && resetsAt.Equal(last.End.UTC()) && !effectivePromoExpiry.IsZero() && effectivePromoExpiry.UTC().After(resetsAt) {
					resetsAt = effectivePromoExpiry.UTC()
				}
				return fmt.Sprintf("%s:promo", tr.ID), resetsAt
			}
		}
		if hasLast && !u.Before(last.End.UTC()) {
			resetsAt := last.End.UTC()
			if !effectivePromoExpiry.IsZero() && effectivePromoExpiry.UTC().After(resetsAt) {
				resetsAt = effectivePromoExpiry.UTC()
			}
			return fmt.Sprintf("%s:promo", last.ID), resetsAt
		}
	}
	offset := (int(u.Weekday()) + 6) % 7 // days since Monday
	mon := time.Date(u.Year(), u.Month(), u.Day()-offset, 0, 0, 0, 0, time.UTC)
	return fmt.Sprintf("week-%04d-%02d-%02d:%s", mon.Year(), mon.Month(), mon.Day(), epoch), mon.AddDate(0, 0, 7)
}

// BundleWeekWindowForSchedule returns the epoch-scoped non-carryover weekly
// tranche identifier ("<window>:promo" vs "<window>:paid") and exact UTC reset
// timestamp for now, so promotional weekly spend NEVER collides with or blocks
// a paid week.
//
// When isPromo is true and now falls within an operator-configured tranche
// [tranche.Start, tranche.End), returns "<tranche.ID>:promo" and tranche.End.
// When now is at or after the final configured tranche's End, stays pinned to
// "<lastTranche.ID>:promo". Otherwise returns the standard ISO Monday UTC week
// "week-YYYY-MM-DD:<epoch>" and the exact next Monday 00:00:00Z reset timestamp.
func BundleWeekWindowForSchedule(now time.Time, isPromo bool, tranches []BundlePromoTranche) (string, time.Time) {
	return BundleWeekWindowForScheduleWithExpiry(now, isPromo, tranches, time.Time{})
}

// BundlePeriodKeyForSchedule returns the monthly period & epoch scope key
// "<YYYY-MM>:<epoch>". When isPromo is true and now has passed the final
// configured tranche's End, it stays pinned to BundlePeriodKey(lastTranche.Start, true)
// so extending a promo across a month boundary never grants a fresh monthly allowance.
func BundlePeriodKeyForSchedule(now time.Time, isPromo bool, tranches []BundlePromoTranche) string {
	if isPromo {
		if last, ok := lastValidPromoTranche(tranches); ok && !now.UTC().Before(last.End.UTC()) {
			return BundlePeriodKey(last.Start, true)
		}
	}
	return BundlePeriodKey(now, isPromo)
}

// BundleWeekTrancheWindow returns the epoch-scoped standard ISO Monday UTC week
// identifier ("week-YYYY-MM-DD:<promo|paid>") and next Monday 00:00:00Z reset.
// For custom promotional tranche windows, use BundleWeekWindowForSchedule with
// operator-configured tranches.
func BundleWeekTrancheWindow(now time.Time, isPromo bool) (string, time.Time) {
	return BundleWeekWindowForSchedule(now, isPromo, nil)
}

// BundlePeriodKey returns the monthly period & epoch scope key "<YYYY-MM>:<epoch>"
// ("promo" vs "paid") so monthly caps reset cleanly on the 1st of every month
// and promotional spend NEVER carries over to block a paid subscription.
func BundlePeriodKey(now time.Time, isPromo bool) string {
	u := now.UTC()
	epoch := "paid"
	if isPromo {
		epoch = "promo"
	}
	return fmt.Sprintf("%04d-%02d:%s", u.Year(), u.Month(), epoch)
}

// BundleWeekTrancheKey returns the non-carryover weekly tranche identifier for now.
func BundleWeekTrancheKey(now time.Time, isPromo bool) string {
	key, _ := BundleWeekTrancheWindow(now, isPromo)
	return key
}
