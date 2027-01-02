package config

import (
	"bytes"
	"context"
	"crypto/rsa"
	"crypto/x509"
	"encoding/pem"
	"errors"
	"fmt"
	"log/slog"
	"maps"
	"math"
	"net"
	"net/http"
	"net/url"
	"os"
	"path"
	"regexp"
	"runtime"
	"runtime/debug"
	"slices"
	"strconv"
	"strings"
	"time"

	video "github.com/futureagi/agentcc-gateway/internal/providers/video"
	"github.com/futureagi/agentcc-gateway/internal/video/capability"
	"github.com/futureagi/agentcc-gateway/internal/video/tariff"
	"gopkg.in/yaml.v3"
)

// Config is the top-level gateway configuration.
type Config struct {
	deploymentProfile      string
	internalBackendKey     string
	hostedOneKeyActivation bool
	mcpEnabledSet          bool
	authEnabledSet         bool
	// Hosted qualification inputs (qualification.go); operator env only.
	hostedMCPQualification, hostedToolsQualification, deploymentEnvironment string
	// internalAPIKey is AGENTCC_INTERNAL_API_KEY as the environment gives it,
	// for validateInternalAPIKey (internalBackendKey is read under hosted only).
	// internalAPIKeySet says whether the variable is in the environment at
	// all: set to "" is refused, unset is not.
	internalAPIKey    string
	internalAPIKeySet bool

	Video         VideoConfig               `yaml:"video" json:"video"`
	Server        ServerConfig              `yaml:"server" json:"server"`
	Providers     map[string]ProviderConfig `yaml:"providers" json:"providers"`
	ModelMap      map[string]string         `yaml:"model_map" json:"model_map"`
	Auth          AuthConfig                `yaml:"auth" json:"auth"`
	LicenseAuth   LicenseAuthConfig         `yaml:"license_auth" json:"license_auth"`
	CostTracking  CostTrackingConfig        `yaml:"cost_tracking" json:"cost_tracking"`
	RateLimiting  RateLimitConfig           `yaml:"rate_limiting" json:"rate_limiting"`
	Cache         CacheConfig               `yaml:"cache" json:"cache"`
	Logging       LoggingConfig             `yaml:"logging" json:"logging"`
	Guardrails    GuardrailsConfig          `yaml:"guardrails" json:"guardrails"`
	Routing       RoutingConfig             `yaml:"routing" json:"routing"`
	RBAC          RBACConfig                `yaml:"rbac" json:"rbac"`
	Budgets       BudgetsConfig             `yaml:"budgets" json:"budgets"`
	Batches       BatchesConfig             `yaml:"batches" json:"batches"`
	Audit         AuditConfig               `yaml:"audit" json:"audit"`
	OTel          OTelConfig                `yaml:"otel" json:"otel"`
	Prometheus    PrometheusConfig          `yaml:"prometheus" json:"prometheus"`
	Alerting      AlertingConfig            `yaml:"alerting" json:"alerting"`
	Admin         AdminConfig               `yaml:"admin" json:"admin"`
	ModelDatabase ModelDatabaseConfig       `yaml:"model_database" json:"model_database"`
	IPACL         IPACLConfig               `yaml:"ip_acl" json:"ip_acl"`
	Secrets       SecretsConfig             `yaml:"secrets" json:"secrets"`
	Privacy       PrivacyConfig             `yaml:"privacy" json:"privacy"`
	ToolPolicy    ToolPolicyConfig          `yaml:"tool_policy" json:"tool_policy"`
	Cluster       ClusterConfig             `yaml:"cluster" json:"cluster"`
	Edge          EdgeConfig                `yaml:"edge" json:"edge"`
	ControlPlane  ControlPlaneConfig        `yaml:"control_plane" json:"control_plane"`
	OrgProviders  OrgProvidersConfig        `yaml:"org_providers" json:"org_providers"`
	CORS          CORSConfig                `yaml:"cors" json:"cors"`
	Assistants    AssistantsConfig          `yaml:"assistants" json:"assistants"`
	MCP           MCPConfig                 `yaml:"mcp" json:"mcp"`
	A2A           A2AConfig                 `yaml:"a2a" json:"a2a"`
	Redis         RedisStateConfig          `yaml:"redis" json:"redis"`
	StateDir      StateDirConfig            `yaml:"state_dir" json:"state_dir"`
	Managed       ManagedConfig             `yaml:"managed" json:"managed"`
	Catalog       CatalogConfig             `yaml:"catalog" json:"catalog"`
	Generations   GenerationsConfig         `yaml:"generations" json:"generations"`
	Idempotency   IdempotencyConfig         `yaml:"idempotency" json:"idempotency"`
	Capabilities  CapabilitiesConfig        `yaml:"capabilities" json:"capabilities"`
	RuntimeTokens RuntimeTokensConfig       `yaml:"runtime_tokens" json:"runtime_tokens"`
	Tools         ToolsConfig               `yaml:"tools" json:"tools"`
	Connectors    ConnectorsConfig          `yaml:"connectors" json:"connectors"`
	Runs          RunsConfig                `yaml:"runs" json:"runs"`
	Identity      IdentityConfig            `yaml:"identity" json:"identity"`
	Security      SecurityConfig            `yaml:"security" json:"security"`
	Responses     ResponsesConfig           `yaml:"responses" json:"responses"`
	Telemetry     TelemetryConfig           `yaml:"telemetry" json:"telemetry"`
	Async         AsyncConfig               `yaml:"async" json:"async"`

	PublicPriceFeed PublicPriceFeedConfig `yaml:"public_price_feed" json:"public_price_feed"`

	// ProviderDefaults applies to every provider entry that leaves the
	// setting unset, an org's own instances included.
	ProviderDefaults ProviderDefaultsConfig `yaml:"provider_defaults" json:"provider_defaults"`
}

// PublicPriceFeedConfig is an operator-only, startup publication setting.
// The zero value is disabled with no allowed sources. It neither enables
// providers nor changes account entitlements. Source reuse approval (including
// OpenRouter IDs/endpoint fields) must precede any public enablement.
// Reloading routing does not change this publication allowlist: restart to apply.
// The authenticated GET /-/config reports the startup values in effect.
type PublicPriceFeedConfig struct {
	Enabled bool                `yaml:"enabled" json:"enabled"`
	Sources []PublicPriceSource `yaml:"sources" json:"sources"`
}

// PublicPriceSource allows one exact global provider/source pair, not a glob,
// tenant provider, org price override or credential-bearing provider config.
type PublicPriceSource struct {
	ProviderID    string `yaml:"provider_id" json:"provider_id"`
	CatalogSource string `yaml:"catalog_source" json:"catalog_source"`
}

// ProviderDefaultsConfig holds the gateway-wide defaults of provider entries.
type ProviderDefaultsConfig struct {
	// QueueTimeout is the queue wait of every provider entry whose own
	// queue_timeout is unset: the longest a call waits for a free upstream
	// slot before it is refused with 503 provider_busy. Unset (0): 5s.
	QueueTimeout time.Duration `yaml:"queue_timeout" json:"queue_timeout"`
}

// AsyncConfig bounds async inference (x-agentcc-async: true). Every org's
// jobs share one pool of workers; these limits keep one org from holding
// it. A zero field takes its default.
type AsyncConfig struct {
	// MaxWorkers is how many jobs run at once, across all orgs. Default 10.
	MaxWorkers int `yaml:"max_workers" json:"max_workers"`
	// MaxWorkersPerOrg is how many of them one org's jobs may hold at once.
	// Default half of max_workers (at least 1). A single-tenant gateway can
	// set it to max_workers to let its one org use every worker.
	MaxWorkersPerOrg int `yaml:"max_workers_per_org" json:"max_workers_per_org"`
	// MaxJobTimeout is the longest one job may run. A request's timeout
	// header and its org's config can shorten a job, never lengthen it past
	// this. Default: the longest timeout this config gives a request or a
	// provider (server.default_request_timeout, routing.model_timeouts,
	// providers.*.default_timeout), read at startup.
	MaxJobTimeout time.Duration `yaml:"max_job_timeout" json:"max_job_timeout"`
}

// ManagedConfig governs the providers FutureAGI supplies the credentials for
// (providers with managed: true). An org opts in through its org config; the
// requests those providers serve are billed to the org at upstream cost plus
// MarkupPercent.
type ManagedConfig struct {
	// CatalogueFamilies is a restart-only operator opt-in. Empty keeps CAT-2
	// off; [cat2] enables its exact catalogue families, never mixed token chains.
	CatalogueFamilies []string `yaml:"catalogue_families" json:"catalogue_families"`
	// MarkupPercent is added to the upstream cost of every managed request:
	// 0, the default, passes provider list prices through unchanged; 5 bills
	// $1.05 for $1.00 of upstream spend. Hosted deployments refuse values
	// above 0. BYOK requests carry none.
	MarkupPercent float64 `yaml:"markup_percent" json:"markup_percent"`
	// ToolMarkupPercent is the markup on FutureAGI-supplied managed tool
	// calls: 0, the default, bills the card's vendor list price (owner default
	// D1); -1 inherits MarkupPercent. Read it through ToolMarkupBps.
	ToolMarkupPercent float64 `yaml:"tool_markup_percent" json:"tool_markup_percent"`
	// ToolSettlementEmit gates managed tool settlement records reaching the
	// outbox. Unset reads as true (read it through ToolSettlementEmitEnabled).
	ToolSettlementEmit *bool `yaml:"tool_settlement_emit" json:"tool_settlement_emit"`

	// RequireCredits refuses a managed request with 402 unless the org has a
	// positive managed-credit balance, so nobody spends FutureAGI's upstream
	// credit without having paid for it first.
	RequireCredits bool `yaml:"require_credits" json:"require_credits"`
	// GrantOnlyCredits defaults false so hosted deployments retain Settings >
	// Billing guidance when this setting is omitted. Bundled Standalone configs
	// explicitly set true: without cloud checkout, an operator grants credit.
	GrantOnlyCredits bool `yaml:"grant_only_credits" json:"grant_only_credits"`

	// MixedBillingChains lets one request's attempts change billing mode: a
	// model fallback, auto runner-up, models[] or Messages fallbacks[] entry,
	// failover or retry that moves a request from Future AGI credits
	// (managed) to the org's own key (byok), or back. Off by default: such a
	// hop is skipped before it is priced, held or sent (counted in the
	// request's skipped-hop record with its billing mode, apart from its
	// attempts, so it never displaces the attempt that serves) and the chain
	// goes on with its next candidate in the first attempt's mode. The
	// traffic mirror follows the same rule and never targets a managed
	// provider, whatever this says. Managed-to-managed and byok-to-byok
	// chains are unaffected. Read at startup. Hosted one-key activation
	// (AGENTCC_HOSTED_ONEKEY_ACTIVATION, validateHosted) refuses true.
	MixedBillingChains bool `yaml:"mixed_billing_chains" json:"mixed_billing_chains"`

	// CatalogRefresh is how often each managed provider's live model catalog
	// is re-fetched. 0 keeps the snapshot bundled with the gateway.
	CatalogRefresh time.Duration `yaml:"catalog_refresh" json:"catalog_refresh"`

	// RequireRedis makes managed billing fail closed: managed traffic gets
	// 503 managed_billing_unavailable whenever Redis is unavailable.
	// Only tests turn it off, for the in-memory ledger.
	RequireRedis bool `yaml:"require_redis" json:"require_redis"`
	// HoldTTL is how long a credit hold lives before RESERVE sweeps it.
	HoldTTL time.Duration `yaml:"hold_ttl" json:"hold_ttl"`
	// DefaultMaxOutputTokens is the output limit a call on Future AGI credits
	// that sets none is held for and sent with, at most the model's own
	// maximum. When its hold is more than a quarter of the free balance, the
	// call steps down to 16,384 tokens and then to ReserveDefaultOutputTokens.
	// 0 sends no limit and holds for ReserveDefaultOutputTokens, as does a
	// prompt that leaves too little of the context.
	DefaultMaxOutputTokens int `yaml:"default_max_output_tokens" json:"default_max_output_tokens"`
	// ReserveDefaultOutputTokens is the output a budget's hold and the spend
	// guard assume when the request sets no max_tokens, and the least a credit
	// hold does.
	ReserveDefaultOutputTokens int `yaml:"reserve_default_output_tokens" json:"reserve_default_output_tokens"`
	// UnpricedReserveUSD is held for a managed model with no price.
	UnpricedReserveUSD float64 `yaml:"unpriced_reserve_usd" json:"unpriced_reserve_usd"`
	// MaxOverdraftUSD is how far below zero a new hold may take a balance. A
	// call that has run is charged its full cost, also below that.
	MaxOverdraftUSD float64 `yaml:"max_overdraft_usd" json:"max_overdraft_usd"`
	// SpendGuard is the gateway-wide spend guard; an org's own
	// managed_models.spend_guard can only tighten it (the stricter non-zero
	// value of each cap wins). DefaultConfig caps it, so one stolen card
	// cannot run up unbounded managed spend.
	SpendGuard SpendGuardConfig `yaml:"spend_guard" json:"spend_guard"`

	// StoppedStreams is how a stream on credits that ended before the provider
	// reported its cost waits for that cost.
	StoppedStreams StoppedStreamsConfig `yaml:"stopped_streams" json:"stopped_streams"`

	// UpstreamKeyMode chooses the upstream credential for managed traffic:
	// "shared" (the provider's own key), "per_org" (the org's pushed key; a
	// missing one is 503 managed_upstream_key_missing) or
	// "per_org_with_shared_fallback".
	UpstreamKeyMode string `yaml:"upstream_key_mode" json:"upstream_key_mode"`
	// UpstreamUserHashKey keys the HMAC of the org id sent upstream as
	// `user` on managed attempts (env AGENTCC_MANAGED_USER_HASH_KEY).
	UpstreamUserHashKey string `yaml:"upstream_user_hash_key" json:"-"`
	// AccountMissingRetryAfter is the Retry-After of the 503 an opted-in org
	// gets while its credit account has not been pushed yet.
	AccountMissingRetryAfter time.Duration `yaml:"account_missing_retry_after" json:"account_missing_retry_after"`
	// ProcessingFeeBps estimates card processing as a share of billed
	// revenue, for landed cost: 2.9% + $0.30 on a $105 top-up
	// is about 3.19%.
	ProcessingFeeBps int `yaml:"processing_fee_bps" json:"processing_fee_bps"`
}

// StoppedStreamsConfig is managed.stopped_streams.
type StoppedStreamsConfig struct {
	// CostLookups are the times after the end of the stream at which the gateway asks
	// the provider for the cost. The last one is the time after which the last lookup
	// is made. That lookup is later when many streams wait or when the provider asks
	// for fewer lookups. An empty list charges the stream at once, without the
	// provider's cost.
	CostLookups []time.Duration `yaml:"cost_lookups" json:"cost_lookups"`
	// MaxPending is how many streams may wait, over all replicas. One more is charged
	// at once.
	MaxPending int `yaml:"max_pending" json:"max_pending"`
	// MaxPendingPerOrg is how many streams of one organization may wait.
	MaxPendingPerOrg int `yaml:"max_pending_per_org" json:"max_pending_per_org"`
	// MaxLookups is how many costs one replica asks for at the same time.
	MaxLookups int `yaml:"max_lookups" json:"max_lookups"`
}

// MaxStoppedStreamWait is the most that the last of CostLookups can be: the stream
// keeps its credit hold until then.
const MaxStoppedStreamWait = time.Hour

func (s StoppedStreamsConfig) validate() error {
	var last time.Duration
	for _, after := range s.CostLookups {
		if after <= last || after > MaxStoppedStreamWait {
			return fmt.Errorf("managed.stopped_streams.cost_lookups must be positive, in rising order and at most %s; got %v", MaxStoppedStreamWait, s.CostLookups)
		}
		last = after
	}
	if last > 0 && (s.MaxPending < 1 || s.MaxPendingPerOrg < 1 || s.MaxLookups < 1) {
		return fmt.Errorf("managed.stopped_streams: max_pending, max_pending_per_org and max_lookups must be at least 1; empty cost_lookups to wait for no cost")
	}
	return nil
}

// Managed upstream key modes (ManagedConfig.UpstreamKeyMode).
const (
	UpstreamKeyModeShared                   = "shared"
	UpstreamKeyModePerOrg                   = "per_org"
	UpstreamKeyModePerOrgWithSharedFallback = "per_org_with_shared_fallback"
)

// SpendGuardConfig caps managed spend velocity. A zero cap is unset; the
// defaults are DefaultSpendGuard.
type SpendGuardConfig struct {
	MaxUSDPerMinute   float64 `yaml:"max_usd_per_minute" json:"max_usd_per_minute"`
	MaxUSDPerHour     float64 `yaml:"max_usd_per_hour" json:"max_usd_per_hour"`
	AlertUSDPerHour   float64 `yaml:"alert_usd_per_hour" json:"alert_usd_per_hour"`
	NewOrgDailyCapUSD float64 `yaml:"new_org_daily_cap_usd" json:"new_org_daily_cap_usd"`
	AutoPause         bool    `yaml:"auto_pause" json:"auto_pause"`
}

// DefaultSpendGuard is the gateway-wide spend guard a config gets unless it
// sets its own: $5 a minute and $100 an hour of managed spend per org, $25 a
// day for an org in its first seven days (the minimum top-up), and an alert
// over $25 an hour, without auto-pause. They bound what one stolen card can
// spend; they apply to managed requests only, never to BYOK.
func DefaultSpendGuard() SpendGuardConfig {
	return SpendGuardConfig{MaxUSDPerMinute: 5, MaxUSDPerHour: 100, AlertUSDPerHour: 25, NewOrgDailyCapUSD: 25}
}

// CatalogConfig governs the managed catalog: its snapshots, history,
// blocked models and the per-model endpoint refresh.
type CatalogConfig struct {
	// SnapshotDir keeps catalog snapshots across restarts; empty keeps them
	// in memory only.
	SnapshotDir   string   `yaml:"snapshot_dir" json:"snapshot_dir"`
	HistorySize   int      `yaml:"history_size" json:"history_size"`
	KeepSnapshots int      `yaml:"keep_snapshots" json:"keep_snapshots"`
	BlockedModels []string `yaml:"blocked_models" json:"blocked_models"`
	// EndpointsRefresh is how often per-model endpoints are re-fetched, at
	// most EndpointsRPS requests a second.
	EndpointsRefresh time.Duration `yaml:"endpoints_refresh" json:"endpoints_refresh"`
	EndpointsRPS     float64       `yaml:"endpoints_rps" json:"endpoints_rps"`
	// ThoughtSignatureModels are the model globs whose tool history needs a
	// thought signature (tool_history_incompatible). Unset (the default)
	// leaves the engine's rule, every Gemini model of generation 3 or later
	// (eligibility.ThoughtSignatureFromGeneration); a list replaces it.
	ThoughtSignatureModels []string `yaml:"thought_signature_models" json:"thought_signature_models"`
}

// GenerationsConfig governs the records GET /v1/generation reads.
type GenerationsConfig struct {
	TTL time.Duration `yaml:"ttl" json:"ttl"`
}

// IdempotencyConfig bounds Idempotency-Key records.
type IdempotencyConfig struct {
	TTL          time.Duration `yaml:"ttl" json:"ttl"`
	MaxBodyBytes int           `yaml:"max_body_bytes" json:"max_body_bytes"`
}

// CapabilitiesConfig points at the imported live qualification run that
// /-/capabilities marks endpoints qualified from, and holds the per-capability
// settings of the REST capabilities (capabilities.<cap>, beside
// qualification_file).
type CapabilitiesConfig struct {
	QualificationFile string `yaml:"qualification_file" json:"qualification_file"`
	// PerCapability is every other key of the capabilities block, by
	// capability name (search, fetch, documents.parse...).
	PerCapability map[string]CapabilityConfig `yaml:",inline" json:"per_capability,omitempty"`
}

// CapabilityConfig is one capability's operator settings.
type CapabilityConfig struct {
	// TimeoutMS bounds one call of the capability; 0 takes
	// DefaultCapabilityTimeout.
	TimeoutMS int `yaml:"timeout_ms" json:"timeout_ms"`
	// Defaults are the capability's request defaults; the org's pinned
	// options and the request override them.
	Defaults map[string]interface{} `yaml:"defaults" json:"defaults,omitempty"`
}

// DefaultCapabilityTimeout bounds a capability call whose timeout_ms is
// unset.
const DefaultCapabilityTimeout = 30 * time.Second

// Timeout is the call timeout of capability: its timeout_ms, else
// DefaultCapabilityTimeout.
func (c CapabilitiesConfig) Timeout(capability string) time.Duration {
	if ms := c.PerCapability[capability].TimeoutMS; ms > 0 {
		return time.Duration(ms) * time.Millisecond
	}
	return DefaultCapabilityTimeout
}

// ToolsConfig governs the REST capabilities and their tool price cards.
type ToolsConfig struct {
	Enabled bool `yaml:"enabled" json:"enabled"`
	// CatalogDir is the directory of tool price cards
	// (<capability>/<vendor>.json) the tool catalog loads; empty means the
	// catalog's own default.
	CatalogDir string `yaml:"catalog_dir" json:"catalog_dir"`
	// ReserveDefaultUSD is held for a managed capability call with no price.
	ReserveDefaultUSD float64 `yaml:"reserve_default_usd" json:"reserve_default_usd"`
	// CacheTTLSeconds is how long a cacheable capability result may be
	// reused; 0, the default, reuses none. A card's cacheable terms flag
	// still applies.
	CacheTTLSeconds int `yaml:"cache_ttl_seconds" json:"cache_ttl_seconds"`
}

// ConnectorsConfig governs the connector catalog the gateway reads.
type ConnectorsConfig struct {
	// CatalogDir is a connector catalog directory, in the layout of
	// agentcc-gateway/catalog/connectors (apps/<app-id>/app.yaml and
	// apps/<app-id>/providers/<provider-id>.yaml), that replaces the catalog
	// the gateway embeds; empty means the embedded one. Its records pass the
	// catalog's own checks at startup (connector-manifest/v1, L0, L1), or the
	// gateway does not start. A server added from the catalog (its
	// catalog_ref) is placed by the credential parts its provider declares
	// there.
	CatalogDir string `yaml:"catalog_dir" json:"catalog_dir"`
}

// RunsConfig bounds agent runs.
type RunsConfig struct {
	Envelopes RunEnvelopesConfig `yaml:"envelopes" json:"envelopes"`
}

// RunEnvelopesConfig is the run-shape guard: tree depth, tool-call loops and
// fan-out. Nothing applies it yet (see unapplied.go).
type RunEnvelopesConfig struct {
	MaxTreeDepth  int `yaml:"max_tree_depth" json:"max_tree_depth"`
	LoopWindow    int `yaml:"loop_window" json:"loop_window"`
	LoopThreshold int `yaml:"loop_threshold" json:"loop_threshold"`
	FanoutWindowS int `yaml:"fanout_window_s" json:"fanout_window_s"`
}

// IdentityConfig bounds delegated identity chains. Nothing applies it yet (see
// unapplied.go).
type IdentityConfig struct {
	ChainMaxHops  int           `yaml:"chain_max_hops" json:"chain_max_hops"`
	GrantCacheTTL time.Duration `yaml:"grant_cache_ttl" json:"grant_cache_ttl"`
}

// SecurityConfig holds the gateway's request and response hardening.
type SecurityConfig struct {
	// InternalListenAddr enables the dedicated trusted-service listener. Empty
	// disables service credentials; it is operator-only and requires restart.
	InternalListenAddr string `yaml:"internal_listen_addr" json:"internal_listen_addr"`

	// Nothing reads the four below (see unapplied.go): there is no host check,
	// no header scrubbing and no request shield, and admin.listen_addr is what
	// moves the admin routes.
	AdminListenAddr      string     `yaml:"admin_listen_addr" json:"admin_listen_addr"`
	TrustedHosts         []string   `yaml:"trusted_hosts" json:"trusted_hosts"`
	ScrubResponseHeaders bool       `yaml:"scrub_response_headers" json:"scrub_response_headers"`
	RequestShield        bool       `yaml:"request_shield" json:"request_shield"`
	PCAE                 PCAEConfig `yaml:"pcae" json:"pcae"`
}

// PCAEConfig configures Proof-Carrying Agent Execution (PCAE v1) fail-closed
// verification on irreversible connector-proxy calls.
type PCAEConfig struct {
	Enabled             bool            `yaml:"enabled" json:"enabled"`
	FailClosedOnUnknown *bool           `yaml:"fail_closed_on_unknown" json:"fail_closed_on_unknown"`
	RequireStateRoot    bool            `yaml:"require_state_root" json:"require_state_root"`
	RequiredInvariants  []string        `yaml:"required_invariants" json:"required_invariants"`
	MaxTTL              time.Duration   `yaml:"max_ttl" json:"max_ttl"`
	MaxClockSkew        time.Duration   `yaml:"max_clock_skew" json:"max_clock_skew"`
	Keys                []PCAEKeyConfig `yaml:"keys" json:"keys"`
}

// PCAEKeyConfig configures a single PCAE signing verification key pinned to its algorithm.
type PCAEKeyConfig struct {
	KeyID         string `yaml:"key_id" json:"key_id"`
	Algorithm     string `yaml:"algorithm" json:"algorithm"` // "hmac-sha256" or "ed25519"
	HMACSecret    string `yaml:"hmac_secret" json:"hmac_secret"`
	Ed25519Public string `yaml:"ed25519_public" json:"ed25519_public"` // hex or base64 32-byte pubkey
}

// ResponsesConfig governs model responses.
type ResponsesConfig struct {
	Hollow HollowConfig `yaml:"hollow" json:"hollow"`
}

// HollowConfig governs hollow responses. Mode stays shadow
// until the owner decides.
type HollowConfig struct {
	Mode                  string  `yaml:"mode" json:"mode"` // off, shadow, retry or fail
	MaxHollowRetries      int     `yaml:"max_hollow_retries" json:"max_hollow_retries"`
	BYOK                  string  `yaml:"byok" json:"byok"` // flag or retry
	AbsorbCapUSDPerOrgDay float64 `yaml:"absorb_cap_usd_per_org_day" json:"absorb_cap_usd_per_org_day"`
}

// TelemetryConfig governs telemetry the gateway returns to callers.
type TelemetryConfig struct {
	// OverheadHeader is to return the gateway's own overhead on each response.
	// Nothing sends it yet (see unapplied.go).
	OverheadHeader bool `yaml:"overhead_header" json:"overhead_header"`
}

// RuntimeTokensConfig is to let the gateway accept signed short-lived tokens
// from the Future AGI managed runtime in place of a virtual key. Nothing
// accepts them yet, so enabling it does nothing (see unapplied.go).
type RuntimeTokensConfig struct {
	Enabled    bool              `yaml:"enabled" json:"enabled"`
	Issuer     string            `yaml:"issuer" json:"issuer"`
	Audience   string            `yaml:"audience" json:"audience"`
	PublicKeys []RuntimeTokenKey `yaml:"public_keys" json:"public_keys"`
	MaxTTL     time.Duration     `yaml:"max_ttl" json:"max_ttl"`
	ClockSkew  time.Duration     `yaml:"clock_skew" json:"clock_skew"`
}

// RuntimeTokenKey is one verification key, by its JWT kid.
type RuntimeTokenKey struct {
	Kid       string `yaml:"kid" json:"kid"`
	PublicKey string `yaml:"public_key" json:"public_key"`
}

// MaxRuntimeTokenTTL is the longest a runtime token may live.
const MaxRuntimeTokenTTL = 15 * time.Minute

// RedisStateConfig configures Redis for shared state across replicas.
// When enabled, rate limiting, budget counters, credit balances, and cluster
// heartbeats use Redis as the primary store with automatic in-memory fallback
// via a circuit breaker when Redis is unavailable.
type RedisStateConfig struct {
	Enabled        bool          `yaml:"enabled" json:"enabled"`
	Address        string        `yaml:"address" json:"address"`
	Password       string        `yaml:"password" json:"-"`
	DB             int           `yaml:"db" json:"db"`
	PoolSize       int           `yaml:"pool_size" json:"pool_size"`
	Timeout        time.Duration `yaml:"timeout" json:"timeout"`
	Prefix         string        `yaml:"prefix" json:"prefix"`     // global key prefix, default "agentcc:"
	FileTTL        time.Duration `yaml:"file_ttl" json:"file_ttl"` // retention TTL for Redis-backed Files API; default 168h (7d)
	RequireDurable bool          `yaml:"require_durable" json:"require_durable"`
	// QuotaURL is the platform backend's Redis (redis:// or rediss://, with its
	// database), when that is not the one above: usage pauses, free limits and
	// their counters are written there. Empty reads them from the one above.
	QuotaURL string `yaml:"quota_url" json:"-"`
}

// A2AConfig controls the Agent-to-Agent (A2A) protocol support.
type A2AConfig struct {
	Enabled bool                      `yaml:"enabled" json:"enabled"`
	Card    A2ACardConfig             `yaml:"card" json:"card"`
	Agents  map[string]A2AAgentConfig `yaml:"agents" json:"agents"`
}

// A2ACardConfig holds settings for Agentcc's own agent card.
type A2ACardConfig struct {
	Name        string `yaml:"name" json:"name"`
	Description string `yaml:"description" json:"description"`
	Version     string `yaml:"version" json:"version"`
}

// A2AAgentConfig configures a single external A2A agent.
type A2AAgentConfig struct {
	URL         string           `yaml:"url" json:"url"`
	Auth        A2AAgentAuth     `yaml:"auth" json:"auth"`
	Description string           `yaml:"description" json:"description"`
	Skills      []A2ASkillConfig `yaml:"skills" json:"skills"`
}

// A2AAgentAuth holds auth settings for an external A2A agent.
type A2AAgentAuth struct {
	Type   string `yaml:"type" json:"type"` // "bearer", "api_key", "none"
	Token  string `yaml:"token" json:"token"`
	Header string `yaml:"header" json:"header"`
	Key    string `yaml:"key" json:"key"`
}

// A2ASkillConfig defines a skill of an external agent.
type A2ASkillConfig struct {
	ID          string `yaml:"id" json:"id"`
	Name        string `yaml:"name" json:"name"`
	Description string `yaml:"description" json:"description"`
}

// AssistantsConfig controls the Assistants API proxy.
type AssistantsConfig struct {
	Enabled bool `yaml:"enabled" json:"enabled"`
}

// MCPConfig controls the MCP (Model Context Protocol) gateway.
type MCPConfig struct {
	Enabled       bool   `yaml:"enabled" json:"enabled"`
	Endpoint      string `yaml:"endpoint" json:"endpoint"`
	MaxAgentDepth int    `yaml:"max_agent_depth" json:"max_agent_depth"`
	// ToolCallTimeout bounds a tool call whose server sets no timeout_ms. 0, the default,
	// is 30 seconds, and up to 290 while there is a place (ServerConfig.LongToolCalls).
	ToolCallTimeout time.Duration                `yaml:"tool_call_timeout" json:"tool_call_timeout"`
	SessionTTL      time.Duration                `yaml:"session_ttl" json:"session_ttl"`
	Separator       string                       `yaml:"separator" json:"separator"`
	Servers         map[string]MCPServerConfig   `yaml:"servers" json:"servers"`
	Guardrails      MCPGuardrailConfig           `yaml:"guardrails" json:"guardrails"`
	ToolVersions    map[string]ToolVersionConfig `yaml:"tool_versions" json:"tool_versions"`

	// MaxBodyBytes caps an MCP request body.
	MaxBodyBytes int64 `yaml:"max_body_bytes" json:"max_body_bytes"`
	// MaxResultBytes is the transport ceiling on an upstream result: a
	// larger one fails the call with upstream_error. Every shaping limit
	// stays at or below it.
	MaxResultBytes int64 `yaml:"max_result_bytes" json:"max_result_bytes"`
	// AllowedOrigins are the browser Origin values the MCP endpoint accepts.
	AllowedOrigins []string          `yaml:"allowed_origins" json:"allowed_origins"`
	Protocol       MCPProtocolConfig `yaml:"protocol" json:"protocol"`
	// SessionStore keeps legacy sessions: "memory" or "redis". Load resolves
	// an empty value to redis when Redis is configured, else memory.
	SessionStore string `yaml:"session_store" json:"session_store"`
	// StateKeys seal session ids, cursors, request state, cached tokens,
	// approvals and connect bindings: current first, then the previous ones
	// still accepted during a rotation, each at least MinMCPStateKeyBytes.
	// EnvMCPStateKeys replaces them.
	StateKeys []string `yaml:"state_keys" json:"-"`
	// DevInsecureState lets MCP start with no state key, sealing with a
	// random per-process key. Tests only.
	DevInsecureState bool `yaml:"dev_insecure_state" json:"dev_insecure_state"`

	Stdio   MCPStdioConfig   `yaml:"stdio" json:"stdio"`
	Egress  MCPEgressConfig  `yaml:"egress" json:"egress"`
	FairUse MCPFairUseConfig `yaml:"fair_use" json:"fair_use"`
	// ManagedServers are the FutureAGI-supplied tool servers, served to orgs
	// as fagi.<id>.
	ManagedServers map[string]ManagedMCPServerConfig `yaml:"managed_servers" json:"managed_servers"`

	// Deployment-only sub-feature gates, never accepted in org config.
	// OAuth and the REST connector runtime default OFF; catalogue and named virtual servers default ON.
	UpstreamOAuthEnabled  bool `yaml:"upstream_oauth_enabled" json:"upstream_oauth_enabled"`
	ClientOAuthEnabled    bool `yaml:"client_oauth_enabled" json:"client_oauth_enabled"`
	K2AppsEnabled         bool `yaml:"k2_apps_enabled" json:"k2_apps_enabled"`
	CatalogEnabled        bool `yaml:"catalog_enabled" json:"catalog_enabled"`
	VirtualServersEnabled bool `yaml:"virtual_servers_enabled" json:"virtual_servers_enabled"`
	// InteractiveElicitation opts in to translating held MCP tool approvals
	// into interactive MCP 2025 elicitation/create prompts. Off by default:
	// all approvals require ApprovalManager unless explicitly enabled.
	InteractiveElicitation bool `yaml:"interactive_elicitation" json:"interactive_elicitation"`

	OAuth         MCPOAuthConfig         `yaml:"oauth" json:"oauth"`
	OAuthAdapters MCPOAuthAdaptersConfig `yaml:"oauth_adapters" json:"oauth_adapters"`
	Django        MCPDjangoConfig        `yaml:"django" json:"django"`
	Approvals     MCPApprovalsConfig     `yaml:"approvals" json:"approvals"`
	Metrics       MCPMetricsConfig       `yaml:"metrics" json:"metrics"`
	// AllowAnonymousDev serves MCP without a principal. Tests only.
	AllowAnonymousDev bool               `yaml:"allow_anonymous_dev" json:"allow_anonymous_dev"`
	Static            MCPStaticConfig    `yaml:"static" json:"static"`
	RateLimit         MCPRateLimitConfig `yaml:"ratelimit" json:"ratelimit"`
	// InstanceID names this gateway process, for state bound to one instance.
	InstanceID string `yaml:"instance_id" json:"instance_id"`
	// PublicURL is the gateway's address as upstream model providers reach it.
	PublicURL string `yaml:"public_url" json:"public_url"`
	// CallbackMaxCalls is to cap the tool calls one callback token allows. No
	// callback token is issued yet (see unapplied.go).
	CallbackMaxCalls     int                           `yaml:"callback_max_calls" json:"callback_max_calls"`
	ResponsesPassthrough MCPResponsesPassthroughConfig `yaml:"responses_passthrough" json:"responses_passthrough"`
	Shaping              MCPShapingConfig              `yaml:"shaping" json:"shaping"`
	Vendors              MCPVendorsConfig              `yaml:"vendors" json:"vendors"`
}

// MCPVendorsConfig wires the per-user vendor adapters. Off by
// default: with K2RuntimeURL empty the vendors step installs nothing.
type MCPVendorsConfig struct {
	// K2RuntimeURL is the base URL at which this gateway reaches the
	// deployment's agentcc-connectors runtime. When set, an org's server added
	// from FutureAGI's own Gmail, Google Calendar, Outlook or Teams provider
	// gets a person's token only at <K2RuntimeURL>/<app>/mcp, through the
	// vendor admission checks; every other server keeps its credential path.
	K2RuntimeURL string `yaml:"k2_runtime_url" json:"k2_runtime_url"`
}

// Env vars and limits the MCP keys read.
const (
	// EnvMCPStateKeys holds mcp.state_keys, comma-separated, current first.
	EnvMCPStateKeys = "AGENTCC_MCP_STATE_KEYS"
	// EnvMCPDjangoSecret holds mcp.django.internal_token_secret.
	EnvMCPDjangoSecret = "AGENTCC_MCP_DJANGO_SECRET"
	// EnvMCPDjangoBaseURL fills mcp.django.base_url when the config file
	// leaves it empty, never replacing a value the file sets. The Standalone
	// install sets it to its own in-container API
	// (deploy/standalone/supervisord.conf), since its gateway reads a config
	// file the operator mounts.
	EnvMCPDjangoBaseURL = "AGENTCC_MCP_DJANGO_BASE_URL"
	// EnvMCPEgressPrivateAllow adds entries to mcp.egress.private_allow,
	// comma-separated, after the config file's. The Standalone install sets
	// it for its own loopback backend (deploy/standalone/supervisord.conf):
	// its gateway reads a config file the operator mounts.
	EnvMCPEgressPrivateAllow = "AGENTCC_MCP_EGRESS_PRIVATE_ALLOW"
	// EnvConnectorsRuntimeAddr sets mcp.egress.connectors_runtime.
	EnvConnectorsRuntimeAddr = "AGENTCC_CONNECTORS_RUNTIME_ADDR"
	// MinMCPStateKeyBytes is the shortest state key accepted.
	MinMCPStateKeyBytes = 32
)

// MCP session stores (MCPConfig.SessionStore).
const (
	MCPSessionStoreMemory = "memory"
	MCPSessionStoreRedis  = "redis"
)

// MCPProtocolVersions are the MCP revisions the gateway serves, newest first.
func MCPProtocolVersions() []string {
	return []string{"2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"}
}

// MCPProtocolConfig selects the MCP revisions and transports served.
type MCPProtocolConfig struct {
	Versions       []string `yaml:"versions" json:"versions"`
	LegacySessions bool     `yaml:"legacy_sessions" json:"legacy_sessions"`
	HTTPSSE        bool     `yaml:"http_sse" json:"http_sse"`
}

// MCPStdioConfig governs the stdio upstreams operator YAML defines.
type MCPStdioConfig struct {
	Enabled  bool   `yaml:"enabled" json:"enabled"`
	Launcher string `yaml:"launcher" json:"launcher"` // local or sandbox
	// BaseEnv names the gateway variables every child receives; anything
	// else comes only from the server's env and env_from_host.
	BaseEnv            []string      `yaml:"base_env" json:"base_env"`
	Grace              time.Duration `yaml:"grace" json:"grace"`
	MaxMessageBytes    int64         `yaml:"max_message_bytes" json:"max_message_bytes"`
	StderrMaxLineBytes int           `yaml:"stderr_max_line_bytes" json:"stderr_max_line_bytes"`
}

// MCPEgressConfig is the operator's exception list for the SSRF guard.
type MCPEgressConfig struct {
	// PrivateAllow lists CIDRs or host[:port] that upstream fetches may reach
	// although they are private. Cloud-metadata ranges and hostnames are
	// refused at load even if listed.
	PrivateAllow []string `yaml:"private_allow" json:"private_allow"`
	// ConnectorsRuntime is the host:port of the connectors runtime
	// (agentcc-connectors). A plain-http dial to it is allowed only for a
	// server added from the catalog's futureagi-rest provider, at exactly
	// <runtime>/<app>/mcp; no other server URL, redirect or path reaches it.
	// It is not a private_allow entry and opens nothing else. Off unless set
	// (env EnvConnectorsRuntimeAddr overrides the file).
	ConnectorsRuntime string `yaml:"connectors_runtime" json:"connectors_runtime"`
}

// MCPFairUseConfig limits the tool calls of every organization, so that one
// key or organization cannot flood the tool servers. 0, the default, is no
// limit. An organization may lower these limits in its own rules but never
// raise them. The counters are shared by the replicas over Redis; without
// Redis each replica counts for itself.
type MCPFairUseConfig struct {
	// OrgRPM is an organization's calls a minute, every key together.
	OrgRPM int `yaml:"org_rpm" json:"org_rpm"`
	// KeyRPM is one key's calls a minute.
	KeyRPM int `yaml:"key_rpm" json:"key_rpm"`
	// MaxConcurrent is an organization's calls running at once.
	MaxConcurrent int `yaml:"max_concurrent" json:"max_concurrent"`
}

// Managed tool server kinds and billing (ManagedMCPServerConfig).
const (
	ManagedServerKindRemote       = "remote"
	ManagedServerKindBuiltin      = "builtin"
	ManagedServerBillingReserve   = "reserve"
	ManagedServerBillingDelegated = "delegated"
)

// ManagedMCPServerConfig is one FutureAGI-supplied tool server. A remote
// server is dialled at URL with the credential in CredentialEnv; a builtin
// one runs in the gateway and has neither. A reserve server is held and
// settled per call at its price card; a delegated one is billed by the
// capability it calls.
type ManagedMCPServerConfig struct {
	Kind          string           `yaml:"kind" json:"kind"`       // remote (default) or builtin
	Billing       string           `yaml:"billing" json:"billing"` // reserve (default) or delegated
	URL           string           `yaml:"url" json:"url"`
	Transport     string           `yaml:"transport" json:"transport"` // http or sse
	Era           string           `yaml:"era" json:"era"`
	CredentialEnv string           `yaml:"credential_env" json:"credential_env"` // the variable's name, not its value
	Header        string           `yaml:"header" json:"header"`
	PriceCard     ToolPriceCardRef `yaml:"price_card" json:"price_card"`
	Title         string           `yaml:"title" json:"title"`
	Description   string           `yaml:"description" json:"description"`
}

// ToolPriceCardRef names one SKU of a tool-price-card-v1 card.
type ToolPriceCardRef struct {
	Capability string `yaml:"capability" json:"capability"`
	Vendor     string `yaml:"vendor" json:"vendor"`
	SKU        string `yaml:"sku" json:"sku"`
}

// IsZero reports whether the reference names nothing.
func (r ToolPriceCardRef) IsZero() bool {
	return r.Capability == "" && r.Vendor == "" && r.SKU == ""
}

// MCPOAuthConfig makes the gateway an OAuth resource server.
type MCPOAuthConfig struct {
	Enabled            bool   `yaml:"enabled" json:"enabled"`
	Issuer             string `yaml:"issuer" json:"issuer"`
	CallbackIssuer     string `yaml:"callback_issuer" json:"callback_issuer"`
	CallbackSigningKey string `yaml:"callback_signing_key" json:"-"`
}

// MCPOAuthAdaptersConfig governs per-user upstream OAuth tokens.
type MCPOAuthAdaptersConfig struct {
	RefreshSkew    time.Duration `yaml:"refresh_skew" json:"refresh_skew"`
	RetryOnceOn401 bool          `yaml:"retry_once_on_401" json:"retry_once_on_401"`
}

// MCPDjangoConfig is the gateway's channel to Django for per-user upstream
// tokens. Its secret is not the admin token.
type MCPDjangoConfig struct {
	BaseURL             string `yaml:"base_url" json:"base_url"`
	InternalTokenSecret string `yaml:"internal_token_secret" json:"-"`
}

// MCPApprovalsConfig governs tool-call approvals.
type MCPApprovalsConfig struct {
	DefaultTTL time.Duration `yaml:"default_ttl" json:"default_ttl"`
}

// MCPMetricsConfig governs MCP Prometheus labels.
type MCPMetricsConfig struct {
	// ToolLabels adds a tool label, which is unbounded; off by default.
	ToolLabels bool `yaml:"tool_labels" json:"tool_labels"`
}

// MCPStaticConfig binds the YAML servers to one org.
type MCPStaticConfig struct {
	// OrgID is the org the YAML servers serve; empty serves none.
	OrgID string `yaml:"org_id" json:"org_id"`
}

// MCPRateLimitConfig governs tool rate limits without Redis.
type MCPRateLimitConfig struct {
	// Replicas is how many gateways run. Without Redis each counts for itself,
	// so each applies its share of the fair use limits.
	Replicas int `yaml:"replicas" json:"replicas"`
	// Local says that this is the only gateway of the install. Without Redis
	// it then counts the tool calls of runs and virtual servers in its own
	// memory. Without Redis and without Local such a limit refuses every call:
	// several gateways that each count for themselves would let through more
	// than the limit. With Redis it changes nothing.
	Local bool `yaml:"local" json:"local"`
}

// MCPResponsesPassthroughConfig says whether a /v1/responses request may
// name an MCP server the gateway does not govern: "allow" or "deny", per
// billing mode. Nothing applies it yet (see unapplied.go).
type MCPResponsesPassthroughConfig struct {
	Managed string `yaml:"managed" json:"managed"`
	BYOK    string `yaml:"byok" json:"byok"`
}

// MCPShapingConfig is to shape tool results below MCPConfig.MaxResultBytes.
// Nothing applies it yet (see unapplied.go).
type MCPShapingConfig struct {
	DefaultBudgetBytes int64         `yaml:"default_budget_bytes" json:"default_budget_bytes"`
	PreviewBytes       int64         `yaml:"preview_bytes" json:"preview_bytes"`
	SpillTTL           time.Duration `yaml:"spill_ttl" json:"spill_ttl"`
	SpillMaxBytes      int64         `yaml:"spill_max_bytes" json:"spill_max_bytes"`
}

// ToolVersionConfig holds version and deprecation info for an MCP tool.
type ToolVersionConfig struct {
	Version            string `yaml:"version" json:"version"`
	Deprecated         bool   `yaml:"deprecated" json:"deprecated"`
	DeprecationMessage string `yaml:"deprecation_message" json:"deprecation_message"`
	ReplacedBy         string `yaml:"replaced_by" json:"replaced_by"`
}

// MCPGuardrailConfig controls security checks on MCP tool calls.
type MCPGuardrailConfig struct {
	Enabled         bool           `yaml:"enabled" json:"enabled"`
	BlockedTools    []string       `yaml:"blocked_tools" json:"blocked_tools"`
	AllowedServers  []string       `yaml:"allowed_servers" json:"allowed_servers"`
	ValidateInputs  bool           `yaml:"validate_inputs" json:"validate_inputs"`
	ValidateOutputs bool           `yaml:"validate_outputs" json:"validate_outputs"`
	CustomPatterns  []string       `yaml:"custom_patterns" json:"custom_patterns"`
	ToolRateLimits  map[string]int `yaml:"tool_rate_limits" json:"tool_rate_limits"`
}

// MCPServerConfig configures a single upstream MCP server.
type MCPServerConfig struct {
	URL           string        `yaml:"url" json:"url"`
	Command       string        `yaml:"command" json:"command"`
	Args          []string      `yaml:"args" json:"args"`
	Transport     string        `yaml:"transport" json:"transport"` // "http" or "stdio"
	Auth          MCPAuthConfig `yaml:"auth" json:"auth"`
	ToolsCacheTTL time.Duration `yaml:"tools_cache_ttl" json:"tools_cache_ttl"`

	// Env is a stdio child's declared environment. Values may be secrets, so
	// the map is never JSON-encoded; EnvFromHost names the gateway variables
	// copied in.
	Env         map[string]string `yaml:"env" json:"-"`
	EnvFromHost []string          `yaml:"env_from_host" json:"env_from_host"`
	// Era pins the upstream's MCP revision; empty or "auto" detects it.
	Era string `yaml:"era" json:"era"`
	// TimeoutMS bounds one call; 0 takes mcp.tool_call_timeout.
	TimeoutMS          int  `yaml:"timeout_ms" json:"timeout_ms"`
	TrustedAnnotations bool `yaml:"trusted_annotations" json:"trusted_annotations"`
	// ForwardHeaders are inbound request headers copied to the upstream;
	// ForwardHeaderRefused names the ones that never are.
	ForwardHeaders []string `yaml:"forward_headers" json:"forward_headers"`
	// PropagateDepth sends the agent depth header to this upstream.
	PropagateDepth bool `yaml:"propagate_depth" json:"propagate_depth"`
}

// MCPAuthConfig holds auth settings for an upstream MCP server.
type MCPAuthConfig struct {
	Type   string `yaml:"type" json:"type"`     // "bearer", "api_key", "none"
	Token  string `yaml:"token" json:"-"`       // for bearer
	Header string `yaml:"header" json:"header"` // for api_key
	Key    string `yaml:"key" json:"-"`         // for api_key
}

// PrivacyConfig controls message redaction in logs.
type PrivacyConfig struct {
	Enabled  bool                  `yaml:"enabled" json:"enabled"`
	Mode     string                `yaml:"mode" json:"mode"` // "full", "patterns", "none"
	Patterns []RedactPatternConfig `yaml:"redact_patterns" json:"redact_patterns"`
	// DefaultContentMode is how much request content is logged when neither
	// the org, the key nor the request says: "full", "metadata" or "none".
	// It is the least restrictive source.
	DefaultContentMode string `yaml:"default_content_mode" json:"default_content_mode"`
	// GatewayLogStorageMode sets the default gateway log storage mode
	// ("off", "raw_050", "observe_100"). When "off", bodies/headers/errors are
	// never persisted or emitted.
	GatewayLogStorageMode string `yaml:"gateway_log_storage_mode" json:"gateway_log_storage_mode,omitempty"`
}

// RedactPatternConfig defines a named regex pattern for redaction.
type RedactPatternConfig struct {
	Name    string `yaml:"name" json:"name"`
	Pattern string `yaml:"pattern" json:"pattern"`
}

// SecretsConfig configures external secret manager backends.
type SecretsConfig struct {
	Vault VaultSecretsConfig `yaml:"vault" json:"vault"`
	AWS   AWSSecretsConfig   `yaml:"aws" json:"aws"`
	GCP   GCPSecretsConfig   `yaml:"gcp" json:"gcp"`
	Azure AzureSecretsConfig `yaml:"azure" json:"azure"`
}

// VaultSecretsConfig is the HashiCorp Vault config subset stored in gateway config.
type VaultSecretsConfig struct {
	Address       string `yaml:"address" json:"address"`
	Token         string `yaml:"token" json:"-"`
	AppRoleID     string `yaml:"app_role_id" json:"-"`
	AppRoleSecret string `yaml:"app_role_secret" json:"-"`
}

// AWSSecretsConfig is the AWS Secrets Manager config subset.
type AWSSecretsConfig struct {
	Region          string `yaml:"region" json:"region"`
	AccessKeyID     string `yaml:"access_key_id" json:"-"`
	SecretAccessKey string `yaml:"secret_access_key" json:"-"`
}

// GCPSecretsConfig is the GCP Secret Manager config subset.
type GCPSecretsConfig struct {
	Project string `yaml:"project" json:"project"`
}

// AzureSecretsConfig is the Azure Key Vault config subset.
type AzureSecretsConfig struct {
	VaultURL     string `yaml:"vault_url" json:"vault_url"`
	TenantID     string `yaml:"tenant_id" json:"-"`
	ClientID     string `yaml:"client_id" json:"-"`
	ClientSecret string `yaml:"client_secret" json:"-"`
}

// ModelDatabaseConfig controls the provider model database.
type ModelDatabaseConfig struct {
	ValidationEnabled     *bool                          `yaml:"validation_enabled" json:"validation_enabled"` // nil = default true
	Overrides             map[string]ModelOverrideConfig `yaml:"overrides" json:"overrides"`
	CatalogueURL          string                         `yaml:"catalogue_url" json:"catalogue_url"`
	CatalogueSyncInterval time.Duration                  `yaml:"catalogue_sync_interval" json:"catalogue_sync_interval"`
	// FallbackCatalogueURL is a second price list, fetched on the same
	// interval and read only for a BYOK call the first has no price for.
	// Empty (the default) is off. Read it through FallbackURL.
	FallbackCatalogueURL string `yaml:"fallback_catalogue_url" json:"fallback_catalogue_url"`
}

// FallbackURL is the fallback catalogue to fetch, or "" for none: a URL equal
// to catalogue_url would fetch the same prices twice.
func (c *ModelDatabaseConfig) FallbackURL() string {
	if c.FallbackCatalogueURL == c.CatalogueURL {
		return ""
	}
	return c.FallbackCatalogueURL
}

// IsValidationEnabled returns whether model validation is enabled (default true).
func (c *ModelDatabaseConfig) IsValidationEnabled() bool {
	if c.ValidationEnabled == nil {
		return true
	}
	return *c.ValidationEnabled
}

// ModelOverrideConfig allows overriding or adding model entries via config.
type ModelOverrideConfig struct {
	Provider        string                 `yaml:"provider" json:"provider"`
	Mode            string                 `yaml:"mode" json:"mode"`
	MaxInputTokens  *int                   `yaml:"max_input_tokens" json:"max_input_tokens"`
	MaxOutputTokens *int                   `yaml:"max_output_tokens" json:"max_output_tokens"`
	Pricing         *PricingOverrideConfig `yaml:"pricing" json:"pricing"`
	Capabilities    *CapOverrideConfig     `yaml:"capabilities" json:"capabilities"`
	DeprecationDate string                 `yaml:"deprecation_date" json:"deprecation_date"`
	Regions         []string               `yaml:"regions" json:"regions"`
}

// PricingOverrideConfig allows overriding individual pricing fields.
type PricingOverrideConfig struct {
	InputPerToken       *float64 `yaml:"input_per_token" json:"input_per_token"`
	OutputPerToken      *float64 `yaml:"output_per_token" json:"output_per_token"`
	CachedInputPerToken *float64 `yaml:"cached_input_per_token" json:"cached_input_per_token"`
	BatchInputPerToken  *float64 `yaml:"batch_input_per_token" json:"batch_input_per_token"`
	BatchOutputPerToken *float64 `yaml:"batch_output_per_token" json:"batch_output_per_token"`
	InputPerSecond      *float64 `yaml:"input_per_second" json:"input_per_second"`
	InputPerCharacter   *float64 `yaml:"input_per_character" json:"input_per_character"`
	InputPerQuery       *float64 `yaml:"input_per_query" json:"input_per_query"`
	PerPage             *float64 `yaml:"per_page" json:"per_page"`
	OutputPerImage      *float64 `yaml:"output_per_image" json:"output_per_image"`
	OutputPerSecond     *float64 `yaml:"output_per_second" json:"output_per_second"`
}

// CapOverrideConfig allows overriding individual capability flags.
type CapOverrideConfig struct {
	FunctionCalling   *bool `yaml:"function_calling" json:"function_calling"`
	ParallelToolCalls *bool `yaml:"parallel_tool_calls" json:"parallel_tool_calls"`
	Vision            *bool `yaml:"vision" json:"vision"`
	AudioInput        *bool `yaml:"audio_input" json:"audio_input"`
	AudioOutput       *bool `yaml:"audio_output" json:"audio_output"`
	PDFInput          *bool `yaml:"pdf_input" json:"pdf_input"`
	Streaming         *bool `yaml:"streaming" json:"streaming"`
	ResponseSchema    *bool `yaml:"response_schema" json:"response_schema"`
	SystemMessages    *bool `yaml:"system_messages" json:"system_messages"`
	PromptCaching     *bool `yaml:"prompt_caching" json:"prompt_caching"`
	Reasoning         *bool `yaml:"reasoning" json:"reasoning"`
}

// AuthConfig configures virtual API key authentication.
type AuthConfig struct {
	Enabled bool            `yaml:"enabled" json:"enabled"`
	Keys    []AuthKeyConfig `yaml:"keys" json:"keys"`

	// KeySyncNewKeyGraceSeconds keeps a key this gateway added shortly
	// before a key sync started through a response that says the control
	// plane holds no keys, so a key the control plane has not stored yet is
	// not dropped at once. nil means DefaultKeySyncNewKeyGraceSeconds; the
	// value must be from 0 to MaxKeySyncNewKeyGraceSeconds. Set only from the
	// environment, by EnvKeySyncNewKeyGraceSeconds.
	KeySyncNewKeyGraceSeconds *int `yaml:"-" json:"-"`

	// envErrors are auth settings in the environment that do not parse;
	// Validate refuses them.
	envErrors []string
}

// Bounds of AuthConfig.KeySyncNewKeyGraceSeconds and the environment
// variable that sets it.
const (
	EnvKeySyncNewKeyGraceSeconds     = "KEY_SYNC_NEW_KEY_GRACE_SECONDS"
	DefaultKeySyncNewKeyGraceSeconds = 5
	MaxKeySyncNewKeyGraceSeconds     = 300
)

// validateKeySyncGrace refuses a new-key grace that does not parse or is out
// of bounds, rather than running with a grace nobody chose.
func (a AuthConfig) validateKeySyncGrace() error {
	if len(a.envErrors) > 0 {
		return fmt.Errorf("%s", strings.Join(a.envErrors, "; "))
	}
	if g := a.KeySyncNewKeyGraceSeconds; g != nil && (*g < 0 || *g > MaxKeySyncNewKeyGraceSeconds) {
		return fmt.Errorf("%s must be from 0 to %d, got %d",
			EnvKeySyncNewKeyGraceSeconds, MaxKeySyncNewKeyGraceSeconds, *g)
	}
	return nil
}

type LicenseAuthConfig struct {
	Enabled              bool                   `yaml:"enabled" json:"enabled"`
	PublicKey            string                 `yaml:"public_key" json:"-"`
	PublicKeys           []LicenseAuthPublicKey `yaml:"public_keys" json:"-"`
	Issuer               string                 `yaml:"issuer" json:"issuer"`
	Audience             string                 `yaml:"audience" json:"audience"`
	TokenType            string                 `yaml:"token_type" json:"token_type"`
	ClockSkewSeconds     int                    `yaml:"clock_skew_seconds" json:"clock_skew_seconds"`
	RuntimeStateRequired bool                   `yaml:"runtime_state_required" json:"runtime_state_required"`
	RateLimitRPM         int                    `yaml:"rate_limit_rpm" json:"rate_limit_rpm"`
	MonthlyUsageLimit    int                    `yaml:"monthly_usage_limit" json:"monthly_usage_limit"`
}

type LicenseAuthPublicKey struct {
	KID       string `yaml:"kid" json:"kid"`
	PublicKey string `yaml:"public_key" json:"-"`
}

// AuthKeyConfig is a single API key definition in config.
type AuthKeyConfig struct {
	MetadataEnforcement string                    `yaml:"metadata_enforcement" json:"metadata_enforcement"`
	Name                string                    `yaml:"name" json:"name"`
	Key                 string                    `yaml:"key" json:"-"`
	Owner               string                    `yaml:"owner" json:"owner"`
	KeyType             string                    `yaml:"key_type" json:"key_type"`             // "byok" (default) or "managed"
	CreditBalance       float64                   `yaml:"credit_balance" json:"credit_balance"` // initial USD balance for managed keys
	Models              []string                  `yaml:"models" json:"models"`
	Providers           []string                  `yaml:"providers" json:"providers"`
	RateLimitRPM        int                       `yaml:"rate_limit_rpm" json:"rate_limit_rpm"`
	RateLimitTPM        int                       `yaml:"rate_limit_tpm" json:"rate_limit_tpm"`
	Metadata            map[string]string         `yaml:"metadata" json:"metadata"`
	ExpiresAt           string                    `yaml:"expires_at" json:"expires_at"`
	AllowedIPs          []string                  `yaml:"allowed_ips" json:"allowed_ips,omitempty"`
	AllowedTools        []string                  `yaml:"allowed_tools" json:"allowed_tools,omitempty"`
	DeniedTools         []string                  `yaml:"denied_tools" json:"denied_tools,omitempty"`
	Guardrails          *KeyGuardrailPolicyConfig `yaml:"guardrails" json:"guardrails,omitempty"`
	// MCPAllowedTools and MCPDeniedTools filter the MCP tools the key sees.
	MCPAllowedTools []string `yaml:"mcp_allowed_tools" json:"mcp_allowed_tools,omitempty"`
	MCPDeniedTools  []string `yaml:"mcp_denied_tools" json:"mcp_denied_tools,omitempty"`
}

// KeyGuardrailPolicyConfig defines per-key guardrail policy overrides.
type KeyGuardrailPolicyConfig struct {
	Overrides []KeyGuardrailOverride `yaml:"overrides" json:"overrides"`
}

// KeyGuardrailOverride overrides a single guardrail's behavior for a key.
type KeyGuardrailOverride struct {
	Name      string   `yaml:"name" json:"name"`
	Disabled  bool     `yaml:"disabled" json:"disabled,omitempty"`
	Action    string   `yaml:"action" json:"action,omitempty"`       // "block", "warn", "log"
	Threshold *float64 `yaml:"threshold" json:"threshold,omitempty"` // pointer so 0 is distinguishable from unset
}

type ServerConfig struct {
	Port               int           `yaml:"port" json:"port"`
	Host               string        `yaml:"host" json:"host"`
	ReadHeaderTimeout  time.Duration `yaml:"read_header_timeout" json:"read_header_timeout"`
	ReadTimeout        time.Duration `yaml:"read_timeout" json:"read_timeout"`
	WriteTimeout       time.Duration `yaml:"write_timeout" json:"write_timeout"`
	IdleTimeout        time.Duration `yaml:"idle_timeout" json:"idle_timeout"`
	ShutdownTimeout    time.Duration `yaml:"shutdown_timeout" json:"shutdown_timeout"`
	MaxRequestBodySize int64         `yaml:"max_request_body_size" json:"max_request_body_size"`
	MaxHeaderBytes     int           `yaml:"max_header_bytes" json:"max_header_bytes"`
	// MaxInFlight caps concurrent data-plane requests. Past MaxInFlightCeiling
	// the gateway answers 503 with Retry-After: 1 before any auth or quota
	// Redis work; the ceiling is MaxInFlight itself when an operator set it.
	// Defaults to DefaultMaxInFlight(); 0 or less turns the gate off.
	// AGENTCC_MAX_IN_FLIGHT overrides it.
	MaxInFlight int `yaml:"max_in_flight" json:"max_in_flight"`
	// maxInFlightSet: the file or the environment gave MaxInFlight, also when
	// it gave the default's number.
	maxInFlightSet bool
	// MaxInFlightPerOrg is the number of slots a single authenticated
	// organization (or orgless key) keeps when the gateway is full, so one
	// tenant's slow or retrying provider cannot shut the others out: at the
	// default MaxInFlight, organizations below it still get slots, up to
	// MaxInFlightCeiling. When 0 (the default), it is a quarter of the default
	// MaxInFlight and limits nobody below MaxInFlight, so an organization alone
	// may use every slot. With a MaxInFlight an operator set, 0 means no share:
	// one organization can hold every slot. A positive value is also a cap that
	// holds at any time, on an empty gateway too, except for each internal
	// key without an organization in auth.keys, which can still fill the
	// gateway. A negative value turns it and the extra slots off.
	// AGENTCC_MAX_IN_FLIGHT_PER_ORG overrides it.
	MaxInFlightPerOrg int `yaml:"max_in_flight_per_org" json:"max_in_flight_per_org"`
	// MaxInFlightBodyBytes caps total request body bytes currently in progress
	// across all data-plane requests; past it the gateway answers 503 with
	// Retry-After: 1, except to an org inside MaxOrgInFlightBodyBytes, which may
	// use a quarter more. One body larger than the cap counts as the whole
	// cap, so it runs when nothing else does. Long lists of short entries count for
	// the memory they take (middleware.RoomForEntries), and a batch counts until it ends
	// (middleware.BatchRoom). A request waits for room first, for up to half of its
	// time. Defaults to DefaultMaxInFlightBodyBytes(); 0 or less turns the total
	// body-byte gate off, and the per-org one with it unless that is set.
	// AGENTCC_MAX_IN_FLIGHT_BODY_BYTES overrides it.
	MaxInFlightBodyBytes int64 `yaml:"max_in_flight_body_bytes" json:"max_in_flight_body_bytes"`
	// maxInFlightBodyBytesSet: the file or the environment gave it, also when it
	// gave the default's number.
	maxInFlightBodyBytesSet bool
	// MaxOrgInFlightBodyBytes is the most request body bytes a single
	// authenticated org has in progress, and what it keeps when
	// MaxInFlightBodyBytes is reached; past it that org's excess requests get 503
	// with Retry-After: 1 without affecting other orgs. An org with no other body
	// in progress may send one larger body. Unset, an org keeps
	// defaultOrgBodyBytes and may hold more; see MaxBodyBytesOfOneOrg. 0 or less
	// turns the per-org body-byte gate off.
	// AGENTCC_MAX_ORG_IN_FLIGHT_BODY_BYTES overrides it.
	MaxOrgInFlightBodyBytes int64 `yaml:"max_org_in_flight_body_bytes" json:"max_org_in_flight_body_bytes"`
	// maxOrgInFlightBodyBytesSet: the file or the environment gave it.
	maxOrgInFlightBodyBytesSet bool
	// MaxWaitingBodies is how many large request bodies of model calls wait for
	// their turn to be decoded, for up to half of their time, and at most half of
	// MaxInFlightCeiling. As many as the CPUs less one, at least one, are decoded at
	// once, so that the checks of the other calls stay fast. The next one gets 503
	// with Retry-After: 1, or takes the place of an organization that has more
	// there. Defaults to DefaultMaxWaitingBodies; 0 or less decodes every body at
	// once. AGENTCC_MAX_WAITING_BODIES overrides it.
	MaxWaitingBodies      int           `yaml:"max_waiting_bodies" json:"max_waiting_bodies"`
	DefaultRequestTimeout time.Duration `yaml:"default_request_timeout" json:"default_request_timeout"`

	// MaxRequestTimeout is the longest a request may run, whatever a client
	// asks for in x-agentcc-timeout or a per-model timeout states. Unset, it
	// becomes WriteTimeout, which is the bound a request used to get anyway.
	// It may be set above WriteTimeout: the middleware holds the response
	// write deadline at this ceiling, so WriteTimeout no longer decides when
	// a request the gateway resolved a deadline for can still answer. An
	// async job writes no response, so Async.MaxJobTimeout bounds it instead.
	MaxRequestTimeout time.Duration `yaml:"max_request_timeout" json:"max_request_timeout"`

	// TrustedProxies are the addresses or CIDRs of the proxies in front of
	// the gateway (load balancer, ingress). Only a request whose TCP peer is
	// one of them has its X-Forwarded-For read, right to left past every
	// trusted entry. Empty, with TrustedHops 0: every IP rule uses the TCP
	// peer address and ignores X-Forwarded-For and X-Real-IP. Read at start-up.
	TrustedProxies []string `yaml:"trusted_proxies" json:"trusted_proxies"`
	// TrustedHops, instead of TrustedProxies, for proxies whose addresses are
	// not known: the client is the TrustedHops-th X-Forwarded-For entry from
	// the right, i.e. the number of entries the proxies append, the client's
	// included. Only safe when every path to the gateway passes through those
	// proxies. Read at start-up.
	TrustedHops int `yaml:"trusted_hops" json:"trusted_hops"`

	// HTTPEnabled serves plain HTTP on Port. Nil means true.
	HTTPEnabled *bool `yaml:"http_enabled" json:"http_enabled,omitempty"`

	// TLS serves HTTPS on its own port, reloading certificates on change.
	TLS ServerTLSConfig `yaml:"tls" json:"tls"`

	// SecurityHeaders sets baseline response security headers.
	SecurityHeaders SecurityHeadersConfig `yaml:"security_headers" json:"security_headers"`

	envErrors []string

	// ConnectorTriggerPublicURL is the gateway's externally visible base URL
	// as a webhook vendor calls it (scheme, host, port if not the default,
	// and any path prefix a proxy adds), with no trailing slash, query,
	// fragment or credentials. Vendors that sign the request URL, such as
	// Twilio (twilio-sha1), are verified against it plus the path and query
	// exactly as received; it must match the URL registered with the vendor
	// character for character. Unset, those trigger endpoints answer 503 and
	// other vendors are unaffected. It is also the base of the webhook
	// addresses that webhook setup shows. Read at start-up.
	ConnectorTriggerPublicURL string `yaml:"connector_trigger_public_url" json:"connector_trigger_public_url"`
}

type ProviderConfig struct {
	AllowAmbientGoogleAuth bool   `yaml:"-" json:"-"`
	OAuthBearer            bool   `yaml:"-" json:"-"`
	BaseURL                string `yaml:"base_url" json:"base_url"`
	APIKey                 string `yaml:"api_key" json:"-"`
	APIFormat              string `yaml:"api_format" json:"api_format"`

	// APIPathPrefix is the version segment placed between base_url and each
	// endpoint — "/v1" unless the provider says otherwise. Set it to "" for an
	// upstream that serves /chat/completions with no version, or to something
	// else entirely (DeepInfra uses /v1/openai). It does not count on
	// api.perplexity.ai, whose APIs differ in it.
	//
	// nil takes the preset's value, or "/v1". A pointer because "" is a
	// meaningful setting distinct from unset. openai-format providers only.
	APIPathPrefix  *string       `yaml:"api_path_prefix" json:"api_path_prefix"`
	DefaultTimeout time.Duration `yaml:"default_timeout" json:"default_timeout"`
	// MaxConcurrent is how many upstream calls one instance of this provider
	// has in flight at once; a streamed call holds its slot until the stream
	// ends. Unset (0): 1024 for a remote provider, 10 for a local or
	// self-hosted one (IsLocalProvider). A value set here always wins.
	MaxConcurrent int `yaml:"max_concurrent" json:"max_concurrent"`
	// ConnPoolSize is how many idle upstream connections the instance keeps
	// per host. Unset (0): 1024 remote, 10 local. A value set here wins.
	ConnPoolSize int `yaml:"conn_pool_size" json:"conn_pool_size"`
	// RateLimit sets optional operator-wide distributed rate limits (shared via
	// Redis across replicas) for this provider entry. Separate from the per-pod
	// MaxConcurrent transport bulkhead above.
	RateLimit *ProviderRateLimitConfig `yaml:"rate_limit" json:"rate_limit,omitempty"`
	// QueueTimeout is the longest a call waits for one of the MaxConcurrent
	// slots. Past it the call is refused before it is sent upstream: 503
	// provider_busy with Retry-After, charged nothing. Unset (0):
	// provider_defaults.queue_timeout, else 5s.
	QueueTimeout time.Duration     `yaml:"queue_timeout" json:"queue_timeout"`
	Headers      map[string]string `yaml:"headers" json:"headers"`
	Models       []string          `yaml:"models" json:"models"`
	Priority     int               `yaml:"priority" json:"priority"`
	Weight       int               `yaml:"weight" json:"weight"`

	// Managed marks a provider whose credentials FutureAGI supplies. Orgs that
	// opt in to managed models may use it; it is billed with the managed
	// markup. Any other global provider stays reserved for internal keys.
	Managed bool `yaml:"managed" json:"managed"`

	// PassUnknownOptions sends the fields of a picture or sound call that the gateway
	// does not know to this provider as they came, for a proxy or a server of one's own.
	// Without it such a call carries what the provider's own pages name. The provider's
	// answer is the answer, also when it refuses such a field.
	PassUnknownOptions bool `yaml:"pass_unknown_options" json:"pass_unknown_options"`

	// UpstreamFeeBps is what the upstream adds on top of model prices, for
	// landed cost. Unset means 550 for an openrouter catalog
	// source and 0 otherwise; read it through EffectiveUpstreamFeeBps.
	UpstreamFeeBps *int `yaml:"upstream_fee_bps" json:"upstream_fee_bps"`
	// UpstreamSlug is the provider's name in OpenRouter's upstream naming,
	// which provider.only, ignore and order match on.
	UpstreamSlug string `yaml:"upstream_slug" json:"upstream_slug"`
	// CatalogSource is where the managed catalog for this provider comes
	// from: "openrouter", "vercel", "openai_compatible" or "price_card".
	CatalogSource string `yaml:"catalog_source" json:"catalog_source"`
	// PriceCardFile prices a price_card source's models.
	PriceCardFile string `yaml:"price_card_file" json:"price_card_file"`
	// ResaleTermsRef names the resale agreement that clears this managed
	// provider for launch. Empty means not cleared; traffic is never blocked
	// by it.
	ResaleTermsRef string `yaml:"resale_terms_ref" json:"resale_terms_ref"`

	// Key rotation.
	Rotation RotationConfig `yaml:"rotation" json:"rotation"`

	// Self-hosted / custom endpoint fields.
	Type         string `yaml:"type" json:"type"`                   // "vllm", "ollama", "lmstudio", "tgi", "custom"
	Local        *bool  `yaml:"local" json:"local"`                 // force local/remote treatment
	SkipTLS      bool   `yaml:"skip_tls" json:"skip_tls"`           // skip TLS verification
	AutoDiscover *bool  `yaml:"auto_discover" json:"auto_discover"` // auto-discover models from /v1/models

	// IgnoreProviderCost makes the gateway price this provider's requests from
	// the model catalogue even when the provider is one whose response states
	// what the request cost (OpenRouter, Perplexity and xAI at their official
	// hosts). An org instance built from this entry inherits it.
	IgnoreProviderCost bool `yaml:"ignore_provider_cost" json:"ignore_provider_cost"`

	// ZDRAttested and DataRegion describe the operator's own contract with
	// this provider. They judge calls served on the operator's credentials;
	// an organization's own provider attestations apply only to calls that
	// use the organization's credentials.
	ZDRAttested bool   `yaml:"zdr_attested" json:"zdr_attested,omitempty"`
	DataRegion  string `yaml:"data_region" json:"data_region,omitempty"`

	// AWS Bedrock credentials (per-provider, overrides env vars).
	AWSAccessKeyID     string `yaml:"aws_access_key_id" json:"-"`
	AWSSecretAccessKey string `yaml:"aws_secret_access_key" json:"-"`
	AWSRegion          string `yaml:"aws_region" json:"aws_region"`

	// Google service account credentials file (for Vertex AI OAuth2 token generation).
	CredentialsFile    string `yaml:"credentials_file" json:"-"`
	ServiceAccountJSON string `yaml:"service_account_json" json:"-"`
	AWSSessionToken    string `yaml:"aws_session_token" json:"-"`

	// DialContext, when set, opens the provider's upstream connections in
	// place of the default dialer. Set by the gateway, not in config.yaml: org
	// providers use it to check every address they connect to.
	DialContext func(ctx context.Context, network, addr string) (net.Conn, error) `yaml:"-" json:"-"`

	// Proxy, when set, picks the proxy for each upstream request, as
	// http.Transport.Proxy does; unset, the provider connects directly. Set by
	// the gateway, not in config.yaml: decision providers use the operator's
	// HTTP_PROXY, HTTPS_PROXY and NO_PROXY. A DialContext that checks addresses
	// needs a Proxy made to match it (netguard.Proxied), since through a proxy
	// it would see only the proxy's address.
	Proxy func(*http.Request) (*url.URL, error) `yaml:"-" json:"-"`

	// Decision transport overrides let OpenAI Decisions use the operator's
	// proxy without changing the same provider's chat connections.
	DecisionDialContext func(ctx context.Context, network, addr string) (net.Conn, error) `yaml:"-" json:"-"`
	DecisionProxy       func(*http.Request) (*url.URL, error)                             `yaml:"-" json:"-"`
}

type LoggingConfig struct {
	Level          string               `yaml:"level" json:"level"`
	Format         string               `yaml:"format" json:"format"` // json, text
	RequestLogging RequestLoggingConfig `yaml:"request_logging" json:"request_logging"`
}

// RequestLoggingConfig controls per-request trace logging.
type RequestLoggingConfig struct {
	Enabled       bool          `yaml:"enabled" json:"enabled"`
	IncludeBodies bool          `yaml:"include_bodies" json:"include_bodies"`
	BufferSize    int           `yaml:"buffer_size" json:"buffer_size"`
	Workers       int           `yaml:"workers" json:"workers"`
	ExcludePaths  []string      `yaml:"exclude_paths" json:"exclude_paths"`
	FlushInterval time.Duration `yaml:"flush_interval" json:"flush_interval"`
}

// CostTrackingConfig controls per-request cost calculation.
type CostTrackingConfig struct {
	Enabled          bool                     `yaml:"enabled" json:"enabled"`
	CustomPricing    map[string]CustomPricing `yaml:"custom_pricing" json:"custom_pricing"`
	AliasCostFactors map[string]float64       `yaml:"alias_cost_factors" json:"alias_cost_factors"`
}

// CustomPricing allows overriding model pricing.
type CustomPricing struct {
	InputPerMTok  float64 `yaml:"input_per_mtok" json:"input_per_mtok"`
	OutputPerMTok float64 `yaml:"output_per_mtok" json:"output_per_mtok"`
}

// ProviderRateLimitConfig holds optional operator-wide distributed rate limits
// for a single gateway provider entry (shared via Redis across replicas).
type ProviderRateLimitConfig struct {
	RPM           int `yaml:"rpm" json:"rpm"`
	TPM           int `yaml:"tpm" json:"tpm"`
	RPS           int `yaml:"rps" json:"rps"`
	MaxConcurrent int `yaml:"max_concurrent" json:"max_concurrent"`
}

// RateLimitConfig controls request rate limiting.
type RateLimitConfig struct {
	Enabled   bool `yaml:"enabled" json:"enabled"`
	GlobalRPM int  `yaml:"global_rpm" json:"global_rpm"`

	// FairShareRPM is this gateway's requests per minute, all organizations
	// together, shared among the organizations sending requests so that one
	// organization's burst cannot starve another: an organization under its
	// fair share (FairShareRPM over the organizations that sent requests in
	// the minute) is admitted however much the others have used, and one at
	// or past it only while the gateway has some of FairShareRPM left. It is
	// counted on each gateway replica, never shared through Redis. 0 is off.
	FairShareRPM int `yaml:"fair_share_rpm" json:"fair_share_rpm"`
}

// CacheConfig controls response caching.
type CacheConfig struct {
	Enabled    bool                `yaml:"enabled" json:"enabled"`
	Backend    string              `yaml:"backend" json:"backend"` // "memory" (default), "disk", "s3", "azure-blob", "gcs", "redis"
	DefaultTTL time.Duration       `yaml:"default_ttl" json:"default_ttl"`
	MaxEntries int                 `yaml:"max_entries" json:"max_entries"`
	Semantic   SemanticCacheConfig `yaml:"semantic" json:"semantic"`
	Edge       CacheEdgeConfig     `yaml:"edge" json:"edge"`
	Disk       DiskCacheConfig     `yaml:"disk" json:"disk"`
	S3         S3CacheConfig       `yaml:"s3" json:"s3"`
	AzureBlob  AzBlobCacheConfig   `yaml:"azure_blob" json:"azure_blob"`
	GCS        GCSCacheConfig      `yaml:"gcs" json:"gcs"`
	Redis      RedisCacheConfig    `yaml:"redis" json:"redis"`

	// MaxSizeBytes caps the memory the replies in the memory backend hold,
	// beside MaxEntries: the least recently used go first, and a reply larger
	// than the cap is not stored. 0 = the default, a quarter of the Go memory
	// limit (80% of the container's memory unless GOMEMLIMIT is set) and at
	// least 64 MiB; negative = no cap. AGENTCC_CACHE_MAX_SIZE_BYTES.
	MaxSizeBytes int `yaml:"max_size_bytes" json:"max_size_bytes"`
}

// SemanticCacheConfig controls the text-match (L2) cache, which answers a
// prompt from a stored one with the same words in the same order.
type SemanticCacheConfig struct {
	Enabled    bool           `yaml:"enabled" json:"enabled"`
	Backend    string         `yaml:"backend" json:"backend"`     // "memory" (default), "qdrant", "weaviate", "pinecone"
	Threshold  float64        `yaml:"threshold" json:"threshold"` // accepted, has no effect
	Dimensions int            `yaml:"dimensions" json:"dimensions"`
	MaxEntries int            `yaml:"max_entries" json:"max_entries"`
	Qdrant     QdrantConfig   `yaml:"qdrant" json:"qdrant"`
	Weaviate   WeaviateConfig `yaml:"weaviate" json:"weaviate"`
	Pinecone   PineconeConfig `yaml:"pinecone" json:"pinecone"`

	// MaxSizeBytes is CacheConfig.MaxSizeBytes for the semantic memory
	// backend, which has a cap of its own: the two add up.
	// AGENTCC_CACHE_SEMANTIC_MAX_SIZE_BYTES.
	MaxSizeBytes int `yaml:"max_size_bytes" json:"max_size_bytes"`
}

// DiskCacheConfig configures the local file-based cache backend.
type DiskCacheConfig struct {
	Directory       string        `yaml:"directory" json:"directory"`
	MaxSizeBytes    int64         `yaml:"max_size_bytes" json:"max_size_bytes"`
	Compress        bool          `yaml:"compress" json:"compress"`
	CleanupInterval time.Duration `yaml:"cleanup_interval" json:"cleanup_interval"`
}

// S3CacheConfig configures the Amazon S3 cache backend.
type S3CacheConfig struct {
	Bucket          string        `yaml:"bucket" json:"bucket"`
	Prefix          string        `yaml:"prefix" json:"prefix"`
	Region          string        `yaml:"region" json:"region"`
	AccessKeyID     string        `yaml:"access_key_id" json:"-"`
	SecretAccessKey string        `yaml:"secret_access_key" json:"-"`
	Timeout         time.Duration `yaml:"timeout" json:"timeout"`
	Compress        bool          `yaml:"compress" json:"compress"`
}

// AzBlobCacheConfig configures the Azure Blob Storage cache backend.
type AzBlobCacheConfig struct {
	Container        string        `yaml:"container" json:"container"`
	Prefix           string        `yaml:"prefix" json:"prefix"`
	ConnectionString string        `yaml:"connection_string" json:"-"`
	SASToken         string        `yaml:"sas_token" json:"-"`
	Timeout          time.Duration `yaml:"timeout" json:"timeout"`
	Compress         bool          `yaml:"compress" json:"compress"`
}

// GCSCacheConfig configures the Google Cloud Storage cache backend.
type GCSCacheConfig struct {
	Bucket          string        `yaml:"bucket" json:"bucket"`
	Prefix          string        `yaml:"prefix" json:"prefix"`
	Project         string        `yaml:"project" json:"project"`
	CredentialsFile string        `yaml:"credentials_file" json:"-"`
	Timeout         time.Duration `yaml:"timeout" json:"timeout"`
	Compress        bool          `yaml:"compress" json:"compress"`
}

// RedisCacheConfig configures the Redis cache backend.
type RedisCacheConfig struct {
	Address   string        `yaml:"address" json:"address"`
	Addresses []string      `yaml:"addresses" json:"addresses"` // for cluster/sentinel
	Password  string        `yaml:"password" json:"-"`
	DB        int           `yaml:"db" json:"db"`
	Mode      string        `yaml:"mode" json:"mode"` // "single", "sentinel", "cluster"
	PoolSize  int           `yaml:"pool_size" json:"pool_size"`
	TLS       bool          `yaml:"tls" json:"tls"`
	KeyPrefix string        `yaml:"key_prefix" json:"key_prefix"`
	Compress  bool          `yaml:"compress" json:"compress"`
	Timeout   time.Duration `yaml:"timeout" json:"timeout"`
}

// QdrantConfig configures the Qdrant vector database backend.
type QdrantConfig struct {
	URL        string        `yaml:"url" json:"url"`
	Collection string        `yaml:"collection" json:"collection"`
	APIKey     string        `yaml:"api_key" json:"-"`
	Timeout    time.Duration `yaml:"timeout" json:"timeout"`
}

// WeaviateConfig configures the Weaviate vector database backend.
type WeaviateConfig struct {
	URL     string        `yaml:"url" json:"url"`
	Class   string        `yaml:"class" json:"class"`
	APIKey  string        `yaml:"api_key" json:"-"`
	Timeout time.Duration `yaml:"timeout" json:"timeout"`
}

// PineconeConfig configures the Pinecone vector database backend.
type PineconeConfig struct {
	URL     string        `yaml:"url" json:"url"`
	APIKey  string        `yaml:"api_key" json:"-"`
	Timeout time.Duration `yaml:"timeout" json:"timeout"`
}

// CacheEdgeConfig configures CDN edge caching.
type CacheEdgeConfig struct {
	Enabled         bool     `yaml:"enabled" json:"enabled"`
	DefaultTTL      int      `yaml:"default_ttl" json:"default_ttl"`           // seconds
	MaxSize         int      `yaml:"max_size" json:"max_size"`                 // max response size in bytes
	CacheableModels []string `yaml:"cacheable_models" json:"cacheable_models"` // empty = all
	RequireOptIn    bool     `yaml:"require_opt_in" json:"require_opt_in"`
}

// GuardrailsConfig controls the guardrail pipeline.
//
// FailOpen decides what happens when a guardrail check errors or times out:
// false (the default) blocks the request, fail closed; true lets it through.
// An organization's own saved fail_open wins over it for that org's checks.
type GuardrailsConfig struct {
	Enabled        bool                     `yaml:"enabled" json:"enabled"`
	FailOpen       bool                     `yaml:"fail_open" json:"fail_open"`
	DefaultTimeout time.Duration            `yaml:"default_timeout" json:"default_timeout"`
	Rules          []GuardrailRuleConfig    `yaml:"rules" json:"rules"`
	Streaming      StreamingGuardrailConfig `yaml:"streaming" json:"streaming"`
}

// StreamingGuardrailConfig controls guardrails on streaming responses.
type StreamingGuardrailConfig struct {
	Enabled       bool   `yaml:"enabled" json:"enabled"`
	CheckInterval int    `yaml:"check_interval" json:"check_interval"` // chars between checks
	FailureAction string `yaml:"failure_action" json:"failure_action"` // "stop", "disclaimer" or "redact"
}

// GuardrailRuleConfig defines a single guardrail rule.
type GuardrailRuleConfig struct {
	Name      string                 `yaml:"name" json:"name"`
	Stage     string                 `yaml:"stage" json:"stage"`   // "pre" or "post"
	Mode      string                 `yaml:"mode" json:"mode"`     // "sync" or "async"
	Action    string                 `yaml:"action" json:"action"` // "block", "warn", "log"
	Threshold float64                `yaml:"threshold" json:"threshold"`
	Timeout   time.Duration          `yaml:"timeout" json:"timeout"`
	Config    map[string]interface{} `yaml:"config" json:"config"`
}

// RoutingConfig controls load balancing and multi-provider routing.
type RoutingConfig struct {
	DefaultStrategy   string                           `yaml:"default_strategy" json:"default_strategy"`
	Failover          FailoverConfig                   `yaml:"failover" json:"failover"`
	Retry             RetryConfig                      `yaml:"retry" json:"retry"`
	CircuitBreaker    CircuitBreakerConfig             `yaml:"circuit_breaker" json:"circuit_breaker"`
	ModelFallbacks    map[string][]string              `yaml:"model_fallbacks" json:"model_fallbacks"`
	ModelTimeouts     map[string]time.Duration         `yaml:"model_timeouts" json:"model_timeouts"`
	Mirror            MirrorConfig                     `yaml:"mirror" json:"mirror"`
	ConditionalRoutes []ConditionalRouteConfig         `yaml:"conditional_routes" json:"conditional_routes"`
	Targets           map[string][]RoutingTargetConfig `yaml:"targets" json:"targets"`
	Complexity        ComplexityConfig                 `yaml:"complexity" json:"complexity"`
	Fastest           FastestConfig                    `yaml:"fastest" json:"fastest"`
	Scheduled         ScheduledConfig                  `yaml:"scheduled" json:"scheduled"`
	Adaptive          AdaptiveConfig                   `yaml:"adaptive" json:"adaptive"`
	ProviderLock      ProviderLockConfig               `yaml:"provider_lock" json:"provider_lock"`
	AccessGroups      AccessGroupsConfig               `yaml:"access_groups" json:"access_groups"`
	OSSBundle         OSSBundleConfig                  `yaml:"oss_bundle" json:"oss_bundle"`
}

// OSSBundleConfig configures dual-mode OSS routing (serverless default vs
// hybrid dedicated SGLang + serverless spillover) and config-driven bundle
// tier policies and campaign guardrails. All commercial limits must be supplied
// explicitly via deployment configuration; unset values fail closed.
type OSSBundleConfig struct {
	Enabled                bool                             `yaml:"enabled" json:"enabled"`
	Mode                   string                           `yaml:"mode" json:"mode"` // "serverless" (default), "hybrid", "dedicated_primary"
	OffPeakStartHourUTC    int                              `yaml:"off_peak_start_hour_utc" json:"off_peak_start_hour_utc"`
	OffPeakEndHourUTC      int                              `yaml:"off_peak_end_hour_utc" json:"off_peak_end_hour_utc"`
	FlashFlipMonthlyUSD    float64                          `yaml:"flash_flip_monthly_usd" json:"flash_flip_monthly_usd"`
	FlagshipFlipMonthlyUSD float64                          `yaml:"flagship_flip_monthly_usd" json:"flagship_flip_monthly_usd"`
	DedicatedTargets       map[string][]OSSTargetConfig     `yaml:"dedicated_targets" json:"dedicated_targets"`
	ServerlessTargets      map[string][]OSSTargetConfig     `yaml:"serverless_targets" json:"serverless_targets"`
	PromoCampaignCapUSD    float64                          `yaml:"promo_campaign_cap_usd" json:"promo_campaign_cap_usd"`
	TasteCampaignCapUSD    float64                          `yaml:"taste_campaign_cap_usd" json:"taste_campaign_cap_usd"`
	TasteDailyCapUSD       float64                          `yaml:"taste_daily_cap_usd" json:"taste_daily_cap_usd"`
	PromoExpiresAt         string                           `yaml:"promo_expires_at" json:"promo_expires_at"`
	PromoTranches          []BundlePromoTrancheConfig       `yaml:"promo_tranches,omitempty" json:"promo_tranches,omitempty"`
	TUIJWTSecret           string                           `yaml:"tui_jwt_secret,omitempty" json:"-"`
	DatacenterCIDRs        []string                         `yaml:"datacenter_cidrs" json:"datacenter_cidrs"`
	ModelRates             map[string]BundleModelRateConfig `yaml:"model_rates,omitempty" json:"model_rates,omitempty"`
	Tiers                  map[string]BundleTierConfig      `yaml:"tiers" json:"tiers"`
}

// BundlePromoTrancheConfig configures one non-carryover promotional budget
// window [Start, End) in RFC3339 UTC format.
type BundlePromoTrancheConfig struct {
	ID    string `yaml:"id" json:"id"`
	Start string `yaml:"start" json:"start"`
	End   string `yaml:"end" json:"end"`
}

// BundleModelRateConfig allows deployment config to override reference per-token
// decimal USD pricing for any canonical bundle model without code changes.
type BundleModelRateConfig struct {
	PromptRateUSD     string `yaml:"prompt_rate_usd" json:"prompt_rate_usd"`
	CompletionRateUSD string `yaml:"completion_rate_usd" json:"completion_rate_usd"`
	CacheReadRateUSD  string `yaml:"cache_read_rate_usd" json:"cache_read_rate_usd"`
	CacheWriteRateUSD string `yaml:"cache_write_rate_usd" json:"cache_write_rate_usd"`
	ReasoningRateUSD  string `yaml:"reasoning_rate_usd" json:"reasoning_rate_usd"`
}

// BundleTierConfig defines one config-driven model bundle tier policy.
type BundleTierConfig struct {
	DisplayName                    string             `yaml:"display_name" json:"display_name"`
	PriceUSD                       float64            `yaml:"price_usd" json:"price_usd"`
	IsTasteTier                    bool               `yaml:"is_taste_tier" json:"is_taste_tier"`
	AllowStaticAPIKey              bool               `yaml:"allow_static_api_key" json:"allow_static_api_key"`
	AllowSlowLane                  bool               `yaml:"allow_slow_lane" json:"allow_slow_lane"`
	SlowLaneWeeklyCapUSD           float64            `yaml:"slow_lane_weekly_cap_usd,omitempty" json:"slow_lane_weekly_cap_usd,omitempty"`
	SlowLaneWeeklyUncapped         bool               `yaml:"slow_lane_weekly_uncapped,omitempty" json:"slow_lane_weekly_uncapped,omitempty"`
	MaxContextTokens               int                `yaml:"max_context_tokens" json:"max_context_tokens"`
	MaxOutputTokens                int                `yaml:"max_output_tokens" json:"max_output_tokens"`
	SlowFallbackMaxOutput          int                `yaml:"slow_fallback_max_output" json:"slow_fallback_max_output"`
	DailyRequestLimit              int64              `yaml:"daily_request_limit" json:"daily_request_limit"`
	Window5hRequestLimit           int64              `yaml:"window_5h_request_limit" json:"window_5h_request_limit"`
	Window5hBps                    int64              `yaml:"window_5h_bps" json:"window_5h_bps"`
	Window5hUncapped               bool               `yaml:"window_5h_uncapped,omitempty" json:"window_5h_uncapped,omitempty"`
	WindowWeeklyBps                int64              `yaml:"window_weekly_bps" json:"window_weekly_bps"`
	WeeklyCOGSCapUSD               float64            `yaml:"weekly_cogs_cap_usd,omitempty" json:"weekly_cogs_cap_usd,omitempty"`
	WeeklyCOGSUncapped             bool               `yaml:"weekly_cogs_uncapped,omitempty" json:"weekly_cogs_uncapped,omitempty"`
	Concurrency                    int64              `yaml:"concurrency" json:"concurrency"`
	FrontierPoolMonthlyUSD         float64            `yaml:"frontier_pool_monthly_usd" json:"frontier_pool_monthly_usd"`
	FrontierWindow5hBps            int64              `yaml:"frontier_window_5h_bps" json:"frontier_window_5h_bps"`
	FrontierWindow5hUncapped       bool               `yaml:"frontier_window_5h_uncapped,omitempty" json:"frontier_window_5h_uncapped,omitempty"`
	FrontierWindowWeeklyBps        int64              `yaml:"frontier_window_weekly_bps" json:"frontier_window_weekly_bps"`
	FrontierConcurrency            int64              `yaml:"frontier_concurrency" json:"frontier_concurrency"`
	FrontierRampDays               int                `yaml:"frontier_ramp_days" json:"frontier_ramp_days"`
	RampedConcurrency              int64              `yaml:"ramped_concurrency" json:"ramped_concurrency"`
	RampedFrontierWindow5hBps      int64              `yaml:"ramped_frontier_window_5h_bps" json:"ramped_frontier_window_5h_bps"`
	RampedFrontierWindow5hUncapped bool               `yaml:"ramped_frontier_window_5h_uncapped,omitempty" json:"ramped_frontier_window_5h_uncapped,omitempty"`
	ModelMonthlyCapsUSD            map[string]float64 `yaml:"model_monthly_caps_usd" json:"model_monthly_caps_usd"`
	AllowedClasses                 []string           `yaml:"allowed_classes" json:"allowed_classes"`
	PromoAllowStaticAPIKey         *bool              `yaml:"promo_allow_static_api_key,omitempty" json:"promo_allow_static_api_key,omitempty"`
	PromoAllowSlowLane             *bool              `yaml:"promo_allow_slow_lane,omitempty" json:"promo_allow_slow_lane,omitempty"`
	PromoMaxContextTokens          int                `yaml:"promo_max_context_tokens,omitempty" json:"promo_max_context_tokens,omitempty"`
	PromoWindow5hBps               int64              `yaml:"promo_window_5h_bps,omitempty" json:"promo_window_5h_bps,omitempty"`
	PromoWindowWeeklyBps           int64              `yaml:"promo_window_weekly_bps,omitempty" json:"promo_window_weekly_bps,omitempty"`
	PromoWeeklyCOGSCapUSD          float64            `yaml:"promo_weekly_cogs_cap_usd,omitempty" json:"promo_weekly_cogs_cap_usd,omitempty"`
	PromoWeeklyCOGSUncapped        bool               `yaml:"promo_weekly_cogs_uncapped,omitempty" json:"promo_weekly_cogs_uncapped,omitempty"`
	PromoConcurrency               int64              `yaml:"promo_concurrency,omitempty" json:"promo_concurrency,omitempty"`
	PromoLabel                     string             `yaml:"promo_label,omitempty" json:"promo_label,omitempty"`
	AutoChargeAfterPromo           *bool              `yaml:"auto_charge_after_promo,omitempty" json:"auto_charge_after_promo,omitempty"`
}

// OSSTargetConfig defines one dedicated or ZDR serverless target for OSS routing.
type OSSTargetConfig struct {
	Provider        string  `yaml:"provider" json:"provider"`
	ModelOverride   string  `yaml:"model_override" json:"model_override"`
	Priority        int     `yaml:"priority" json:"priority"`
	Weight          int     `yaml:"weight" json:"weight"`
	MaxConcurrent   int     `yaml:"max_concurrent" json:"max_concurrent"`
	SaturationRatio float64 `yaml:"saturation_ratio" json:"saturation_ratio"`
	ZDRVerified     bool    `yaml:"zdr_verified" json:"zdr_verified"`
	EvalBatchFill   bool    `yaml:"eval_batch_fill" json:"eval_batch_fill"`
}

// ComplexityConfig controls complexity-based prompt routing.
type ComplexityConfig struct {
	Enabled     bool                            `yaml:"enabled" json:"enabled"`
	DefaultTier string                          `yaml:"default_tier" json:"default_tier"`
	Tiers       map[string]ComplexityTierConfig `yaml:"tiers" json:"tiers"`
	Weights     map[string]float64              `yaml:"weights" json:"weights"`
}

// ComplexityTierConfig defines a complexity tier.
type ComplexityTierConfig struct {
	MaxScore int    `yaml:"max_score" json:"max_score"`
	Model    string `yaml:"model" json:"model"`
	Provider string `yaml:"provider" json:"provider"`
}

// FastestConfig is the settings of fastest-response (race) mode, which is
// accepted and does not run.
type FastestConfig struct {
	MaxConcurrent     int           `yaml:"max_concurrent" json:"max_concurrent"`
	CancelDelay       time.Duration `yaml:"cancel_delay" json:"cancel_delay"`
	ExcludedProviders []string      `yaml:"excluded_providers" json:"excluded_providers"`
}

// ScheduledConfig controls scheduled completions.
type ScheduledConfig struct {
	Enabled          bool          `yaml:"enabled" json:"enabled"`
	MaxPendingJobs   int           `yaml:"max_pending_jobs" json:"max_pending_jobs"`
	ResultTTL        time.Duration `yaml:"result_ttl" json:"result_ttl"`
	MaxScheduleAhead time.Duration `yaml:"max_schedule_ahead" json:"max_schedule_ahead"`
	RetryAttempts    int           `yaml:"retry_attempts" json:"retry_attempts"`
	RetryBackoff     time.Duration `yaml:"retry_backoff" json:"retry_backoff"`
	WorkerCount      int           `yaml:"worker_count" json:"worker_count"`
}

// AdaptiveConfig controls adaptive routing.
type AdaptiveConfig struct {
	Enabled          bool                `yaml:"enabled" json:"enabled"`
	LearningRequests int                 `yaml:"learning_requests" json:"learning_requests"`
	UpdateInterval   time.Duration       `yaml:"update_interval" json:"update_interval"`
	SmoothingFactor  float64             `yaml:"smoothing_factor" json:"smoothing_factor"`
	MinWeight        float64             `yaml:"min_weight" json:"min_weight"`
	SignalWeights    SignalWeightsConfig `yaml:"signal_weights" json:"signal_weights"`
}

// SignalWeightsConfig sets how much each signal contributes to adaptive scoring.
type SignalWeightsConfig struct {
	Latency   float64 `yaml:"latency" json:"latency"`
	ErrorRate float64 `yaml:"error_rate" json:"error_rate"`
	Cost      float64 `yaml:"cost" json:"cost"`
}

// ProviderLockConfig controls provider locking (force specific provider).
type ProviderLockConfig struct {
	Enabled          bool     `yaml:"enabled" json:"enabled"`
	AllowedProviders []string `yaml:"allowed_providers" json:"allowed_providers"`
	DenyProviders    []string `yaml:"deny_providers" json:"deny_providers"`
}

// AccessGroupsConfig maps group names to their definitions.
type AccessGroupsConfig map[string]AccessGroupConfig

// AccessGroupConfig defines a model access group.
type AccessGroupConfig struct {
	Models      []string          `yaml:"models" json:"models"`
	Description string            `yaml:"description" json:"description"`
	Aliases     map[string]string `yaml:"aliases" json:"aliases"`
}

// MirrorConfig controls traffic mirroring for shadow testing. A copy is
// sent unbilled on the target provider's own credentials, the operator's,
// so the gateway mirrors only the operator's own traffic (internal keys and
// license-authorized requests), never a customer key's request, and never
// to a managed provider (validateMirror; the server's mirror guard).
type MirrorConfig struct {
	Enabled          bool `yaml:"enabled" json:"enabled"`
	CaptureResults   bool `yaml:"capture_results" json:"capture_results"`
	MaxStored        int  `yaml:"max_stored" json:"max_stored"`
	FlushIntervalSec int  `yaml:"flush_interval_sec" json:"flush_interval_sec"`
	// MaxConcurrent bounds the number of in-flight async mirror requests.
	// Mirroring is fire-and-forget shadow traffic, so excess is dropped (not
	// queued) once this budget is exhausted, preventing unbounded goroutine and
	// upstream-connection growth under load. Defaults to 64 when unset.
	MaxConcurrent int          `yaml:"max_concurrent" json:"max_concurrent"`
	Rules         []MirrorRule `yaml:"rules" json:"rules"`
}

// MirrorRule defines a single traffic mirroring rule.
type MirrorRule struct {
	SourceModel    string  `yaml:"source_model" json:"source_model"`
	TargetProvider string  `yaml:"target_provider" json:"target_provider"`
	TargetModel    string  `yaml:"target_model" json:"target_model"`
	SampleRate     float64 `yaml:"sample_rate" json:"sample_rate"`
	ExperimentID   string  `yaml:"experiment_id" json:"experiment_id"`
}

// ConditionalRouteConfig defines a rule-based routing override.
type ConditionalRouteConfig struct {
	Name      string            `yaml:"name" json:"name"`
	Priority  int               `yaml:"priority" json:"priority"`
	Condition ConditionConfig   `yaml:"condition" json:"condition"`
	Action    RouteActionConfig `yaml:"action" json:"action"`
}

// ConditionConfig is a recursive condition tree for conditional routing.
type ConditionConfig struct {
	Field string            `yaml:"field" json:"field"`
	Op    string            `yaml:"op" json:"op"`
	Value interface{}       `yaml:"value" json:"value"`
	And   []ConditionConfig `yaml:"$and" json:"$and"`
	Or    []ConditionConfig `yaml:"$or" json:"$or"`
	Not   *ConditionConfig  `yaml:"$not" json:"$not"`
}

// RouteActionConfig defines what happens when a conditional route matches.
type RouteActionConfig struct {
	Provider      string `yaml:"provider" json:"provider"`
	ModelOverride string `yaml:"model_override" json:"model_override"`
}

// FailoverConfig controls automatic failover to alternate providers on error.
type FailoverConfig struct {
	Enabled           bool          `yaml:"enabled" json:"enabled"`
	MaxAttempts       int           `yaml:"max_attempts" json:"max_attempts"`
	OnStatusCodes     []int         `yaml:"on_status_codes" json:"on_status_codes"`
	OnTimeout         bool          `yaml:"on_timeout" json:"on_timeout"`
	PerAttemptTimeout time.Duration `yaml:"per_attempt_timeout" json:"per_attempt_timeout"` // timeout per failover attempt (0 = use parent ctx deadline)
}

// RetryConfig controls per-provider retry with exponential backoff.
type RetryConfig struct {
	Enabled       bool          `yaml:"enabled" json:"enabled"`
	MaxRetries    int           `yaml:"max_retries" json:"max_retries"`
	InitialDelay  time.Duration `yaml:"initial_delay" json:"initial_delay"`
	MaxDelay      time.Duration `yaml:"max_delay" json:"max_delay"`
	Multiplier    float64       `yaml:"multiplier" json:"multiplier"`
	OnStatusCodes []int         `yaml:"on_status_codes" json:"on_status_codes"`
	OnTimeout     bool          `yaml:"on_timeout" json:"on_timeout"`
}

// CircuitBreakerConfig controls per-provider circuit breaking.
type CircuitBreakerConfig struct {
	Enabled           bool          `yaml:"enabled" json:"enabled"`
	FailureThreshold  int           `yaml:"failure_threshold" json:"failure_threshold"`
	SuccessThreshold  int           `yaml:"success_threshold" json:"success_threshold"`
	Cooldown          time.Duration `yaml:"cooldown" json:"cooldown"`
	HalfOpenMaxProbes int           `yaml:"half_open_max_probes" json:"half_open_max_probes"`
	OnStatusCodes     []int         `yaml:"on_status_codes" json:"on_status_codes"`
	GateDirectCalls   bool          `yaml:"gate_direct_calls" json:"gate_direct_calls"`
}

// RoutingTargetConfig defines a single routing target for a model.
type RoutingTargetConfig struct {
	Provider      string `yaml:"provider" json:"provider"`
	Weight        int    `yaml:"weight" json:"weight"`
	Priority      int    `yaml:"priority" json:"priority"`
	ModelOverride string `yaml:"model_override" json:"model_override"`
}

// RBACConfig controls role-based access control.
type RBACConfig struct {
	Enabled     bool                      `yaml:"enabled" json:"enabled"`
	DefaultRole string                    `yaml:"default_role" json:"default_role"`
	Roles       map[string]RBACRoleConfig `yaml:"roles" json:"roles"`
	Teams       map[string]RBACTeamConfig `yaml:"teams" json:"teams"`
}

// RBACRoleConfig defines a role's permissions.
type RBACRoleConfig struct {
	Permissions []string `yaml:"permissions" json:"permissions"`
}

// RBACTeamConfig defines team-level RBAC settings.
type RBACTeamConfig struct {
	Role    string                      `yaml:"role" json:"role"`
	Models  []string                    `yaml:"models" json:"models"`
	Members map[string]RBACMemberConfig `yaml:"members" json:"members"`
}

// RBACMemberConfig defines user-level role override within a team.
type RBACMemberConfig struct {
	Role string `yaml:"role" json:"role"`
}

// BudgetsConfig controls hierarchical spend budgets.
type BudgetsConfig struct {
	Enabled       bool                         `yaml:"enabled" json:"enabled"`
	DefaultPeriod string                       `yaml:"default_period" json:"default_period"` // daily|weekly|monthly|total
	WarnThreshold float64                      `yaml:"warn_threshold" json:"warn_threshold"` // 0-1, e.g. 0.8 = 80%
	Org           *BudgetLevelConfig           `yaml:"org" json:"org,omitempty"`
	Teams         map[string]BudgetLevelConfig `yaml:"teams" json:"teams,omitempty"`
	Users         map[string]BudgetLevelConfig `yaml:"users" json:"users,omitempty"`
	Keys          map[string]BudgetLevelConfig `yaml:"keys" json:"keys,omitempty"`
	Tags          map[string]BudgetLevelConfig `yaml:"tags" json:"tags,omitempty"`
	Hold          BudgetHoldConfig             `yaml:"hold" json:"hold"`
	// DefaultHoldUSD is what a call holds of an org's blocking budgets while
	// it is in flight when it has a price but its cost cannot be estimated
	// before it is sent (a transcription, a page count). A call to a trusted
	// vendor (OpenRouter, Perplexity, xAI) for a model with no price holds it
	// too, as the answer states the cost. A model with no price at any other
	// provider holds nothing, also when the answer states a cost. On a route
	// other than chat it is the most such a call holds: once the budget has
	// recorded a cost, the dearest call since the gateway's start counts instead
	// when that is less.
	DefaultHoldUSD float64 `yaml:"default_hold_usd" json:"default_hold_usd"`
}

// DefaultReserveOutputTokens is managed.reserve_default_output_tokens when it
// is not set.
const DefaultReserveOutputTokens = 4096

// DefaultMaxOutputTokens is managed.default_max_output_tokens when it is not
// set.
const DefaultMaxOutputTokens = 65536

// DefaultBudgetHoldUSD is budgets.default_hold_usd when it is not set.
const DefaultBudgetHoldUSD = 0.10

// Budget hold policies for an unpriced call (BudgetHoldConfig.Unpriced).
const (
	BudgetUnpricedReserveDefault = "reserve_default"
	BudgetUnpricedRefuse         = "refuse"
)

// BudgetHoldConfig makes customer budgets hold before a call. A budget is a
// limit, not a charge.
type BudgetHoldConfig struct {
	Enabled bool `yaml:"enabled" json:"enabled"`
	// Unpriced is what an unpriced call does: hold UnpricedReserveUSD
	// (reserve_default) or refuse.
	Unpriced           string  `yaml:"unpriced" json:"unpriced"`
	UnpricedReserveUSD float64 `yaml:"unpriced_reserve_usd" json:"unpriced_reserve_usd"`
}

// BudgetLevelConfig defines a single budget at any level.
type BudgetLevelConfig struct {
	Limit    float64            `yaml:"limit" json:"limit"`
	Period   string             `yaml:"period" json:"period,omitempty"` // overrides default_period
	Hard     *bool              `yaml:"hard" json:"hard,omitempty"`     // nil = default true
	PerModel map[string]float64 `yaml:"per_model" json:"per_model,omitempty"`
}

// AuditConfig controls audit logging.
type AuditConfig struct {
	Enabled     bool              `yaml:"enabled" json:"enabled"`
	BufferSize  int               `yaml:"buffer_size" json:"buffer_size"`
	MinSeverity string            `yaml:"min_severity" json:"min_severity"` // info|warn|error|critical
	Categories  []string          `yaml:"categories" json:"categories"`     // empty = all
	Sinks       []AuditSinkConfig `yaml:"sinks" json:"sinks"`
}

// AuditSinkConfig defines an audit log sink.
type AuditSinkConfig struct {
	Type    string            `yaml:"type" json:"type"` // stdout|file|webhook
	Path    string            `yaml:"path" json:"path,omitempty"`
	URL     string            `yaml:"url" json:"url,omitempty"`
	Headers map[string]string `yaml:"headers" json:"headers,omitempty"`
}

// OTelConfig controls OpenTelemetry trace and metric export.
type OTelConfig struct {
	Enabled     bool              `yaml:"enabled" json:"enabled"`
	ServiceName string            `yaml:"service_name" json:"service_name"`
	Exporter    string            `yaml:"exporter" json:"exporter"` // "stdout" | "otlp"
	SampleRate  float64           `yaml:"sample_rate" json:"sample_rate"`
	Attributes  map[string]string `yaml:"attributes" json:"attributes"`

	// Endpoint is the OTLP collector base URL, e.g. "http://otel-collector:4318".
	// Required when Exporter is "otlp". "/v1/traces" is appended when the URL
	// carries no path of its own.
	Endpoint string `yaml:"endpoint" json:"endpoint"`

	// Protocol selects the OTLP transport. Only "http/protobuf" is supported;
	// empty means "http/protobuf".
	Protocol string `yaml:"protocol" json:"protocol"`

	// FlushInterval overrides how often buffered spans flush to the collector.
	// Zero keeps the exporter's default (5s).
	FlushInterval time.Duration `yaml:"flush_interval" json:"flush_interval"`

	// Headers are sent on every OTLP request. Hosted collectors authenticate
	// this way, so write credentials as ${VAR} and keep them in the
	// environment rather than in this file.
	Headers map[string]string `yaml:"headers" json:"-"`

	// TracePropagation makes the gateway honour an inbound W3C `traceparent`
	// header: its trace id is adopted and its span id becomes this span's
	// parent, so the gateway span nests under the caller's span instead of
	// standing alone as a second root.
	//
	// Off by default, and deliberately so. A trace whose root span lives in a
	// different backend has no root here, and consumers that key a trace off
	// its root span will not list it. Enable when the caller exports its spans
	// to the same destination as this gateway.
	TracePropagation bool `yaml:"trace_propagation" json:"trace_propagation"`

	// IncludeBodies is off by default, separate from request-log body capture.
	// For MCP, full-content capture exports tool inputs and outputs to the
	// organization's collector and masks known credential formats. Other sensitive
	// content may still be exported. An org admin must also opt in through
	// privacy.trace_content; content mode and retention can further restrict it.
	// Model prompts/completions use the organization's configured privacy redactor.
	IncludeBodies bool `yaml:"include_bodies" json:"include_bodies"`

	// MetadataAttributes additionally emits every caller-supplied metadata key
	// as its own `agentcc.metadata.<key>` span attribute, next to the `metadata`
	// JSON object that is always written. Flat attributes are what a trace
	// backend can filter and group on; the JSON object is one opaque string.
	// nil = default true.
	MetadataAttributes *bool `yaml:"metadata_attributes" json:"metadata_attributes"`

	// CaptureHeaders lists request headers to copy onto the span as
	// `http.request.header.<name>`. Names are matched case-insensitively and a
	// trailing `*` is a prefix wildcard, so "x-acme-*" takes a whole namespace.
	//
	// Empty by default, and an allowlist rather than a blocklist on purpose.
	// Request headers carry credentials — the gateway itself copies x-api-key
	// into Authorization before a span exists — and a trace goes somewhere
	// wider than a log does. A blocklist is a list you can only be wrong about
	// once. Credential headers stay denied even when a wildcard matches them.
	CaptureHeaders []string `yaml:"capture_headers" json:"capture_headers"`

	// PropagateForAgents carries the W3C trace context through agent calls.
	// On by default.
	PropagateForAgents bool `yaml:"propagate_for_agents" json:"propagate_for_agents"`

	// BodyAttributes emits the request body's unknown top-level fields as
	// `agentcc.body.<key>` — an SDK's extra_body, and every OpenAI parameter
	// newer than the field list the request struct knows about
	// (reasoning_effort, parallel_tool_calls, store...). On by default: those
	// are ordinary request knobs, and a span that cannot be filtered by them is
	// missing something the caller assumes is recorded.
	//
	// Scalars only, so a nested object — the shape credentials arrive in when
	// someone passes service-account JSON through extra_body — is never
	// exported. Values are redacted with the privacy config. nil = default true.
	BodyAttributes *bool `yaml:"body_attributes" json:"body_attributes"`

	// RefusalSpansPerSecond caps the SERVER spans exported for requests
	// refused before tracing (the key gate, IP ACL, auth and RBAC refusals),
	// after sampling. Their callers are often unauthenticated, so a
	// key-scanning burst would otherwise fill the export queue and push out
	// spans for real traffic. 0 = the default, 10 per second with a burst of
	// 20; negative = no cap. Refusals past the cap are still counted in the
	// request log and metrics, they only get no span.
	RefusalSpansPerSecond float64 `yaml:"refusal_spans_per_second" json:"refusal_spans_per_second"`
}

// PrometheusConfig controls the Prometheus metrics endpoint.
type PrometheusConfig struct {
	Enabled bool   `yaml:"enabled" json:"enabled"`
	Path    string `yaml:"path" json:"path"` // default: "/-/metrics"
}

// AlertingConfig controls threshold-based alerting.
type AlertingConfig struct {
	Enabled  bool                 `yaml:"enabled" json:"enabled"`
	Rules    []AlertRuleConfig    `yaml:"rules" json:"rules"`
	Channels []AlertChannelConfig `yaml:"channels" json:"channels"`
}

// AlertRuleConfig defines a single alerting rule.
type AlertRuleConfig struct {
	Name      string        `yaml:"name" json:"name"`
	Metric    string        `yaml:"metric" json:"metric"`       // error_count, request_count, cost_total, latency_avg, tokens_total
	Condition string        `yaml:"condition" json:"condition"` // >=, >, <=, <, ==
	Threshold float64       `yaml:"threshold" json:"threshold"`
	Window    time.Duration `yaml:"window" json:"window"`
	Cooldown  time.Duration `yaml:"cooldown" json:"cooldown"`
	Channels  []string      `yaml:"channels" json:"channels"`
}

// AlertChannelConfig defines an alert delivery channel.
type AlertChannelConfig struct {
	Name          string            `yaml:"name" json:"name"`
	Type          string            `yaml:"type" json:"type"` // webhook, slack, teams, google_chat, pagerduty or log
	URL           string            `yaml:"url" json:"url,omitempty"`
	Headers       map[string]string `yaml:"headers" json:"headers,omitempty"`
	SigningSecret string            `yaml:"signing_secret" json:"-"`
	RoutingKey    string            `yaml:"routing_key" json:"-"`
}

type AdminConfig struct {
	Token                       string `yaml:"token" json:"-"`
	PreviousToken               string `yaml:"previous_token" json:"-"`
	TriggerAdminTokenSHA256     string `yaml:"trigger_admin_token_sha256" json:"-"`
	TriggerAdminTokenSHA256Next string `yaml:"trigger_admin_token_sha256_next" json:"-"`
	// ListenAddr binds admin routes (/-/*) to a dedicated internal listener
	// when non-empty (for example "127.0.0.1:8081" or ":8081"). When empty,
	// admin routes are mounted on the main gateway listener.
	ListenAddr string `yaml:"listen_addr" json:"listen_addr,omitempty"`
	// AllowInsecureToken lets the gateway start with an empty, short, default
	// or placeholder admin token. Set only from AGENTCC_ALLOW_INSECURE_ADMIN_TOKEN,
	// never from a config file. Local development only.
	AllowInsecureToken bool `yaml:"-" json:"-"`
	// tokenSet records that admin auth was configured even if the token is
	// empty: the file has an admin.token key, or AGENTCC_ADMIN_TOKEN is present.
	tokenSet bool
}

// RotationConfig controls key rotation for a provider.
type RotationConfig struct {
	Enabled     bool          `yaml:"enabled" json:"enabled"`
	DrainPeriod time.Duration `yaml:"drain_period" json:"drain_period"` // time to keep old key active (default 30s)
}

// ToolPolicyConfig controls tool/function filtering in requests.
type ToolPolicyConfig struct {
	Enabled            bool     `yaml:"enabled" json:"enabled"`
	MaxToolsPerRequest int      `yaml:"max_tools_per_request" json:"max_tools_per_request"`
	DefaultAction      string   `yaml:"default_action" json:"default_action"` // "strip" or "reject"
	Allow              []string `yaml:"allow" json:"allow"`
	Deny               []string `yaml:"deny" json:"deny"`
}

// ClusterConfig controls multi-instance HA mode.
type ClusterConfig struct {
	Enabled           bool          `yaml:"enabled" json:"enabled"`
	NodeID            string        `yaml:"node_id" json:"node_id"`
	RedisURL          string        `yaml:"redis_url" json:"-"`
	HeartbeatInterval time.Duration `yaml:"heartbeat_interval" json:"heartbeat_interval"`
	HeartbeatTTL      time.Duration `yaml:"heartbeat_ttl" json:"heartbeat_ttl"`
	DrainTimeout      time.Duration `yaml:"drain_timeout" json:"drain_timeout"`
}

// EdgeConfig controls edge proxy generation.
type EdgeConfig struct {
	Enabled bool               `yaml:"enabled" json:"enabled"`
	Regions []EdgeRegionConfig `yaml:"regions" json:"regions"`
	Cache   EdgeCacheConfig    `yaml:"cache" json:"cache"`
}

// ControlPlaneConfig configures the connection to the Django control plane.
type ControlPlaneConfig struct {
	URL           string        `yaml:"url" json:"url"`                         // e.g. "http://localhost:8000"
	AdminToken    string        `yaml:"admin_token" json:"-"`                   // shared secret for gateway ↔ Django auth
	WebhookSecret string        `yaml:"webhook_secret" json:"-"`                // shared secret sent as X-Webhook-Secret header
	SyncOnStartup bool          `yaml:"sync_on_startup" json:"sync_on_startup"` // pull all org configs on boot
	SyncInterval  time.Duration `yaml:"sync_interval" json:"sync_interval"`     // periodic re-sync; with a URL, clamped to (0, 60s]

	// LogsWebhookURL optionally sends request logs to a dedicated backend
	// (for example a separate logs-webhook deployment) instead of URL, so a
	// burst of request logs cannot starve the API pods that serve key sync
	// and org configs. Empty means URL. It receives the webhook secret, so it
	// must be an operator-owned http(s) URL without credentials, query or
	// fragment. The /agentcc/webhook/logs/ path is added when missing.
	LogsWebhookURL string `yaml:"logs_webhook_url" json:"logs_webhook_url"`

	// KeySyncGrace is how long after a key is created through the admin API
	// (POST /-/keys) a key sync whose list lacks it still keeps it. The app
	// creates a key on the gateway first and stores its own row when its
	// request ends, about a second later, so a sync whose list was fetched in
	// between misses the new key. The window only has to cover that store
	// latency; it does not depend on SyncInterval. Raise it only if the app's
	// key-create request can take longer than this after the gateway answers.
	// A longer window also keeps a key the app deleted before any sync listed
	// it for longer. 0 means DefaultKeySyncGrace.
	KeySyncGrace time.Duration `yaml:"key_sync_grace" json:"key_sync_grace"`

	// OrgSyncMaxBytes is the most bytes of org configs the gateway reads in
	// one load. A load above it fails as a whole: the gateway keeps the
	// configs it has, and one that has just started does not get ready. Raise
	// it, with the gateway's memory, before the configs of all orgs together
	// reach it. 0 or less means DefaultOrgSyncMaxBytes.
	OrgSyncMaxBytes int `yaml:"org_sync_max_bytes" json:"org_sync_max_bytes"`
}

// LogsWebhookBase is the base URL request logs are posted to: the dedicated
// LogsWebhookURL when set, otherwise the control plane URL.
func (c ControlPlaneConfig) LogsWebhookBase() string {
	if v := strings.TrimSpace(c.LogsWebhookURL); v != "" {
		return v
	}
	return c.URL
}

// SyncsKeys reports whether the gateway has a control plane. In that mode
// periodic key sync cannot be disabled: it carries membership revocations.
func (c ControlPlaneConfig) SyncsKeys() bool {
	return c.URL != ""
}

// KeySyncContractMaxMS is the contract number GATEWAY_KEY_SYNC_INTERVAL_MAX_MS_R21C:
// from the control plane's revoke answer to every replica refusing the key, at
// most this many milliseconds. It is one sync interval (BoundKeySyncInterval,
// 60 s) plus one key fetch and its timeout, with room for one retry.
const KeySyncContractMaxMS = 90000

// BoundKeySyncInterval enforces the maximum revocation propagation interval.
func (c *ControlPlaneConfig) BoundKeySyncInterval() {
	if c.URL != "" && (c.SyncInterval <= 0 || c.SyncInterval > time.Minute) {
		slog.Warn("control plane sync_interval clamped to 60s", "configured", c.SyncInterval.String())
		c.SyncInterval = time.Minute
	}
}

// DefaultKeySyncGrace is the key sync grace window when none is configured:
// many times the app's usual store latency, short enough that a key deleted in
// the app right after it was created does not outlive it by much.
const DefaultKeySyncGrace = 30 * time.Second

// EffectiveKeySyncGrace returns KeySyncGrace when set, else
// DefaultKeySyncGrace.
func (c ControlPlaneConfig) EffectiveKeySyncGrace() time.Duration {
	if c.KeySyncGrace > 0 {
		return c.KeySyncGrace
	}
	return DefaultKeySyncGrace
}

// DefaultOrgSyncMaxBytes is the most bytes of one org config load when none is
// configured: 50 full pages, five times the size that logs a warning.
const DefaultOrgSyncMaxBytes = 500 << 20

// EffectiveOrgSyncMaxBytes returns OrgSyncMaxBytes when set, else
// DefaultOrgSyncMaxBytes.
func (c ControlPlaneConfig) EffectiveOrgSyncMaxBytes() int {
	if c.OrgSyncMaxBytes > 0 {
		return c.OrgSyncMaxBytes
	}
	return DefaultOrgSyncMaxBytes
}

// EnvAllowPrivateProviderURLs names the env var behind
// OrgProvidersConfig.AllowPrivateURLs. The Django backend reads the same name
// for model discovery and saving providers, so one setting covers both.
const EnvAllowPrivateProviderURLs = "AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS"

// OrgProvidersConfig governs the providers orgs configure through the control
// plane (not the ones in this file's providers section, which are trusted).
type OrgProvidersConfig struct {
	// AllowPrivateURLs lets an org provider's base_url point at private and
	// LAN addresses (RFC 1918, 100.64.0.0/10, fc00::/7, and host names such
	// as Docker service names that resolve to them): a local Ollama or vLLM.
	// Off by default, since on a shared gateway it lets any org reach
	// internal hosts. Loopback, link-local, cloud metadata, multicast and
	// unspecified addresses stay refused regardless.
	AllowPrivateURLs bool `yaml:"allow_private_urls" json:"allow_private_urls"`
}

// EdgeRegionConfig defines a backend region for edge routing.
type EdgeRegionConfig struct {
	Name    string `yaml:"name" json:"name"`
	Backend string `yaml:"backend" json:"backend"`
	Weight  int    `yaml:"weight" json:"weight"`
}

// EdgeCacheConfig controls edge-level caching.
type EdgeCacheConfig struct {
	Enabled    bool `yaml:"enabled" json:"enabled"`
	DefaultTTL int  `yaml:"default_ttl" json:"default_ttl"` // seconds
	MaxSize    int  `yaml:"max_size" json:"max_size"`       // max cached response size in bytes
}

// CORSConfig controls Cross-Origin Resource Sharing headers.
type CORSConfig struct {
	Enabled          bool     `yaml:"enabled" json:"enabled"`
	AllowedOrigins   []string `yaml:"allowed_origins" json:"allowed_origins"` // e.g. ["https://app.example.com", "*"]
	AllowedMethods   []string `yaml:"allowed_methods" json:"allowed_methods"` // e.g. ["GET", "POST", "OPTIONS"]
	AllowedHeaders   []string `yaml:"allowed_headers" json:"allowed_headers"` // e.g. ["Authorization", "Content-Type"]
	ExposedHeaders   []string `yaml:"exposed_headers" json:"exposed_headers"` // headers the browser can read
	MaxAge           int      `yaml:"max_age" json:"max_age"`                 // preflight cache seconds (default 86400)
	AllowCredentials bool     `yaml:"allow_credentials" json:"allow_credentials"`
}

// AllowsAnyOrigin reports whether the CORS middleware treats the origin list
// as a wildcard: empty, or exactly ["*"]. A "*" alongside other entries is a
// literal entry, not a wildcard.
func (c CORSConfig) AllowsAnyOrigin() bool {
	o := c.AllowedOrigins
	return len(o) == 0 || (len(o) == 1 && o[0] == "*")
}

// IPACLConfig controls IP-based access control lists.
type IPACLConfig struct {
	Enabled        bool     `yaml:"enabled" json:"enabled"`
	TrustedProxies int      `yaml:"trusted_proxies" json:"trusted_proxies"` // read only on the video routes, and only while neither server.trusted_proxies nor server.trusted_hops is set (start-up warning)
	Allow          []string `yaml:"allow" json:"allow"`                     // allowed IPs/CIDRs (empty = all allowed)
	Deny           []string `yaml:"deny" json:"deny"`                       // denied IPs/CIDRs (takes precedence over allow)
}

// DefaultConfig returns sensible defaults.
// DefaultConfig starts a new configuration. Persist these settings when authoring
// one; a file without them must keep its original admission policy on reload.
func DefaultConfig() *Config {
	cfg := loadDefaults()
	cfg.Routing.CircuitBreaker.HalfOpenMaxProbes = 1
	cfg.Routing.CircuitBreaker.GateDirectCalls = true
	return cfg
}

// DefaultMaxInFlight is the admission gate's default: 64 concurrent requests
// per usable CPU, and never fewer than 512. Without a gate, a burst past a few
// thousand concurrent requests piles up on the Redis pool, and the auth and
// quota lookups that time out there fail requests for valid keys.
// DefaultRedisPoolSize scales the Redis connection pool with available CPUs
// (at least 64) so high-concurrency standalone nodes avoid pool starvation.
func DefaultRedisPoolSize() int {
	return max(runtime.GOMAXPROCS(0)*16, 64)
}

// DefaultMaxWaitingBodies is the default of server.max_waiting_bodies. The
// room in memory allows fewer of the larger ones.
const DefaultMaxWaitingBodies = 512

func DefaultMaxInFlight() int {
	return max(runtime.GOMAXPROCS(0)*64, 512)
}

// DefaultMaxInFlightBodyBytes is the default of server.max_in_flight_body_bytes:
// what fits the Go memory limit, which the gateway sets at start from its
// container's memory. It plans 160 MiB for the live heap of an idle gateway,
// whose process shows more because Go keeps free heap, 80 MiB for the sockets
// of a flood of refused connections, and five times its body for a chat request
// in progress. Five times the limit and the quarter that organizations may use
// past it leave a tenth of the rest free. caches is the memory the response
// caches may fill. The answers get their part first, see allAnswerBytes. It stops at
// maxDefaultInFlightBodyBytes. 0, no gate, without such a limit.
func DefaultMaxInFlightBodyBytes(caches int64) int64 {
	free, ok := freeMemory(caches)
	if !ok {
		return 0
	}
	return min(max((free-allAnswerBytes(free))/memoryPerBodyByte, 16<<20), maxDefaultInFlightBodyBytes)
}

// freeMemory is what the Go memory limit leaves for requests, ok is false without one.
func freeMemory(caches int64) (free int64, ok bool) {
	limit := debug.SetMemoryLimit(-1)
	return limit - idleMemory - caches, limit != math.MaxInt64
}

// answerBytes is a fifth of free for the large answers, and enough for one whole answer of
// the largest size beside others.
func answerBytes(free int64) int64 { return max(free/5, 120<<20) }

// smallAnswerBytes is a tenth of free, beside answerBytes: small is for answers that are
// not large, and begun for what has arrived of the large ones before they get their place.
func smallAnswerBytes(free int64) (small, begun int64) {
	free = max(free, 0)
	return free / 35, free / 14
}

// allAnswerBytes is answerBytes, and a quarter of it more for the smallest answers, which
// are not counted, and smallAnswerBytes.
func allAnswerBytes(free int64) int64 {
	small, begun := smallAnswerBytes(free)
	return answerBytes(free)/4*5 + small + begun
}

// AnswerBytes is the memory that the answers of models may take together while the
// gateway reads them, works on them and sends them, 0 for no limit. bodies is the memory
// that the default budget for request bodies stands for, of which they may borrow.
func (c *Config) AnswerBytes() (own, bodies int64) {
	caches := c.Cache.memoryBytes()
	free, ok := freeMemory(caches)
	if !ok {
		return 0, 0
	}
	return answerBytes(free), DefaultMaxInFlightBodyBytes(caches) * 5
}

// SmallAnswerBytes is the memory that AnswerBytes leaves out, see smallAnswerBytes.
func (c *Config) SmallAnswerBytes() (small, begun int64) {
	free, ok := freeMemory(c.Cache.memoryBytes())
	if !ok {
		return 0, 0
	}
	return smallAnswerBytes(free)
}

// HeldStreamBytes is what the streams that are held for a check may take together before
// the gateway packs more of them, 0 for no limit. With a quarter of what is free, as
// measured, streams of the usual length are not packed, and many long ones fit at once.
func (c *Config) HeldStreamBytes() int64 {
	free, ok := freeMemory(c.Cache.memoryBytes())
	if !ok {
		return 0
	}
	return max(free/4, 16<<20)
}

// What DefaultMaxInFlightBodyBytes plans for a gateway without requests, and for each
// byte of its limit.
const (
	idleMemory        = 240 << 20
	memoryPerBodyByte = 7
)

// BatchResultsBytes is what the results that batches keep in memory may use on top of
// what they borrow from the request bodies: the memory that no other limit plans for, and
// never less than least. most is the limit of both: a quarter of what requests and results
// share beside the answers of models stays free for calls. whole is the limit of one batch
// that is alone with its results: what fits beside its running calls, and never more than
// nine tenths of the limit. All are 0 without a Go memory limit: then nothing limits the
// results.
func (c *Config) BatchResultsBytes() (room, least, most, whole int64) {
	caches := c.Cache.memoryBytes()
	free, ok := freeMemory(caches)
	if !ok {
		return 0, 0, 0, 0
	}
	limit := free + idleMemory
	whole = min(limit-besideResults, limit/10*9)
	least = max(debug.SetMemoryLimit(-1)/32, 24<<20)
	free -= allAnswerBytes(free)
	return roomForBatchResults(free-memoryPerBodyByte*c.Server.MaxInFlightBodyBytes, least), least, free - free/4, whole
}

// besideResults is what a gateway needs beside the results of one large batch, as
// measured.
const besideResults = 185 << 20

// maxBatchResults: a gateway that keeps more than this for an hour needs Redis.
const maxBatchResults = 2 << 30

// roomForBatchResults is the room for results when the other limits leave rest of the
// Go memory limit.
func roomForBatchResults(rest, least int64) int64 { return min(max(rest, least), maxBatchResults) }

// maxDefaultInFlightBodyBytes: with more memory than this needs, the CPU and not
// the memory decides how many large bodies end in time, and more of them at once
// slow down every small request.
const maxDefaultInFlightBodyBytes = 256 << 20

// What one org gets of a limit for request bodies, in sixteenths, unless an
// operator sets it. Two orgs that send as much as they can leave a quarter of the
// limit to the others. A small limit goes to one org alone up to
// minMaxOrgBodyBytes.
const (
	maxOrgBodySixteenths  = 6 // the most it holds at any time
	keptOrgBodySixteenths = 5 // what it keeps when the limit is full
	minMaxOrgBodyBytes    = 64 << 20
)

// defaultOrgBodyBytes is the default of server.max_org_in_flight_body_bytes for
// a limit of total bytes.
func defaultOrgBodyBytes(total int64) int64 {
	return max(total, 0) / 16 * keptOrgBodySixteenths
}

// MaxBodyBytesOfOneOrg is the most request body bytes that one org holds at any
// time: a MaxOrgInFlightBodyBytes that an operator set, else more than it keeps
// when the limit is full. 0 is no maximum.
func (s ServerConfig) MaxBodyBytesOfOneOrg() int64 {
	if s.maxOrgInFlightBodyBytesSet || s.MaxOrgInFlightBodyBytes <= 0 {
		return max(s.MaxOrgInFlightBodyBytes, 0)
	}
	return max(s.MaxInFlightBodyBytes/16*maxOrgBodySixteenths, minMaxOrgBodyBytes)
}

// minDefaultCacheBytes is the default limit of a memory cache when the process
// has no Go memory limit to take a share of, and the least that share may be.
const minDefaultCacheBytes = 64 << 20

// CacheMaxBytes turns a cache's max_size_bytes setting into its limit, where 0
// is no limit. Unset (0) is a quarter of the Go memory limit, which the gateway
// sets at start from its container's memory: a fixed default would be too much
// for a small gateway or too little for a large one. Negative is no limit.
func CacheMaxBytes(configured int, goMemLimit int64) int64 {
	switch {
	case configured > 0:
		return int64(configured)
	case configured < 0:
		return 0
	case goMemLimit == math.MaxInt64:
		return minDefaultCacheBytes
	default:
		return max(goMemLimit/4, minDefaultCacheBytes)
	}
}

// memoryBytes is what the caches that run in this process's memory may fill.
func (c CacheConfig) memoryBytes() int64 {
	var n int64
	if c.Enabled && (c.Backend == "" || c.Backend == "memory") {
		n = CacheMaxBytes(c.MaxSizeBytes, debug.SetMemoryLimit(-1))
	}
	if s := c.Semantic; c.Enabled && s.Enabled && (s.Backend == "" || s.Backend == "memory") {
		n += CacheMaxBytes(s.MaxSizeBytes, debug.SetMemoryLimit(-1))
	}
	return n
}

// MaxInFlightCeiling is the number of requests past which every caller is
// refused: the default MaxInFlight and half as much again, which only
// organizations below their share may use. A MaxInFlight an operator set is
// never exceeded, and without a per-org share it is MaxInFlight too.
func (s ServerConfig) MaxInFlightCeiling() int {
	if s.maxInFlightSet || s.MaxInFlight <= 0 || s.EffectiveMaxInFlightPerOrg() <= 0 {
		return s.MaxInFlight
	}
	return s.MaxInFlight + s.MaxInFlight/2
}

// MaxBatchItemsInFlight is how many items of batches run at once: half of MaxInFlight,
// and of one organization half of a MaxInFlightPerOrg that is set, but at least one.
// 0 is no limit.
func (s ServerConfig) MaxBatchItemsInFlight() (all, ofOrg int) {
	if s.MaxInFlight <= 0 {
		return 0, 0
	}
	if s.MaxInFlightPerOrg > 0 {
		ofOrg = max(s.EffectiveMaxInFlightPerOrg()/2, 1)
	}
	return max(s.MaxInFlight/2, 1), ofOrg
}

// LongToolCalls is how many tool calls may go on past the 30 seconds that a call has
// when nobody set its time: a quarter of MaxInFlight, and of one organization a 32nd,
// or a quarter of a smaller MaxInFlightPerOrg that is set. Tools that hang so leave the
// requests of everybody else their places.
func (s ServerConfig) LongToolCalls() (all, ofOrg int) {
	inFlight := s.MaxInFlight
	if inFlight <= 0 {
		inFlight = DefaultMaxInFlight()
	}
	all = inFlight / 4
	ofOrg = min(max(inFlight/32, 1), all)
	if s.MaxInFlightPerOrg > 0 {
		ofOrg = min(ofOrg, s.EffectiveMaxInFlightPerOrg()/4)
	}
	return all, ofOrg
}

// EffectiveMaxInFlightPerOrg returns the active per-organization in-flight
// request share: an explicit positive MaxInFlightPerOrg (capped at MaxInFlight
// when MaxInFlight > 0), 0 when disabled by a negative value, or, when unset
// (0), a quarter of the default MaxInFlight and 0 for a MaxInFlight an operator
// set.
func (s ServerConfig) EffectiveMaxInFlightPerOrg() int {
	if s.MaxInFlightPerOrg < 0 {
		return 0
	}
	if s.MaxInFlightPerOrg > 0 {
		if s.MaxInFlight > 0 && s.MaxInFlightPerOrg > s.MaxInFlight {
			return s.MaxInFlight
		}
		return s.MaxInFlightPerOrg
	}
	if s.maxInFlightSet {
		return 0
	}
	return s.MaxInFlight / 4
}

// loadDefaults contains only defaults compatible with an existing deployment.
func loadDefaults() *Config {
	return &Config{
		Video: defaultVideoConfig(),
		Server: ServerConfig{
			Port:                    8080,
			Host:                    "0.0.0.0",
			ReadHeaderTimeout:       5 * time.Second,
			ReadTimeout:             60 * time.Second,
			WriteTimeout:            300 * time.Second,
			IdleTimeout:             120 * time.Second,
			ShutdownTimeout:         30 * time.Second,
			MaxRequestBodySize:      50 * 1024 * 1024, // 50MB
			MaxHeaderBytes:          1 << 20,          // 1MB (matches Go's default)
			MaxInFlight:             DefaultMaxInFlight(),
			MaxInFlightBodyBytes:    DefaultMaxInFlightBodyBytes(0),
			MaxOrgInFlightBodyBytes: defaultOrgBodyBytes(DefaultMaxInFlightBodyBytes(0)),
			MaxWaitingBodies:        DefaultMaxWaitingBodies,
			DefaultRequestTimeout:   60 * time.Second,
			// Unset: Load reads it as WriteTimeout, whatever that is set to.
			MaxRequestTimeout: 0,
			TLS: ServerTLSConfig{
				Port:           DefaultTLSPort,
				MinVersion:     DefaultTLSMinVersion,
				ReloadInterval: DefaultTLSReloadInterval,
			},
			SecurityHeaders: SecurityHeadersConfig{
				HSTSMaxAge: DefaultHSTSMaxAge,
			},
		},
		ModelDatabase: ModelDatabaseConfig{
			CatalogueURL:          "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json",
			CatalogueSyncInterval: 24 * time.Hour,
		},
		Providers: make(map[string]ProviderConfig),
		ModelMap:  make(map[string]string),
		LicenseAuth: LicenseAuthConfig{
			Issuer:               "https://licenses.futureagi.com",
			Audience:             "futureagi-agentcc-gateway",
			TokenType:            "futureagi-managed-service-token",
			ClockSkewSeconds:     300,
			RuntimeStateRequired: true,
		},
		CostTracking: CostTrackingConfig{Enabled: true},
		Managed: ManagedConfig{
			MarkupPercent:              0,
			ToolMarkupPercent:          0,
			RequireCredits:             true,
			GrantOnlyCredits:           false,
			CatalogRefresh:             6 * time.Hour,
			RequireRedis:               true,
			HoldTTL:                    15 * time.Minute,
			ReserveDefaultOutputTokens: DefaultReserveOutputTokens,
			DefaultMaxOutputTokens:     DefaultMaxOutputTokens,
			UnpricedReserveUSD:         0.10,
			UpstreamKeyMode:            UpstreamKeyModeShared,
			AccountMissingRetryAfter:   30 * time.Second,
			ProcessingFeeBps:           320,
			SpendGuard:                 DefaultSpendGuard(),
			StoppedStreams: StoppedStreamsConfig{
				CostLookups: []time.Duration{2 * time.Second, 5 * time.Second, 10 * time.Second, 20 * time.Second, 40 * time.Second,
					time.Minute, 2 * time.Minute, 5 * time.Minute, 10 * time.Minute},
				MaxPending:       2000,
				MaxPendingPerOrg: 500,
				MaxLookups:       16,
			},
		},
		Catalog: CatalogConfig{
			HistorySize:      50,
			KeepSnapshots:    10,
			BlockedModels:    []string{},
			EndpointsRefresh: 6 * time.Hour,
			EndpointsRPS:     5,
			// ThoughtSignatureModels is unset (nil) by default, which leaves
			// the eligibility engine's own rule: every Gemini model of
			// generation 3 or later.
		},
		Generations: GenerationsConfig{TTL: 72 * time.Hour},
		Idempotency: IdempotencyConfig{TTL: 24 * time.Hour, MaxBodyBytes: 1 << 20},
		RuntimeTokens: RuntimeTokensConfig{
			Audience:  "futureagi-agentcc-gateway",
			MaxTTL:    MaxRuntimeTokenTTL,
			ClockSkew: 60 * time.Second,
		},
		Privacy:      PrivacyConfig{DefaultContentMode: "full"},
		OTel:         OTelConfig{PropagateForAgents: true},
		RateLimiting: RateLimitConfig{Enabled: true},
		Cache: CacheConfig{
			Enabled:    false,
			DefaultTTL: 5 * time.Minute,
			MaxEntries: 10000,
		},
		Guardrails: GuardrailsConfig{
			Enabled:        false,
			FailOpen:       false,
			DefaultTimeout: 5 * time.Second,
		},
		Logging: LoggingConfig{
			Level:  "info",
			Format: "json",
			RequestLogging: RequestLoggingConfig{
				Enabled:    true,
				BufferSize: 4096,
				Workers:    2,
			},
		},
		Assistants: AssistantsConfig{
			Enabled: true,
		},
		MCP: MCPConfig{
			CatalogEnabled:        true,
			VirtualServersEnabled: true,
			Enabled:               false,
			Endpoint:              "/mcp",
			MaxAgentDepth:         10,
			SessionTTL:            30 * time.Minute,
			Separator:             "_",
			MaxBodyBytes:          4 << 20,
			MaxResultBytes:        8 << 20,
			Protocol: MCPProtocolConfig{
				Versions:       MCPProtocolVersions(),
				LegacySessions: true,
				HTTPSSE:        true,
			},
			Stdio: MCPStdioConfig{
				Enabled:            true,
				Launcher:           "local",
				BaseEnv:            []string{"PATH", "HOME", "LANG", "TMPDIR"},
				Grace:              5 * time.Second,
				MaxMessageBytes:    16 << 20,
				StderrMaxLineBytes: 1024,
			},
			OAuthAdapters:        MCPOAuthAdaptersConfig{RefreshSkew: 120 * time.Second, RetryOnceOn401: true},
			Approvals:            MCPApprovalsConfig{DefaultTTL: 15 * time.Minute},
			RateLimit:            MCPRateLimitConfig{Replicas: 1},
			CallbackMaxCalls:     20,
			ResponsesPassthrough: MCPResponsesPassthroughConfig{Managed: "deny", BYOK: "allow"},
			Shaping: MCPShapingConfig{
				DefaultBudgetBytes: 65536,
				PreviewBytes:       2048,
				SpillTTL:           24 * time.Hour,
				SpillMaxBytes:      8 << 20,
			},
		},
		Budgets: BudgetsConfig{
			Hold:           BudgetHoldConfig{Enabled: true, Unpriced: BudgetUnpricedReserveDefault, UnpricedReserveUSD: 0.10},
			DefaultHoldUSD: DefaultBudgetHoldUSD,
		},
		Tools: ToolsConfig{ReserveDefaultUSD: 0.10},
		Runs: RunsConfig{
			Envelopes: RunEnvelopesConfig{MaxTreeDepth: 8, LoopWindow: 50, LoopThreshold: 5, FanoutWindowS: 60},
		},
		Identity: IdentityConfig{ChainMaxHops: 8, GrantCacheTTL: 60 * time.Second},
		Security: SecurityConfig{TrustedHosts: []string{}, ScrubResponseHeaders: true, RequestShield: true},
		Responses: ResponsesConfig{
			Hollow: HollowConfig{Mode: "shadow", MaxHollowRetries: 1, BYOK: "flag", AbsorbCapUSDPerOrgDay: 1.00},
		},
		Telemetry: TelemetryConfig{OverheadHeader: true},
		A2A: A2AConfig{
			Enabled: false,
			Card: A2ACardConfig{
				Name:        "Agentcc LLM Gateway",
				Description: "Route to any LLM with guardrails, caching, and observability",
				Version:     "1.0.0",
			},
		},
	}
}

// Load reads config from a YAML/JSON file and overrides with env vars.
func Load(path string) (*Config, error) {
	cfg := loadDefaults()
	if err := cfg.loadDeploymentProfile(); err != nil {
		return nil, err
	}

	if path != "" {
		if err := loadFromFile(cfg, path); err != nil {
			if cfg.IsHosted() {
				return nil, fmt.Errorf("hosted configuration file is invalid or unavailable")
			}
			return nil, fmt.Errorf("loading config file: %w", err)
		}
	}

	loadFromEnv(cfg)
	if !cfg.authEnabledSet {
		cfg.Auth.Enabled = true
		if !cfg.IsHosted() {
			slog.Warn(
				"authentication enabled by default; configure auth.keys or control_plane, or set auth.enabled=false (AGENTCC_AUTH_ENABLED=false) to disable",
			)
		}
	}
	// Choose the implicit self-hosted default only after effective keys resolve.
	if !cfg.IsHosted() {
		keys := cfg.MCP.StateKeys[:0]
		for _, key := range cfg.MCP.StateKeys {
			if strings.TrimSpace(key) != "" {
				keys = append(keys, key)
			}
		}
		cfg.MCP.StateKeys = keys
		if !cfg.mcpEnabledSet {
			cfg.MCP.Enabled = len(keys) > 0
			if !cfg.MCP.Enabled {
				slog.Warn("MCP disabled: set AGENTCC_MCP_STATE_KEYS to enable MCP by default")
			}
		}
	}
	cfg.ControlPlane.BoundKeySyncInterval()

	// Presets must supply required fields before validation, not just at registry creation.
	for name, provider := range cfg.Providers {
		before := provider
		ApplyProviderPreset(&provider)
		cfg.Providers[name] = provider
		logPresetDefaults(name, before, provider)
	}

	// The control plane checks the gateway's calls against the same shared
	// admin token (Django's AGENTCC_ADMIN_TOKEN), so a gateway told only the
	// one token can still sync keys and org configs.
	if cfg.ControlPlane.URL != "" && cfg.ControlPlane.AdminToken == "" {
		cfg.ControlPlane.AdminToken = cfg.Admin.Token
	}

	cfg.resolveDependentDefaults()

	// Unset, the ceiling is write_timeout, the bound a request got anyway. A
	// ceiling above it is kept: middleware.Timeout holds the response write
	// deadline at the ceiling, so write_timeout is a default for a client that
	// reads slowly, not a limit on how long a request may take.
	if cfg.IsHosted() && cfg.Server.MaxRequestTimeout < 0 {
		return nil, fmt.Errorf("hosted profile refuses negative server.max_request_timeout")
	}
	if cfg.Server.MaxRequestTimeout <= 0 {
		cfg.Server.MaxRequestTimeout = cfg.Server.WriteTimeout
	}

	if err := cfg.Validate(); err != nil {
		return nil, fmt.Errorf("config validation: %w", err)
	}

	return cfg, nil
}

func expandEnvWithDefaults(s string) string {
	return os.Expand(s, func(expr string) string {
		if idx := strings.Index(expr, ":-"); idx > 0 {
			name, fallback := expr[:idx], expr[idx+2:]
			if val := os.Getenv(name); val != "" {
				return val
			}
			return fallback
		}
		if idx := strings.Index(expr, "-"); idx > 0 {
			name, fallback := expr[:idx], expr[idx+1:]
			if val, ok := os.LookupEnv(name); ok {
				return val
			}
			return fallback
		}
		return os.Getenv(expr)
	})
}

func loadFromFile(cfg *Config, path string) error {
	data, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	if bytes.HasPrefix(data, []byte{0xFF, 0xFE, 0x00, 0x00}) || bytes.HasPrefix(data, []byte{0x00, 0x00, 0xFE, 0xFF}) {
		return fmt.Errorf("config file %s is UTF-32; save it as UTF-8", path)
	}
	if bytes.HasPrefix(data, []byte{0xFF, 0xFE}) || bytes.HasPrefix(data, []byte{0xFE, 0xFF}) {
		return fmt.Errorf("config file %s is UTF-16; save it as UTF-8", path)
	}
	if bytes.IndexByte(data, 0) >= 0 {
		return fmt.Errorf("config file %s holds a NUL byte", path)
	}
	warnUnreadKeys(data)
	// Expand ${VAR}, $VAR, ${VAR:-default}, and ${VAR-default} references from
	// environment variables, leaving conditional-routing operators as written.
	expanded := expandEnv(string(data))
	var doc yaml.Node
	if err := yaml.Unmarshal([]byte(expanded), &doc); err != nil {
		return err
	}
	if doc.Kind != 0 {
		if err := bareZeroHSTSMaxAge(&doc); err != nil {
			return err
		}
		if err := doc.Decode(cfg); err != nil {
			return err
		}
	}
	// A pointer distinguishes an explicit false, or the default's own number,
	// from an omitted setting.
	var presence struct {
		Server struct {
			MaxInFlight             *int   `yaml:"max_in_flight"`
			MaxInFlightBodyBytes    *int64 `yaml:"max_in_flight_body_bytes"`
			MaxOrgInFlightBodyBytes *int64 `yaml:"max_org_in_flight_body_bytes"`
		} `yaml:"server"`
		Auth struct {
			Enabled *bool `yaml:"enabled"`
		} `yaml:"auth"`
		MCP struct {
			Enabled *bool `yaml:"enabled"`
		} `yaml:"mcp"`
	}
	if err := yaml.Unmarshal([]byte(expanded), &presence); err != nil {
		return err
	}
	cfg.authEnabledSet = presence.Auth.Enabled != nil
	cfg.mcpEnabledSet = presence.MCP.Enabled != nil
	cfg.Server.maxInFlightSet = presence.Server.MaxInFlight != nil
	cfg.Server.maxInFlightBodyBytesSet = presence.Server.MaxInFlightBodyBytes != nil
	cfg.Server.maxOrgInFlightBodyBytesSet = presence.Server.MaxOrgInFlightBodyBytes != nil
	return nil
}

// ConditionOperators are the operators a conditional route's condition may
// use (routing evaluates exactly these), and ConditionLogicalKeys the keys
// that combine conditions. In a config file they are written with a leading
// "$", which is also how environment variables are written.
var (
	ConditionOperators   = []string{"$eq", "$ne", "$in", "$nin", "$regex", "$gt", "$lt", "$gte", "$lte", "$exists"}
	ConditionLogicalKeys = []string{"$and", "$or", "$not"}
)

// bareConditionName matches a bare "$name" that is a condition operator or
// logical key and is not the start of a longer name ("$equal" is a variable).
var bareConditionName = func() *regexp.Regexp {
	names := make([]string, 0, len(ConditionOperators)+len(ConditionLogicalKeys))
	for _, n := range append(append([]string{}, ConditionOperators...), ConditionLogicalKeys...) {
		names = append(names, regexp.QuoteMeta(strings.TrimPrefix(n, "$")))
	}
	return regexp.MustCompile(`\$(` + strings.Join(names, "|") + `)([^A-Za-z0-9_]|$)`)
}()

// conditionNameMark stands in for a condition name's "$" while the file is
// expanded; loadFromFile refuses a file holding a NUL byte, so no text of the
// file can be read as the mark.
const conditionNameMark = "\x00agentcc-condition-name\x00"

// expandEnv is os.ExpandEnv for a config file, except that a bare "$name"
// that is a condition operator or logical key ($eq, $and, ...) stays as
// written: it is a YAML key or value, not an environment variable. ${name}
// still expands, as does every other $VAR and ${VAR}.
func expandEnv(s string) string {
	// A match takes the character after the name, so a name written straight
	// after another ("$eq$eq") is found only by a second pass.
	protected := s
	for i := 0; i < 2; i++ {
		protected = bareConditionName.ReplaceAllString(protected, conditionNameMark+"${1}${2}")
	}
	return strings.ReplaceAll(expandEnvWithDefaults(protected), conditionNameMark, "$")
}

// validateConditionalRoutes refuses, at load, a condition whose op is empty
// or not a routing operator, and a condition node that holds field or op
// beside $and, $or or $not, or more than one of those. Each refusal names the
// route's position and the node's path. The router checks the rest of a
// condition when it compiles the routes.
func validateConditionalRoutes(routes []ConditionalRouteConfig) error {
	var check func(at, path string, c ConditionConfig) error
	check = func(at, path string, c ConditionConfig) error {
		var combinators []string
		if len(c.And) > 0 {
			combinators = append(combinators, "$and")
		}
		if len(c.Or) > 0 {
			combinators = append(combinators, "$or")
		}
		if c.Not != nil {
			combinators = append(combinators, "$not")
		}
		if len(combinators) > 1 || (len(combinators) == 1 && (c.Field != "" || c.Op != "")) {
			return fmt.Errorf("%s: %s holds %s; a condition holds field and op or one of $and, $or, $not",
				at, path, strings.Join(append(leafKeys(c), combinators...), " and "))
		}
		for i, child := range c.And {
			if err := check(at, fmt.Sprintf("%s.$and[%d]", path, i), child); err != nil {
				return err
			}
		}
		for i, child := range c.Or {
			if err := check(at, fmt.Sprintf("%s.$or[%d]", path, i), child); err != nil {
				return err
			}
		}
		if c.Not != nil {
			if err := check(at, path+".$not", *c.Not); err != nil {
				return err
			}
		}
		if len(combinators) > 0 {
			return nil
		}
		if !slices.Contains(ConditionOperators, c.Op) {
			return fmt.Errorf("%s: %s op %s (after environment expansion) is not one of %s",
				at, path, expandedOpForMessage(c.Op), strings.Join(ConditionOperators, ", "))
		}
		return nil
	}
	for i, r := range routes {
		if err := check(fmt.Sprintf("routing.conditional_routes[%d] %q", i, r.Name), "condition", r.Condition); err != nil {
			return err
		}
	}
	return nil
}

// expandedOpForMessage is an op as a refusal names it: quoted only when it
// is empty, else only its length, since environment expansion may have put a
// value there, and a value can itself begin with "$".
func expandedOpForMessage(op string) string {
	if op == "" {
		return `""`
	}
	return fmt.Sprintf("of %d characters", len(op))
}

// leafKeys names the leaf keys a condition node sets.
func leafKeys(c ConditionConfig) []string {
	var keys []string
	if c.Field != "" {
		keys = append(keys, "field")
	}
	if c.Op != "" {
		keys = append(keys, "op")
	}
	return keys
}

// warnUnreadKeys logs the keys in a config file that no field reads, which
// the decoder otherwise drops in silence. A typo makes one: in a flow mapping,
// "input_per_token:1e-07" with no space is a key, and the price stays unset.
// Deployed configs still carry keys the gateway no longer reads, so this warns
// and does not fail.
func warnUnreadKeys(data []byte) {
	// $NAME stands in for each ${NAME}, not its value: a mistyped key then
	// cannot carry a secret into the log, and no brace breaks a flow mapping.
	// The type errors the stand-ins cause are not unread keys; they are left out.
	text := os.Expand(string(data), func(name string) string { return "$" + name })
	dec := yaml.NewDecoder(strings.NewReader(text))
	dec.KnownFields(true)
	var typeErr *yaml.TypeError
	if !errors.As(dec.Decode(DefaultConfig()), &typeErr) {
		return
	}
	var unread []string
	for _, e := range typeErr.Errors {
		if strings.Contains(e, "not found in type") {
			unread = append(unread, withoutKeyValue(e))
		}
	}
	if len(unread) > 0 {
		slog.Warn("config: keys the gateway does not read were ignored", "keys", unread)
	}
}

// withoutKeyValue removes a literal value that a missing space pulled into a
// key name.
//
// The typo this warning exists to catch is what makes one. In a flow mapping,
// {api_key:sk-live-...} is a single key named "api_key:sk-live-...", and the
// decoder repeats it whole; the same holds for {token:...}. So the error text
// is exactly where a literal credential turns up, and the warning would
// publish it to every log that reads the gateway's output.
//
// Every colon-attached value is dropped, including one that begins with a
// ${VAR} stand-in. Keeping those looked safe — a stand-in names a variable
// rather than its contents — but a reference and a literal compose:
// {token:${EMPTY_VAR}sk-live-...} expands to a key starting with "$" whose
// remainder is the secret in full. Deciding which bytes after a colon are a
// variable name and which are a credential is not a judgement a startup
// diagnostic should be making, and the key name with its line number already
// finds the typo.
func withoutKeyValue(e string) string {
	const prefix, suffix = "field ", " not found in type "
	at := strings.Index(e, prefix)
	if at < 0 {
		return e
	}
	name, rest, found := strings.Cut(e[at+len(prefix):], suffix)
	if !found {
		return e
	}
	key, _, split := strings.Cut(name, ":")
	if !split {
		return e
	}
	return e[:at+len(prefix)] + key + ":<value omitted>" + suffix + rest
}

// authKeyConfigured reports whether an auth key with the given raw value is
// already present (e.g. loaded from config.yaml), so env seeding doesn't
// clobber an operator's explicit entry.
func authKeyConfigured(keys []AuthKeyConfig, raw string) bool {
	for i := range keys {
		if keys[i].Key == raw {
			return true
		}
	}
	return false
}

// envDuration applies a duration environment variable to dst. A value that
// does not parse keeps the configured one and says so: a bare number is the
// usual mistake, and silence reads as "the environment does not override the
// file".
func envDuration(name string, dst *time.Duration) {
	v := os.Getenv(name)
	if v == "" {
		return
	}
	d, err := time.ParseDuration(v)
	if err != nil {
		slog.Warn("ignoring environment variable: not a duration such as 60s or 3m",
			"env", name, "value", v)
		return
	}
	*dst = d
}

// envInt is envDuration for a plain integer. It reports whether it set dst.
func envInt(name string, dst *int) bool {
	v := os.Getenv(name)
	if v == "" {
		return false
	}
	n, err := strconv.Atoi(v)
	if err != nil {
		slog.Warn("ignoring environment variable: not a whole number",
			"env", name, "value", v)
		return false
	}
	*dst = n
	return true
}

// envInt64 is envInt for a 64-bit integer.
func envInt64(name string, dst *int64) bool {
	v := os.Getenv(name)
	if v == "" {
		return false
	}
	n, err := strconv.ParseInt(v, 10, 64)
	if err != nil {
		slog.Warn("ignoring environment variable: not a whole number",
			"env", name, "value", v)
		return false
	}
	*dst = n
	return true
}

func loadFromEnv(cfg *Config) {
	// A present empty/invalid value is OFF, never a fallback to YAML true.
	for name, dst := range map[string]*bool{
		"AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED":  &cfg.MCP.UpstreamOAuthEnabled,
		"AGENTCC_MCP_CLIENT_OAUTH_ENABLED":    &cfg.MCP.ClientOAuthEnabled,
		"AGENTCC_MCP_K2_APPS_ENABLED":         &cfg.MCP.K2AppsEnabled,
		"AGENTCC_MCP_CATALOG_ENABLED":         &cfg.MCP.CatalogEnabled,
		"AGENTCC_MCP_VIRTUAL_SERVERS_ENABLED": &cfg.MCP.VirtualServersEnabled,
		"AGENTCC_MCP_INTERACTIVE_ELICITATION": &cfg.MCP.InteractiveElicitation,
		"AGENTCC_MCP_LOCAL_LIMITS":            &cfg.MCP.RateLimit.Local,
	} {
		if value, present := os.LookupEnv(name); present {
			value = strings.ToLower(strings.TrimSpace(value))
			*dst = value == "true" || value == "1"
		}
	}
	for name, target := range map[string]*bool{"AGENTCC_VIDEO_ENABLED": &cfg.Video.Enabled, "AGENTCC_VIDEO_KILL_SWITCH": &cfg.Video.KillSwitch} {
		if value, ok := os.LookupEnv(name); ok {
			if b, err := strconv.ParseBool(value); err == nil {
				*target = b
			}
		}
	}
	// The K2 runtime's base URL; validated like the YAML key in Validate.
	if v := strings.TrimSpace(os.Getenv("AGENTCC_MCP_K2_RUNTIME_URL")); v != "" {
		cfg.MCP.Vendors.K2RuntimeURL = v
	}
	envInt("AGENTCC_PORT", &cfg.Server.Port)
	if cfg.Redis.Enabled && cfg.Redis.PoolSize == 0 {
		cfg.Redis.PoolSize = DefaultRedisPoolSize()
	}
	envInt("AGENTCC_REDIS_POOL_SIZE", &cfg.Redis.PoolSize)
	if envInt("AGENTCC_MAX_IN_FLIGHT", &cfg.Server.MaxInFlight) {
		cfg.Server.maxInFlightSet = true
	}
	envInt("AGENTCC_MAX_IN_FLIGHT_PER_ORG", &cfg.Server.MaxInFlightPerOrg)
	if envInt64("AGENTCC_MAX_IN_FLIGHT_BODY_BYTES", &cfg.Server.MaxInFlightBodyBytes) {
		cfg.Server.maxInFlightBodyBytesSet = true
	}
	if envInt64("AGENTCC_MAX_ORG_IN_FLIGHT_BODY_BYTES", &cfg.Server.MaxOrgInFlightBodyBytes) {
		cfg.Server.maxOrgInFlightBodyBytesSet = true
	}
	envInt("AGENTCC_MAX_WAITING_BODIES", &cfg.Server.MaxWaitingBodies)
	if v := os.Getenv("AGENTCC_HOST"); v != "" {
		cfg.Server.Host = v
	}
	if v := os.Getenv("AGENTCC_LOG_LEVEL"); v != "" {
		cfg.Logging.Level = v
	}
	if v, ok := os.LookupEnv("AGENTCC_ADMIN_TOKEN"); ok {
		cfg.Admin.tokenSet = true
		cfg.Admin.Token = v
	}
	if v, ok := os.LookupEnv("AGENTCC_ADMIN_TOKEN_PREVIOUS"); ok {
		cfg.Admin.PreviousToken = v
	}
	if v, ok := os.LookupEnv("AGENTCC_TRIGGER_ADMIN_TOKEN_SHA256"); ok {
		cfg.Admin.TriggerAdminTokenSHA256 = v
	}
	if v, ok := os.LookupEnv("AGENTCC_TRIGGER_ADMIN_TOKEN_SHA256_NEXT"); ok {
		cfg.Admin.TriggerAdminTokenSHA256Next = v
	}
	if v, ok := os.LookupEnv("AGENTCC_ADMIN_LISTEN_ADDR"); ok {
		cfg.Admin.ListenAddr = strings.TrimSpace(v)
	} else {
		cfg.Admin.ListenAddr = strings.TrimSpace(cfg.Admin.ListenAddr)
	}
	if v := os.Getenv(EnvAllowInsecureAdminToken); v != "" {
		if allow, err := strconv.ParseBool(strings.ToLower(strings.TrimSpace(v))); err == nil {
			cfg.Admin.AllowInsecureToken = allow
		} else {
			slog.Warn("ignoring unrecognised value; expected true or false",
				"env", EnvAllowInsecureAdminToken, "value", v)
		}
	}
	envDuration("AGENTCC_DEFAULT_REQUEST_TIMEOUT", &cfg.Server.DefaultRequestTimeout)
	envDuration("AGENTCC_MAX_REQUEST_TIMEOUT", &cfg.Server.MaxRequestTimeout)
	envDuration("AGENTCC_SHUTDOWN_TIMEOUT", &cfg.Server.ShutdownTimeout)
	applyListenerAndSecurityHeaderEnv(cfg)

	// Control plane env overrides.
	if v := os.Getenv("AGENTCC_CONTROL_PLANE_URL"); v != "" {
		cfg.ControlPlane.URL = v
	}
	if v := strings.TrimSpace(os.Getenv("AGENTCC_LOGS_WEBHOOK_URL")); v != "" {
		cfg.ControlPlane.LogsWebhookURL = v
	}
	if v := os.Getenv("AGENTCC_CONTROL_PLANE_TOKEN"); v != "" {
		cfg.ControlPlane.AdminToken = v
	}
	if v := os.Getenv("AGENTCC_SYNC_ON_STARTUP"); v != "" {
		cfg.ControlPlane.SyncOnStartup = v == "true" || v == "1"
	}
	envDuration("AGENTCC_SYNC_INTERVAL", &cfg.ControlPlane.SyncInterval)
	envDuration("AGENTCC_LOG_FLUSH_INTERVAL", &cfg.Logging.RequestLogging.FlushInterval)
	envDuration("AGENTCC_OTLP_FLUSH_INTERVAL", &cfg.OTel.FlushInterval)
	if v := os.Getenv("AGENTCC_KEY_SYNC_GRACE"); v != "" {
		if d, err := time.ParseDuration(v); err == nil {
			cfg.ControlPlane.KeySyncGrace = d
		}
	}
	envInt("AGENTCC_ORG_SYNC_MAX_BYTES", &cfg.ControlPlane.OrgSyncMaxBytes)
	if v := os.Getenv("AGENTCC_WEBHOOK_SECRET"); v != "" {
		cfg.ControlPlane.WebhookSecret = v
	}
	if v := os.Getenv(EnvAllowPrivateProviderURLs); v != "" {
		// Read as the backend reads it, so " true" or "TRUE" opts in both.
		if allow, err := strconv.ParseBool(strings.ToLower(strings.TrimSpace(v))); err == nil {
			cfg.OrgProviders.AllowPrivateURLs = allow
		} else {
			slog.Warn("ignoring unrecognised value; expected true or false",
				"env", EnvAllowPrivateProviderURLs, "value", v)
		}
	}

	// Auth env overrides. Evaluate the explicit toggle first, then let a present
	// internal API key have the final say: it seeds the key store and forces auth
	// on. A configured key can therefore never leave the gateway open, even if
	// AGENTCC_AUTH_ENABLED=false is also set (fail closed).
	if v := os.Getenv("AGENTCC_AUTH_ENABLED"); v != "" {
		if enabled, err := strconv.ParseBool(v); err == nil {
			cfg.Auth.Enabled = enabled
			cfg.authEnabledSet = true
		} else {
			slog.Warn("ignoring environment variable: not true or false",
				"env", "AGENTCC_AUTH_ENABLED", "value", v)
		}
	}
	cfg.internalAPIKey, cfg.internalAPIKeySet = os.LookupEnv(EnvInternalAPIKey)
	if v := cfg.internalAPIKey; v != "" {
		cfg.Auth.Enabled = true
		cfg.authEnabledSet = true
		// Seed as an "internal" key: byok (the keystore's default type) is barred
		// from the global, FutureAGI-credentialed providers, so a mistyped seed
		// authenticates and then 403s the backend's own LLM route.
		//
		// Skip when this key is already configured (e.g. in config.yaml): the
		// keystore is last-write-wins by hash, so appending here would override
		// — and could re-type — an operator's explicit entry.
		if !authKeyConfigured(cfg.Auth.Keys, v) {
			cfg.Auth.Keys = append(cfg.Auth.Keys, AuthKeyConfig{
				Name:     "internal-backend",
				Key:      v,
				Owner:    "futureagi-backend",
				KeyType:  "internal",
				Metadata: map[string]string{"access_groups": "internal"},
			})
		}
	}
	// A grace that does not parse fails startup rather than being ignored:
	// ignoring it would run with a grace the operator did not choose.
	if v := os.Getenv(EnvKeySyncNewKeyGraceSeconds); v != "" {
		if n, err := strconv.Atoi(strings.TrimSpace(v)); err == nil {
			cfg.Auth.KeySyncNewKeyGraceSeconds = &n
		} else {
			cfg.Auth.envErrors = append(cfg.Auth.envErrors, fmt.Sprintf(
				"%s must be a whole number of seconds from 0 to %d, got %q",
				EnvKeySyncNewKeyGraceSeconds, MaxKeySyncNewKeyGraceSeconds, v))
		}
	}

	// Redis state env overrides.
	if v := os.Getenv("AGENTCC_REDIS_ADDRESS"); v != "" {
		cfg.Redis.Address = v
		cfg.Redis.Enabled = true
	}
	if v := os.Getenv("AGENTCC_REDIS_PASSWORD"); v != "" {
		cfg.Redis.Password = v
	}
	envInt("AGENTCC_REDIS_DB", &cfg.Redis.DB)
	if v := strings.TrimSpace(os.Getenv("AGENTCC_QUOTA_REDIS_URL")); v != "" {
		cfg.Redis.QuotaURL = v
	}
	envDuration("AGENTCC_REDIS_FILE_TTL", &cfg.Redis.FileTTL)
	if v := strings.TrimSpace(os.Getenv("AGENTCC_REDIS_REQUIRE_DURABLE")); v != "" {
		switch strings.ToLower(v) {
		case "1", "true", "yes":
			cfg.Redis.RequireDurable = true
		case "0", "false", "no":
			cfg.Redis.RequireDurable = false
		}
	}

	cfg.StateDir.loadEnv()
	envInt("AGENTCC_CACHE_MAX_SIZE_BYTES", &cfg.Cache.MaxSizeBytes)
	envInt("AGENTCC_CACHE_SEMANTIC_MAX_SIZE_BYTES", &cfg.Cache.Semantic.MaxSizeBytes)

	loadCatalogueFamiliesEnv(cfg)
	cfg.Batches.loadEnv()
	if v := os.Getenv("AGENTCC_MANAGED_USER_HASH_KEY"); v != "" {
		cfg.Managed.UpstreamUserHashKey = v
	}

	if v := os.Getenv(EnvMCPStateKeys); v != "" {
		cfg.MCP.StateKeys = splitStateKeys(v)
	}
	if v := os.Getenv(EnvMCPDjangoSecret); v != "" {
		cfg.MCP.Django.InternalTokenSecret = v
	}
	if v := strings.TrimSpace(os.Getenv(EnvMCPDjangoBaseURL)); v != "" && cfg.MCP.Django.BaseURL == "" {
		cfg.MCP.Django.BaseURL = v
	}
	// Added to the file's entries, never replacing them; validateMCPKeys
	// checks every entry as it checks the file's.
	if v := os.Getenv(EnvMCPEgressPrivateAllow); v != "" {
		cfg.MCP.Egress.PrivateAllow = append(cfg.MCP.Egress.PrivateAllow, splitStateKeys(v)...)
	}
	if v := strings.TrimSpace(os.Getenv(EnvConnectorsRuntimeAddr)); v != "" {
		cfg.MCP.Egress.ConnectorsRuntime = v
	}
}

// splitStateKeys reads EnvMCPStateKeys: comma-separated keys, current first,
// surrounding spaces and empty entries dropped. EnvMCPEgressPrivateAllow is
// read the same way.
func splitStateKeys(v string) []string {
	var keys []string
	for _, k := range strings.Split(v, ",") {
		if k = strings.TrimSpace(k); k != "" {
			keys = append(keys, k)
		}
	}
	return keys
}

// resolveDependentDefaults fills the defaults that depend on other keys or
// sit inside map entries, which DefaultConfig cannot set: the MCP session
// store (redis when Redis is configured), each managed tool server's kind and
// billing, and the body limits (less when a memory cache is on). Validate also
// accepts the empty values, for a Config built in code.
func (c *Config) resolveDependentDefaults() {
	if c.MCP.SessionStore == "" {
		c.MCP.SessionStore = MCPSessionStoreMemory
		if c.redisConfigured() {
			c.MCP.SessionStore = MCPSessionStoreRedis
		}
	}
	for id, s := range c.MCP.ManagedServers {
		if s.Kind == "" {
			s.Kind = ManagedServerKindRemote
		}
		if s.Billing == "" {
			s.Billing = ManagedServerBillingReserve
		}
		c.MCP.ManagedServers[id] = s
	}
	// A body limit still at its default leaves room for the caches that are on,
	// and an organization's share follows the limit.
	if !c.Server.maxInFlightBodyBytesSet {
		c.Server.MaxInFlightBodyBytes = DefaultMaxInFlightBodyBytes(c.Cache.memoryBytes())
	}
	if !c.Server.maxOrgInFlightBodyBytesSet {
		c.Server.MaxOrgInFlightBodyBytes = defaultOrgBodyBytes(c.Server.MaxInFlightBodyBytes)
	}
}

func (c *Config) redisConfigured() bool {
	return c.Redis.Enabled && c.Redis.Address != ""
}

// managedAPIFormats are the api_formats whose adapters the usage-presence
// matrices verify for managed (credit-funded) settlement:
// the OpenAI wire (openai, azure) and the native Anthropic, Gemini ("google"
// builds the same adapter), Cohere and Bedrock (invoke and converse)
// adapters. A managed provider on any other adapter would settle org credits
// on usage accounting nothing verifies. internal/server's
// TestUsagePresenceAdapterCoverage fails when this set and the matrices drift.
var managedAPIFormats = map[string]bool{
	"openai": true, "azure": true, "anthropic": true, "gemini": true, "google": true, "cohere": true, "bedrock": true,
}

func validateAlertingChannels(alerting AlertingConfig) error {
	if !alerting.Enabled {
		return nil
	}
	for i, channel := range alerting.Channels {
		secure := channel.Type == "google_chat" || channel.Type == "pagerduty" ||
			(channel.Type == "webhook" && channel.SigningSecret != "")
		if !secure {
			continue
		}
		u, err := url.Parse(channel.URL)
		if err != nil || u.Scheme != "https" || u.Host == "" || u.User != nil {
			return fmt.Errorf("alerting.channels[%d].url must be an https URL without credentials", i)
		}
	}
	return nil
}

// Validate resolves provider preset defaults and checks that the config is valid.
func (c *Config) Validate() error {
	// Resolve presets before any check, so the hosted transport policy and the
	// required-field checks below both see the endpoint the gateway will dial.
	c.applyProviderPresets()
	if err := c.validateHosted(); err != nil {
		return err
	}
	if err := validateConditionalRoutes(c.Routing.ConditionalRoutes); err != nil {
		return err
	}
	if v := strings.TrimSpace(c.ControlPlane.LogsWebhookURL); v != "" && !validServiceURL(v) {
		return fmt.Errorf("control_plane.logs_webhook_url must be an http(s) URL with a host and no credentials, query or fragment")
	}
	if err := validateAlertingChannels(c.Alerting); err != nil {
		return err
	}
	// Delegated batch membership/revocation snapshots must refresh within
	// the release's bound, including a configured "disabled" interval.
	if c.ControlPlane.URL != "" && (c.ControlPlane.SyncInterval <= 0 || c.ControlPlane.SyncInterval > time.Minute) {
		slog.Warn("control-plane sync_interval clamped to 60s for revocation freshness")
		c.ControlPlane.SyncInterval = time.Minute
	}
	if err := c.Batches.validate(); err != nil {
		return err
	}
	if err := validateCatalogueFamilies(c.Managed.CatalogueFamilies); err != nil {
		return err
	}
	for _, key := range c.Auth.Keys {
		if !ValidMetadataEnforcement(key.MetadataEnforcement) {
			return fmt.Errorf("invalid metadata_enforcement for key %q", key.Name)
		}
	}
	if c.Server.Port < 1 || c.Server.Port > 65535 {
		return fmt.Errorf("server.port must be between 1 and 65535, got %d", c.Server.Port)
	}
	if err := c.Server.validateListeners(); err != nil {
		return err
	}
	if err := c.StateDir.validate(); err != nil {
		return err
	}
	if err := c.validateAdmin(); err != nil {
		return err
	}
	if err := c.Server.SecurityHeaders.validate(); err != nil {
		return err
	}
	if c.Server.ReadTimeout <= 0 {
		return fmt.Errorf("server.read_timeout must be positive")
	}
	if c.Server.ReadHeaderTimeout <= 0 {
		return fmt.Errorf("server.read_header_timeout must be positive")
	}
	if c.Server.WriteTimeout <= 0 {
		return fmt.Errorf("server.write_timeout must be positive")
	}
	if c.Server.DefaultRequestTimeout <= 0 {
		return fmt.Errorf("server.default_request_timeout must be positive")
	}
	if c.Async.MaxWorkers < 0 || c.Async.MaxWorkersPerOrg < 0 || c.Async.MaxJobTimeout < 0 {
		return fmt.Errorf("async.max_workers, async.max_workers_per_org and async.max_job_timeout must not be negative")
	}
	// A default above the ceiling is a request the gateway would clamp on every
	// call, so it is a configuration mistake rather than something to normalize.
	if c.Server.MaxRequestTimeout > 0 && c.Server.MaxRequestTimeout < c.Server.DefaultRequestTimeout {
		return fmt.Errorf("server.default_request_timeout (%s) is above the ceiling server.max_request_timeout (%s)",
			c.Server.DefaultRequestTimeout, c.Server.MaxRequestTimeout)
	}

	for name, p := range c.Providers {
		label := fmt.Sprintf("provider %q", name)
		if p.Type != "" {
			label += fmt.Sprintf(" (type %q)", p.Type)
		}
		if p.BaseURL == "" {
			return fmt.Errorf("%s: base_url is required", label)
		}
		if p.APIFormat == "" {
			return fmt.Errorf("%s: api_format is required", label)
		}
		if p.Managed && !managedAPIFormats[p.APIFormat] {
			return fmt.Errorf("provider %q: managed: true needs an api_format whose adapter the usage-presence matrices verify (%s); %q is not one",
				name, strings.Join(slices.Sorted(maps.Keys(managedAPIFormats)), ", "), p.APIFormat)
		}
		if p.MaxConcurrent < 0 || p.ConnPoolSize < 0 || p.QueueTimeout < 0 {
			return fmt.Errorf("provider %q: max_concurrent, conn_pool_size and queue_timeout must not be negative (0 takes the default)", name)
		}
		if p.RateLimit != nil && (p.RateLimit.RPM < 0 || p.RateLimit.TPM < 0 || p.RateLimit.RPS < 0 || p.RateLimit.MaxConcurrent < 0) {
			return fmt.Errorf("provider %q: rate_limit.rpm, tpm, rps and max_concurrent must not be negative", name)
		}
	}
	if c.ProviderDefaults.QueueTimeout < 0 {
		return fmt.Errorf("provider_defaults.queue_timeout must not be negative (0 takes the 5s default)")
	}

	if err := c.validateVideo(); err != nil {
		return err
	}

	if err := c.validateLicenseAuth(); err != nil {
		return err
	}
	if err := c.validateMirror(); err != nil {
		return err
	}
	if err := c.validateModelFallbacks(); err != nil {
		return err
	}
	if err := c.validateAliasTargets(); err != nil {
		return err
	}
	if err := c.validateOSSBundle(); err != nil {
		return err
	}

	// A NaN passes the range checks (every comparison with it is false), and
	// the managed and tool prices are computed from these percentages.
	if math.IsNaN(c.Managed.MarkupPercent) || math.IsInf(c.Managed.MarkupPercent, 0) {
		return fmt.Errorf("managed.markup_percent must be a finite number, got %v", c.Managed.MarkupPercent)
	}
	if math.IsNaN(c.Managed.ToolMarkupPercent) || math.IsInf(c.Managed.ToolMarkupPercent, 0) {
		return fmt.Errorf("managed.tool_markup_percent must be a finite number, got %v", c.Managed.ToolMarkupPercent)
	}
	if c.Managed.MarkupPercent < 0 || c.Managed.MarkupPercent > 100 {
		return fmt.Errorf("managed.markup_percent must be between 0 and 100, got %v", c.Managed.MarkupPercent)
	}
	if c.Managed.CatalogRefresh < 0 {
		return fmt.Errorf("managed.catalog_refresh must not be negative")
	}
	if tm := c.Managed.ToolMarkupPercent; tm != -1 && (tm < 0 || tm > 100) {
		return fmt.Errorf("managed.tool_markup_percent must be -1 (inherit managed.markup_percent) or between 0 and 100, got %v", tm)
	}
	if err := c.validateV2Keys(); err != nil {
		return err
	}
	if err := c.validateMCPKeys(); err != nil {
		return err
	}
	if err := c.validateRunAndToolKeys(); err != nil {
		return err
	}
	if err := c.validateShippedShellRefusals(); err != nil {
		return err
	}
	if err := c.validateUnapplied(); err != nil {
		return err
	}

	for _, digest := range []string{c.Admin.TriggerAdminTokenSHA256, c.Admin.TriggerAdminTokenSHA256Next} {
		if digest != "" && (len(digest) != 64 || strings.Trim(digest, "0123456789abcdef") != "") {
			return fmt.Errorf("admin.trigger_admin_token_sha256 and admin.trigger_admin_token_sha256_next must be empty or lowercase 64-character SHA-256 hex")
		}
	}
	if err := c.validateAdminTokens(); err != nil {
		return err
	}
	if err := c.validateInternalAPIKey(); err != nil {
		return err
	}

	if _, err := ParseTrustedProxies(c.Server.TrustedProxies, c.Server.TrustedHops); err != nil {
		return err
	}
	if u := c.Server.ConnectorTriggerPublicURL; u != "" {
		parsed, err := url.Parse(u)
		if !isHTTPURL(u) || err != nil || parsed.User != nil || parsed.RawQuery != "" || parsed.ForceQuery || strings.Contains(u, "#") || strings.HasSuffix(u, "/") || strings.TrimSpace(u) != u {
			return fmt.Errorf("server.connector_trigger_public_url must be an absolute http(s) URL with no credentials, query, fragment or trailing slash")
		}
	}

	if err := c.Auth.validateKeySyncGrace(); err != nil {
		return err
	}

	validLevels := map[string]bool{"debug": true, "info": true, "warn": true, "error": true}
	if !validLevels[strings.ToLower(c.Logging.Level)] {
		return fmt.Errorf("logging.level must be one of debug, info, warn, error; got %q", c.Logging.Level)
	}

	if c.CORS.Enabled && c.CORS.AllowCredentials && c.CORS.AllowsAnyOrigin() {
		return fmt.Errorf("cors: allow_credentials cannot be combined with a wildcard origin %q (or an empty allowed_origins, which means %q); list explicit origins instead", "*", "*")
	}

	if err := c.validateOTel(); err != nil {
		return err
	}

	return nil
}

// validateMirror refuses a traffic mirror rule whose target is a managed
// provider (managed: true): the mirror's copy of a request is never held or
// billed, so it may not spend Future AGI credits. It
// checks every rule, enabled or not, so turning the mirror on cannot bring
// one in.
func (c *Config) validateMirror() error {
	for i, r := range c.Routing.Mirror.Rules {
		if p, ok := c.Providers[r.TargetProvider]; ok && p.Managed {
			return fmt.Errorf("routing.mirror.rules[%d]: target_provider %q is a managed provider; mirrored traffic is never billed, so it may not be sent on Future AGI credits", i, r.TargetProvider)
		}
	}
	return nil
}

// MaxModelFallbacks is the most models one model fallback chain may name,
// in routing.model_fallbacks here and in an org's routing.model_fallbacks
// (tenant.MaxModelFallbacks, the same bound). It is one less than the
// attempts a request records (models.MaxAttempts, 16), so a request can try
// its model and every fallback once within its attempt record. Retries and
// provider failover may send more attempts than that: the record then gives
// a new attempt the slot of one that carries no charge, and stops the chain
// only when every slot holds an attempt that served or may be charged, so a
// request never sends an attempt it cannot bill.
const MaxModelFallbacks = 15

// validateModelFallbacks refuses a model fallback chain that names more
// than MaxModelFallbacks models.
func (c *Config) validateModelFallbacks() error {
	for _, model := range slices.Sorted(maps.Keys(c.Routing.ModelFallbacks)) {
		if n := len(c.Routing.ModelFallbacks[model]); n > MaxModelFallbacks {
			return fmt.Errorf("routing.model_fallbacks[%q] names %d models; a chain may name at most %d", model, n, MaxModelFallbacks)
		}
	}
	return nil
}

// validateV2Keys checks the keys the gateway program added (the v2 contract
// h): enum values, signs, and a runtime-token setup that can verify a token.
func (c *Config) validateV2Keys() error {
	// An empty enum is the default (a Config built without DefaultConfig).
	switch c.Managed.UpstreamKeyMode {
	case "", UpstreamKeyModeShared, UpstreamKeyModePerOrg, UpstreamKeyModePerOrgWithSharedFallback:
	default:
		return fmt.Errorf("managed.upstream_key_mode must be shared, per_org or per_org_with_shared_fallback; got %q", c.Managed.UpstreamKeyMode)
	}
	switch c.Privacy.DefaultContentMode {
	case "", "full", "metadata", "none":
	default:
		return fmt.Errorf("privacy.default_content_mode must be full, metadata or none; got %q", c.Privacy.DefaultContentMode)
	}
	if c.Managed.HoldTTL < 0 || c.Managed.AccountMissingRetryAfter < 0 || c.Managed.ReserveDefaultOutputTokens < 0 || c.Managed.DefaultMaxOutputTokens < 0 ||
		c.Managed.UnpricedReserveUSD < 0 || c.Managed.MaxOverdraftUSD < 0 || c.Managed.ProcessingFeeBps < 0 {
		return fmt.Errorf("managed: hold_ttl, account_missing_retry_after, reserve_default_output_tokens, default_max_output_tokens, unpriced_reserve_usd, max_overdraft_usd and processing_fee_bps must not be negative")
	}
	if err := c.Managed.StoppedStreams.validate(); err != nil {
		return err
	}
	if sg := c.Managed.SpendGuard; !(sg.MaxUSDPerMinute >= 0) || !(sg.MaxUSDPerHour >= 0) || !(sg.AlertUSDPerHour >= 0) || !(sg.NewOrgDailyCapUSD >= 0) {
		return fmt.Errorf("managed.spend_guard: max_usd_per_minute, max_usd_per_hour, alert_usd_per_hour and new_org_daily_cap_usd must be nonnegative and not NaN (0 is no cap)")
	}
	for name, p := range c.Providers {
		if p.UpstreamFeeBps != nil && *p.UpstreamFeeBps < 0 {
			return fmt.Errorf("provider %q: upstream_fee_bps must not be negative", name)
		}
		switch p.CatalogSource {
		case "", "openrouter", "vercel", "openai_compatible", "price_card":
		default:
			return fmt.Errorf("provider %q: catalog_source must be openrouter, vercel, openai_compatible or price_card; got %q", name, p.CatalogSource)
		}
	}
	if c.Catalog.HistorySize < 0 || c.Catalog.KeepSnapshots < 0 || c.Catalog.EndpointsRefresh < 0 || c.Catalog.EndpointsRPS < 0 {
		return fmt.Errorf("catalog: history_size, keep_snapshots, endpoints_refresh and endpoints_rps must not be negative")
	}
	if c.Generations.TTL < 0 || c.Idempotency.TTL < 0 || c.Idempotency.MaxBodyBytes < 0 {
		return fmt.Errorf("generations.ttl, idempotency.ttl and idempotency.max_body_bytes must not be negative")
	}
	rt := c.RuntimeTokens
	if rt.MaxTTL < 0 || rt.MaxTTL > MaxRuntimeTokenTTL {
		return fmt.Errorf("runtime_tokens.max_ttl must be at most %s; got %s", MaxRuntimeTokenTTL, rt.MaxTTL)
	}
	if rt.ClockSkew < 0 {
		return fmt.Errorf("runtime_tokens.clock_skew must not be negative")
	}
	if rt.Enabled {
		if rt.Issuer == "" || rt.Audience == "" || rt.MaxTTL == 0 {
			return fmt.Errorf("runtime_tokens.issuer, audience and max_ttl are required when runtime tokens are enabled")
		}
		if len(rt.PublicKeys) == 0 {
			return fmt.Errorf("runtime_tokens.public_keys needs at least one key when runtime tokens are enabled")
		}
		for i, k := range rt.PublicKeys {
			if k.Kid == "" || k.PublicKey == "" {
				return fmt.Errorf("runtime_tokens.public_keys[%d] needs a kid and a public_key", i)
			}
		}
	}
	return nil
}

// EffectiveUpstreamFeeBps is the provider's upstream fee: upstream_fee_bps
// when set, else 550 (OpenRouter Standard) for an openrouter catalog source
// and 0 for any other source.
func (c *ProviderConfig) EffectiveUpstreamFeeBps() int {
	if c.UpstreamFeeBps != nil {
		return *c.UpstreamFeeBps
	}
	if c.CatalogSource == "openrouter" {
		return 550
	}
	return 0
}

// ToolMarkupBps is the markup on managed tool calls in basis points:
// tool_markup_percent, or markup_percent when it is -1. 5% is
// 500.
func (m ManagedConfig) ToolMarkupBps() int {
	pct := m.ToolMarkupPercent
	if pct < 0 {
		pct = m.MarkupPercent
	}
	if !(pct > 0) {
		return 0
	}
	return int(math.Round(pct * 100))
}

// ToolSettlementEmitEnabled is managed.tool_settlement_emit: true unless it is
// set false, in which case a managed tool call is refused rather than served
// with no settlement record.
func (m ManagedConfig) ToolSettlementEmitEnabled() bool {
	return m.ToolSettlementEmit == nil || *m.ToolSettlementEmit
}

// mcpServerIDPattern is an MCP server id, as org config writes it.
var mcpServerIDPattern = regexp.MustCompile(`^[a-z0-9][a-z0-9_-]{0,47}$`)

// validMCPEra reports whether era pins a known MCP revision or is empty or
// "auto" (detected).
func validMCPEra(era string) bool {
	return era == "" || era == "auto" || slices.Contains(MCPProtocolVersions(), era)
}

func isHTTPURL(raw string) bool {
	u, err := url.Parse(raw)
	return err == nil && (u.Scheme == "http" || u.Scheme == "https") && u.Host != ""
}

// validateMCPKeys checks the MCP keys: a state key whenever MCP is
// on, so no session id, cursor or approval can be forged; then enums, limits,
// server and managed-server shapes, and the egress exceptions. Error messages
// never print a key or secret.
// APIRouteRoots are the first path segments of the gateway's own routes.
// The MCP endpoint is a KeyAuth gated root since the authpath port, so an
// endpoint of "/" or one under any of these roots would put the API routes
// under the MCP endpoint's gate and handlers. The
// server's TestAPIRouteRootsCoverEveryRoute keeps this list equal to the
// router's routes. "/deepgram" and "/cartesia" are the speech relays' roots
// (providers/speech.Endpoints).
var APIRouteRoots = []string{"/v1", "/v1beta", "/-", "/a2a", "/.well-known", "/healthz", "/livez", "/readyz", "/deepgram", "/cartesia", "/public", "/agentcc"}

// mcpEndpointCollision reports why endpoint cannot be the MCP endpoint, ""
// when it can. An empty endpoint takes the default, /mcp.
func mcpEndpointCollision(endpoint string) string {
	if endpoint == "" {
		return ""
	}
	if !strings.HasPrefix(endpoint, "/") {
		return "it must be an absolute path such as /mcp"
	}
	clean := path.Clean(endpoint)
	if clean == "/" {
		return "it would cover every route"
	}
	root := "/" + strings.SplitN(strings.TrimPrefix(clean, "/"), "/", 2)[0]
	if slices.Contains(APIRouteRoots, root) {
		return fmt.Sprintf("it is under the gateway's own %s routes", root)
	}
	return ""
}

func (c *Config) validateMCPKeys() error {
	m := &c.MCP
	if why := mcpEndpointCollision(m.Endpoint); why != "" {
		return fmt.Errorf("mcp.endpoint %q is refused: %s", m.Endpoint, why)
	}
	for i, k := range m.StateKeys {
		if len(k) < MinMCPStateKeyBytes {
			return fmt.Errorf("mcp.state_keys[%d] is %d bytes; each state key must be at least %d bytes", i, len(k), MinMCPStateKeyBytes)
		}
	}
	if m.Enabled && len(m.StateKeys) == 0 && !m.DevInsecureState {
		return fmt.Errorf("mcp.enabled needs a state key: set %s (comma-separated, current key first, each at least %d bytes) or mcp.state_keys", EnvMCPStateKeys, MinMCPStateKeyBytes)
	}
	if m.MaxBodyBytes <= 0 || m.MaxResultBytes <= 0 || m.Stdio.MaxMessageBytes <= 0 || m.Stdio.StderrMaxLineBytes <= 0 {
		return fmt.Errorf("mcp.max_body_bytes, mcp.max_result_bytes, mcp.stdio.max_message_bytes and mcp.stdio.stderr_max_line_bytes must be positive")
	}
	// Approvals are sealed with the state codec, which refuses a TTL of 0;
	// refuse it at load rather than on every approval-gated call.
	if m.Enabled && m.Approvals.DefaultTTL == 0 {
		return fmt.Errorf("mcp.approvals.default_ttl must be positive when mcp.enabled is true")
	}
	if m.Enabled && len(m.Protocol.Versions) == 0 {
		return fmt.Errorf("mcp.protocol.versions needs at least one version when mcp is enabled")
	}
	for _, v := range m.Protocol.Versions {
		if !slices.Contains(MCPProtocolVersions(), v) {
			return fmt.Errorf("mcp.protocol.versions: %q is not one of %s", v, strings.Join(MCPProtocolVersions(), ", "))
		}
	}
	switch m.SessionStore {
	case "", MCPSessionStoreMemory:
	case MCPSessionStoreRedis:
		if !c.redisConfigured() {
			return fmt.Errorf("mcp.session_store is redis, but Redis is not configured (redis.enabled and redis.address)")
		}
	default:
		return fmt.Errorf("mcp.session_store must be memory or redis; got %q", m.SessionStore)
	}
	switch m.Stdio.Launcher {
	case "", "local", "sandbox":
	default:
		return fmt.Errorf("mcp.stdio.launcher must be local or sandbox; got %q", m.Stdio.Launcher)
	}
	if slices.Contains(m.Stdio.BaseEnv, "") {
		return fmt.Errorf("mcp.stdio.base_env has an empty name")
	}
	if m.Stdio.Grace < 0 || m.Approvals.DefaultTTL < 0 || m.OAuthAdapters.RefreshSkew < 0 || m.CallbackMaxCalls < 0 ||
		m.FairUse.OrgRPM < 0 || m.FairUse.KeyRPM < 0 || m.FairUse.MaxConcurrent < 0 {
		return fmt.Errorf("mcp: stdio.grace, approvals.default_ttl, oauth_adapters.refresh_skew, callback_max_calls and fair_use limits must not be negative")
	}
	if m.RateLimit.Replicas < 1 {
		return fmt.Errorf("mcp.ratelimit.replicas must be at least 1; got %d", m.RateLimit.Replicas)
	}
	if m.RateLimit.Local && m.RateLimit.Replicas > 1 && !c.redisConfigured() {
		return fmt.Errorf("mcp.ratelimit.local (AGENTCC_MCP_LOCAL_LIMITS) is for the only gateway of an install, but mcp.ratelimit.replicas is %d; set redis.address to share limits between gateways", m.RateLimit.Replicas)
	}
	for _, p := range [][2]string{{"managed", m.ResponsesPassthrough.Managed}, {"byok", m.ResponsesPassthrough.BYOK}} {
		if p[1] != "" && p[1] != "allow" && p[1] != "deny" {
			return fmt.Errorf("mcp.responses_passthrough.%s must be allow or deny; got %q", p[0], p[1])
		}
	}
	for _, u := range [][2]string{{"mcp.public_url", m.PublicURL}, {"mcp.django.base_url", m.Django.BaseURL}, {"mcp.vendors.k2_runtime_url", m.Vendors.K2RuntimeURL}} {
		if u[1] != "" && !isHTTPURL(u[1]) {
			return fmt.Errorf("%s must be an absolute http(s) URL", u[0])
		}
	}
	sh := m.Shaping
	if sh.DefaultBudgetBytes < 0 || sh.PreviewBytes < 0 || sh.SpillTTL < 0 || sh.SpillMaxBytes < 0 {
		return fmt.Errorf("mcp.shaping limits must not be negative")
	}
	if sh.DefaultBudgetBytes > m.MaxResultBytes || sh.SpillMaxBytes > m.MaxResultBytes {
		return fmt.Errorf("mcp.shaping.default_budget_bytes (%d) and spill_max_bytes (%d) must not exceed mcp.max_result_bytes (%d), the transport ceiling",
			sh.DefaultBudgetBytes, sh.SpillMaxBytes, m.MaxResultBytes)
	}
	if err := m.validateServers(); err != nil {
		return err
	}
	if err := m.validateManagedServers(); err != nil {
		return err
	}
	for i, entry := range m.Egress.PrivateAllow {
		if err := checkPrivateAllowEntry(entry); err != nil {
			return fmt.Errorf("mcp.egress.private_allow[%d] %q (the config file's entries, then %s's): %w",
				i, entry, EnvMCPEgressPrivateAllow, err)
		}
	}
	if v := m.Egress.ConnectorsRuntime; v != "" {
		if err := CheckConnectorsRuntime(v); err != nil {
			return fmt.Errorf("mcp.egress.connectors_runtime %q (or %s): %w", v, EnvConnectorsRuntimeAddr, err)
		}
	}
	return nil
}

// CheckConnectorsRuntime checks mcp.egress.connectors_runtime: one host:port,
// the port required, and never a cloud-metadata address or host name.
func CheckConnectorsRuntime(v string) error {
	host, port, err := net.SplitHostPort(v)
	if err != nil {
		return errors.New("must be host:port")
	}
	if p, err := strconv.Atoi(port); err != nil || p < 1 || p > 65535 || strconv.Itoa(p) != port {
		return errors.New("has an invalid port")
	}
	if host == "" || strings.ContainsAny(host, "/@, \t") {
		return errors.New("must be host:port")
	}
	return checkPrivateAllowEntry(v)
}

// validateServers checks the operator's YAML MCP servers.
func (m *MCPConfig) validateServers() error {
	for _, id := range slices.Sorted(maps.Keys(m.Servers)) {
		s := m.Servers[id]
		if !validMCPEra(s.Era) {
			return fmt.Errorf("mcp.servers.%s.era must be auto or one of %s; got %q", id, strings.Join(MCPProtocolVersions(), ", "), s.Era)
		}
		if s.TimeoutMS < 0 {
			return fmt.Errorf("mcp.servers.%s.timeout_ms must not be negative", id)
		}
		if _, ok := s.Env[""]; ok || slices.Contains(s.EnvFromHost, "") {
			return fmt.Errorf("mcp.servers.%s: env and env_from_host need non-empty names", id)
		}
		for _, h := range s.ForwardHeaders {
			if strings.TrimSpace(h) == "" {
				return fmt.Errorf("mcp.servers.%s.forward_headers has an empty name", id)
			}
			if ForwardHeaderRefused(h) {
				return fmt.Errorf("mcp.servers.%s.forward_headers names %q, which is never forwarded upstream (credentials, MCP session and version headers, x-agentcc-* and x-omega-*)", id, h)
			}
		}
	}
	return nil
}

// validateManagedServers checks each managed tool server's kind, billing and
// price-card reference. Ids are one namespace, written with or without the
// fagi. prefix, so "web" and "fagi.web" are the same server. The card itself
// is resolved later, by the tool catalog.
func (m *MCPConfig) validateManagedServers() error {
	seen := make(map[string]string, len(m.ManagedServers))
	for _, key := range slices.Sorted(maps.Keys(m.ManagedServers)) {
		s := m.ManagedServers[key]
		id := strings.TrimPrefix(key, "fagi.")
		if !mcpServerIDPattern.MatchString(id) {
			return fmt.Errorf("mcp.managed_servers.%s: the id must match %s, with or without the fagi. prefix", key, mcpServerIDPattern)
		}
		if other, dup := seen[id]; dup {
			return fmt.Errorf("mcp.managed_servers.%s and mcp.managed_servers.%s are both fagi.%s; managed server ids are one namespace", other, key, id)
		}
		seen[id] = key
		switch s.Kind {
		case "", ManagedServerKindRemote:
			if !isHTTPURL(s.URL) {
				return fmt.Errorf("mcp.managed_servers.%s: a remote server needs an absolute http(s) url", key)
			}
		case ManagedServerKindBuiltin:
			if s.URL != "" || s.CredentialEnv != "" {
				return fmt.Errorf("mcp.managed_servers.%s: a builtin server has no url and no credential_env", key)
			}
		default:
			return fmt.Errorf("mcp.managed_servers.%s.kind must be remote or builtin; got %q", key, s.Kind)
		}
		billing := s.Billing
		switch billing {
		case "", ManagedServerBillingReserve:
			billing = ManagedServerBillingReserve
		case ManagedServerBillingDelegated:
		default:
			return fmt.Errorf("mcp.managed_servers.%s.billing must be reserve or delegated; got %q", key, s.Billing)
		}
		if !validMCPEra(s.Era) {
			return fmt.Errorf("mcp.managed_servers.%s.era must be auto or one of %s; got %q", key, strings.Join(MCPProtocolVersions(), ", "), s.Era)
		}
		switch s.Transport {
		case "", "http", "sse":
		default:
			return fmt.Errorf("mcp.managed_servers.%s.transport must be http or sse; got %q", key, s.Transport)
		}
		// A reserve server is held at its card's price, so it needs one; a
		// delegated server may name one, and then all of it.
		if billing == ManagedServerBillingReserve || !s.PriceCard.IsZero() {
			for _, f := range [][2]string{{"capability", s.PriceCard.Capability}, {"vendor", s.PriceCard.Vendor}, {"sku", s.PriceCard.SKU}} {
				if strings.TrimSpace(f[1]) == "" {
					return fmt.Errorf("mcp.managed_servers.%s.price_card needs capability, vendor and sku; %s is missing", key, f[0])
				}
			}
		}
	}
	return nil
}

// Cloud metadata services, which mcp.egress.private_allow can never open.
// The dial-time guard (netguard) refuses them as well.
var (
	metadataNets = mustParseCIDRs(
		"169.254.0.0/16",     // link-local: AWS, GCP, Azure, OCI, DigitalOcean metadata at 169.254.169.254
		"fd00:ec2::254/128",  // AWS IMDS over IPv6
		"fd20:ce::254/128",   // GCP metadata over IPv6 (IPv6-only instances)
		"100.100.100.200/32", // Alibaba Cloud
		"168.63.129.16/32",   // Azure WireServer
	)
	linkLocalNet      = metadataNets[0]
	metadataHostnames = map[string]bool{
		"metadata.google.internal":   true,
		"metadata.goog":              true,
		"metadata":                   true,
		"instance-data":              true,
		"instance-data.ec2.internal": true,
	}
)

func mustParseCIDRs(cidrs ...string) []*net.IPNet {
	nets := make([]*net.IPNet, len(cidrs))
	for i, s := range cidrs {
		_, n, err := net.ParseCIDR(s)
		if err != nil {
			panic(err)
		}
		nets[i] = n
	}
	return nets
}

// cidrCovers reports whether n contains ip. Unlike net.IPNet.Contains it
// compares 16-byte forms for an IPv6 range, so a range that spans the
// IPv4-mapped block (::/0, ::/1 ...) covers the IPv4 addresses mapped into it.
func cidrCovers(n *net.IPNet, ip net.IP) bool {
	if n.Contains(ip) {
		return true
	}
	ip16, base := ip.To16(), n.IP.To16()
	if len(n.Mask) != net.IPv6len || ip16 == nil || base == nil {
		return false
	}
	for i := range ip16 {
		if ip16[i]&n.Mask[i] != base[i]&n.Mask[i] {
			return false
		}
	}
	return true
}

// checkPrivateAllowEntry checks one mcp.egress.private_allow entry: a CIDR or
// host[:port]. It refuses an entry inside a metadata range, a metadata
// hostname, and any range that covers part of the link-local block (so
// 0.0.0.0/0 too). A wider private range that only contains a single metadata
// address (100.64.0.0/10 holds 100.100.100.200, fc00::/7 holds fd00:ec2::254
// and fd20:ce::254)
// is accepted: the dial-time guard still refuses that address.
func checkPrivateAllowEntry(entry string) error {
	e := strings.TrimSpace(entry)
	if e == "" {
		return errors.New("is empty")
	}
	errMetadata := errors.New("is a cloud-metadata address, which is never reachable")
	if strings.Contains(e, "/") {
		_, n, err := net.ParseCIDR(e)
		if err != nil {
			return errors.New("is not a valid CIDR")
		}
		if cidrCovers(n, linkLocalNet.IP) {
			return errMetadata
		}
		for _, mn := range metadataNets {
			if mn.Contains(n.IP) {
				return errMetadata
			}
		}
		return nil
	}
	host := e
	if h, port, err := net.SplitHostPort(e); err == nil {
		if p, err := strconv.Atoi(port); err != nil || p < 1 || p > 65535 {
			return errors.New("has an invalid port")
		}
		host = h
	}
	host = strings.TrimSuffix(strings.ToLower(strings.Trim(host, "[]")), ".")
	if host == "" {
		return errors.New("has no host")
	}
	if ip := net.ParseIP(host); ip != nil {
		for _, mn := range metadataNets {
			if mn.Contains(ip) {
				return errMetadata
			}
		}
		return nil
	}
	if metadataHostnames[host] {
		return errMetadata
	}
	return nil
}

// validateRunAndToolKeys checks the global run, identity, security, response,
// telemetry and tool keys the splice added.
func (c *Config) validateRunAndToolKeys() error {
	if d := c.Budgets.DefaultHoldUSD; !(d >= 0) || math.IsInf(d, 1) {
		return fmt.Errorf("budgets.default_hold_usd must be a number that is not negative; got %v", d)
	}
	h := c.Budgets.Hold
	switch h.Unpriced {
	case "", BudgetUnpricedReserveDefault, BudgetUnpricedRefuse:
	default:
		return fmt.Errorf("budgets.hold.unpriced must be reserve_default or refuse; got %q", h.Unpriced)
	}
	e := c.Runs.Envelopes
	if h.UnpricedReserveUSD < 0 || e.MaxTreeDepth < 0 || e.LoopWindow < 0 || e.LoopThreshold < 0 || e.FanoutWindowS < 0 ||
		c.Identity.ChainMaxHops < 0 || c.Identity.GrantCacheTTL < 0 {
		return fmt.Errorf("budgets.hold.unpriced_reserve_usd, runs.envelopes and identity limits must not be negative")
	}
	if a := c.Security.InternalListenAddr; a != "" {
		host, port, err := net.SplitHostPort(a)
		n, portErr := strconv.Atoi(port)
		if err != nil || host == "" || portErr != nil || n < 0 || n > 65535 {
			return errors.New("security.internal_listen_addr must be host:port with a numeric port")
		}
	}
	if a := c.Security.AdminListenAddr; a != "" {
		if _, _, err := net.SplitHostPort(a); err != nil {
			return fmt.Errorf("security.admin_listen_addr must be host:port; got %q", a)
		}
	}
	hl := c.Responses.Hollow
	switch hl.Mode {
	case "", "off", "shadow", "retry", "fail":
	default:
		return fmt.Errorf("responses.hollow.mode must be off, shadow, retry or fail; got %q", hl.Mode)
	}
	switch hl.BYOK {
	case "", "flag", "retry":
	default:
		return fmt.Errorf("responses.hollow.byok must be flag or retry; got %q", hl.BYOK)
	}
	if hl.MaxHollowRetries < 0 || hl.AbsorbCapUSDPerOrgDay < 0 || c.Tools.ReserveDefaultUSD < 0 || c.Tools.CacheTTLSeconds < 0 {
		return fmt.Errorf("responses.hollow limits, tools.reserve_default_usd and tools.cache_ttl_seconds must not be negative")
	}
	for _, name := range slices.Sorted(maps.Keys(c.Capabilities.PerCapability)) {
		if c.Capabilities.PerCapability[name].TimeoutMS < 0 {
			return fmt.Errorf("capabilities.%s.timeout_ms must not be negative", name)
		}
	}
	return nil
}

// validateShippedShellRefusals refuses two shipped behaviours that are unsafe
// in this build: scheduled jobs, which carry no org, billing or
// attribution, and a FutureAGI guardrail rule that cannot run, which the
// guardrail would otherwise register and let every request through.
func (c *Config) validateShippedShellRefusals() error {
	if c.Routing.Scheduled.Enabled {
		return fmt.Errorf("routing.scheduled.enabled must be false: scheduled jobs are not org-scoped, not billed and not attributed in this build")
	}
	for i, rule := range c.Guardrails.Rules {
		if math.IsNaN(rule.Threshold) || math.IsInf(rule.Threshold, 0) || rule.Threshold < 0 || rule.Threshold > 1 {
			return fmt.Errorf("guardrails.rules[%d] %q: threshold must be finite and in [0, 1]", i, rule.Name)
		}
		if err := validateFutureAGIAuth(rule.Config); err != nil {
			return fmt.Errorf("guardrails.rules[%d] %q: %w", i, rule.Name, err)
		}
		if field := missingFutureAGIField(rule.Config); field != "" {
			return fmt.Errorf("guardrails.rules[%d] %q (provider futureagi) is missing %s; a ${VAR} that is not set counts as missing", i, rule.Name, field)
		}
	}
	for i, k := range c.Auth.Keys {
		if k.Guardrails == nil {
			continue
		}
		for j, ov := range k.Guardrails.Overrides {
			if ov.Threshold == nil {
				continue
			}
			t := *ov.Threshold
			if math.IsNaN(t) || math.IsInf(t, 0) || t < 0 || t > 1 {
				return fmt.Errorf("auth.keys[%d].guardrails.overrides[%d] %q: threshold must be finite and in [0, 1]", i, j, ov.Name)
			}
		}
	}
	return nil
}

// missingFutureAGIField names the field a provider: futureagi rule lacks, or
// "" when cfg is complete or another provider's. It reads the keys the
// guardrail reads (guardrails/futureagi, which imports this package): api_key
// and secret_key after the guardrail's own ${VAR} expansion, and an eval id
// from eval_ids or else eval_id. The guardrail's FI_API_KEY and FI_SECRET_KEY
// fallbacks do not count: a pair-mode rule must name its own credentials.
// gateway_service needs no pair; validateFutureAGIAuth checks its signer and
// operator destination separately.
func missingFutureAGIField(cfg map[string]interface{}) string {
	if provider, _ := cfg["provider"].(string); provider != "futureagi" {
		return ""
	}
	if cfg["auth"] != "gateway_service" {
		for _, key := range []string{"api_key", "secret_key"} {
			v, _ := cfg[key].(string)
			if expandWholeEnvRef(v) == "" {
				return key
			}
		}
	}
	switch ids := cfg["eval_ids"].(type) {
	case []interface{}:
		for _, id := range ids {
			if s, ok := id.(string); ok && s != "" {
				return ""
			}
		}
	case []string:
		if slices.ContainsFunc(ids, func(s string) bool { return s != "" }) {
			return ""
		}
	}
	if id, _ := cfg["eval_id"].(string); id != "" {
		return ""
	}
	return "eval_id or eval_ids"
}

// expandWholeEnvRef expands s when it is exactly ${NAME}, as the FutureAGI
// guardrail does.
func expandWholeEnvRef(s string) string {
	if strings.HasPrefix(s, "${") && strings.HasSuffix(s, "}") {
		return os.Getenv(s[2 : len(s)-1])
	}
	return s
}

// validateOTel checks the OTLP exporter settings. Misconfiguration here is
// caught at startup rather than silently degrading to stdout, because a
// collector that never receives spans looks identical to a quiet gateway.
func (c *Config) validateOTel() error {
	if !c.OTel.Enabled {
		return nil
	}
	if strings.ToLower(c.OTel.Exporter) != "otlp" {
		return nil
	}
	if c.OTel.Endpoint == "" {
		return fmt.Errorf("otel.endpoint is required when otel.exporter is %q", "otlp")
	}
	u, err := url.Parse(c.OTel.Endpoint)
	if err != nil || u.Scheme == "" || u.Host == "" {
		return fmt.Errorf("otel.endpoint must be an absolute http(s) URL, got %q", c.OTel.Endpoint)
	}
	if u.Scheme != "http" && u.Scheme != "https" {
		return fmt.Errorf("otel.endpoint scheme must be http or https, got %q", u.Scheme)
	}
	// An empty header value is almost always an unset ${VAR}. Sending it
	// blindly means the collector 401s and every span is silently discarded,
	// which is indistinguishable from a gateway with no traffic.
	for k, v := range c.OTel.Headers {
		if k == "" {
			return fmt.Errorf("otel.headers has an entry with an empty name")
		}
		if v == "" {
			return fmt.Errorf("otel.headers[%q] is empty; if it references an environment variable, that variable is not set", k)
		}
	}
	switch strings.ToLower(c.OTel.Protocol) {
	case "", "http/protobuf":
		return nil
	case "grpc", "http/json":
		return fmt.Errorf("otel.protocol %q is not supported; use \"http/protobuf\"", c.OTel.Protocol)
	default:
		return fmt.Errorf("otel.protocol must be \"http/protobuf\", got %q", c.OTel.Protocol)
	}
}

func (c *Config) validateLicenseAuth() error {
	cfg := c.LicenseAuth
	if !cfg.Enabled {
		return nil
	}
	if !cfg.RuntimeStateRequired {
		return fmt.Errorf("license_auth.runtime_state_required must be true")
	}
	if !c.Redis.Enabled || c.Redis.Address == "" {
		return fmt.Errorf("license_auth requires enabled Redis with an address")
	}
	if cfg.Issuer == "" || cfg.Audience == "" || cfg.TokenType == "" {
		return fmt.Errorf("license_auth issuer, audience, and token_type are required")
	}
	if cfg.ClockSkewSeconds < 0 {
		return fmt.Errorf("license_auth.clock_skew_seconds must be non-negative")
	}

	keyCount := 0
	if cfg.PublicKey != "" {
		if err := validateLicenseRSAPublicKey(cfg.PublicKey); err != nil {
			return fmt.Errorf("license_auth.public_key: %w", err)
		}
		keyCount++
	}
	seen := make(map[string]struct{}, len(cfg.PublicKeys))
	for _, entry := range cfg.PublicKeys {
		if entry.KID == "" {
			return fmt.Errorf("license_auth.public_keys entries require kid")
		}
		if _, ok := seen[entry.KID]; ok {
			return fmt.Errorf("license_auth.public_keys contains duplicate kid %q", entry.KID)
		}
		seen[entry.KID] = struct{}{}
		if err := validateLicenseRSAPublicKey(entry.PublicKey); err != nil {
			return fmt.Errorf("license_auth.public_keys[%s]: %w", entry.KID, err)
		}
		keyCount++
	}
	if keyCount == 0 {
		return fmt.Errorf("license_auth requires at least one RSA public key")
	}
	return nil
}

func validateLicenseRSAPublicKey(raw string) error {
	block, _ := pem.Decode([]byte(raw))
	if block == nil {
		return fmt.Errorf("invalid PEM public key")
	}
	parsed, err := x509.ParsePKIXPublicKey(block.Bytes)
	if err != nil {
		if _, pkcs1Err := x509.ParsePKCS1PublicKey(block.Bytes); pkcs1Err != nil {
			return err
		}
		return nil
	}
	if _, ok := parsed.(*rsa.PublicKey); !ok {
		return fmt.Errorf("public key is not RSA")
	}
	return nil
}

func (c *Config) validateAdmin() error {
	addr := strings.TrimSpace(c.Admin.ListenAddr)
	if addr == "" {
		return nil
	}
	_, portStr, err := net.SplitHostPort(addr)
	if err != nil {
		return fmt.Errorf("admin.listen_addr %q must be a valid host:port address: %w", addr, err)
	}
	port, err := strconv.Atoi(portStr)
	if err != nil || port < 0 || port > 65535 {
		return fmt.Errorf("admin.listen_addr %q port must be between 0 and 65535", addr)
	}
	if port > 0 {
		if c.Server.HTTPOn() && port == c.Server.Port {
			return fmt.Errorf("admin.listen_addr %q uses server.port %d: the admin and public HTTP listeners need distinct ports", addr, c.Server.Port)
		}
		if c.Server.TLS.Enabled && port == c.Server.TLS.Port {
			return fmt.Errorf("admin.listen_addr %q uses server.tls.port %d: the admin and HTTPS listeners need distinct ports", addr, c.Server.TLS.Port)
		}
	}
	return nil
}

// Addr returns the listen address.
func (c *Config) Addr() string {
	return fmt.Sprintf("%s:%d", c.Server.Host, c.Server.Port)
}

// DefaultAPIPathPrefix is the version segment assumed for an OpenAI-format
// provider that does not state one.
const DefaultAPIPathPrefix = "/v1"

// EffectiveAPIPathPrefix returns the version segment for this provider,
// normalised to a leading slash and no trailing one.
func (c *ProviderConfig) EffectiveAPIPathPrefix() string {
	if c.APIPathPrefix == nil {
		return DefaultAPIPathPrefix
	}
	return normalizePathPrefix(*c.APIPathPrefix)
}

// EndpointURL builds an upstream URL for a versioned path such as
// "/v1/chat/completions", replacing the caller's assumed "/v1" with whatever
// this provider actually uses.
//
// A base_url that already ends in the prefix keeps it rather than repeating it:
// "https://api.cohere.ai/compatibility/v1" resolves to ".../compatibility/v1/
// chat/completions", not ".../v1/v1/...".
func (c *ProviderConfig) EndpointURL(path string) string {
	return JoinEndpoint(c.BaseURL, c.EffectiveAPIPathPrefix(), path)
}

// JoinEndpoint is EndpointURL for callers holding a base URL rather than a
// config — the registry builds probe URLs before any provider exists.
func JoinEndpoint(baseURL, prefix, path string) string {
	base := strings.TrimRight(baseURL, "/")
	if onPerplexity(base) {
		prefix = DefaultAPIPathPrefix
		if path == "/v1/chat/completions" {
			base, prefix = strings.TrimSuffix(base, DefaultAPIPathPrefix), ""
		}
	}
	path = trimDefaultPrefix(path)
	if prefix == "" {
		return base + path
	}
	if strings.HasSuffix(base, prefix) {
		return base + path
	}
	return base + prefix + path
}

// onPerplexity reports whether baseURL is the root of Perplexity's own host,
// with or without /v1; under a path of its own there, the prefix counts. Chat
// completions have no version segment at the root: POST /chat/completions, the
// same as POST /v1/sonar (its pages on the OpenAI SDK and on the move from
// Sonar, read on 25 December 2026). The host answers 404 at
// /v1/chat/completions, and at /responses, /models and /embeddings without the
// segment. No api_path_prefix is right for both, so none counts there.
func onPerplexity(baseURL string) bool {
	const host = "api.perplexity.ai"
	if !strings.Contains(strings.ToLower(baseURL), host) {
		return false
	}
	u, err := url.Parse(baseURL)
	if err != nil || strings.TrimSuffix(strings.ToLower(u.Hostname()), ".") != host {
		return false
	}
	path := strings.TrimRight(u.Path, "/")
	return path == "" || path == DefaultAPIPathPrefix
}

// trimDefaultPrefix removes the "/v1" the call sites hardcode, but only when it
// is a whole path segment. A blind TrimPrefix eats the "/v1" out of "/v10/models"
// and "/v1beta/models", leaving "0/models" to be re-prefixed into "/v20/models".
// Only the proxy endpoints take a caller-supplied path, so that is where a
// non-"/v1" version segment can actually arrive.
func trimDefaultPrefix(path string) string {
	if path == DefaultAPIPathPrefix {
		return ""
	}
	if strings.HasPrefix(path, DefaultAPIPathPrefix+"/") {
		return strings.TrimPrefix(path, DefaultAPIPathPrefix)
	}
	return path
}

func normalizePathPrefix(prefix string) string {
	prefix = strings.TrimRight(strings.TrimSpace(prefix), "/")
	if prefix == "" {
		return ""
	}
	if !strings.HasPrefix(prefix, "/") {
		prefix = "/" + prefix
	}
	return prefix
}

// VideoConfig is opt-in. Runtime kill-switch changes live in Redis; this value
// is startup-only. Canonical requests are retained as plaintext metadata in v1.
type VideoConfig struct {
	Enabled              bool                           `yaml:"enabled" json:"enabled"`
	KillSwitch           bool                           `yaml:"kill_switch" json:"kill_switch"`
	Store                string                         `yaml:"store" json:"store"`
	AllowNonDurableStore bool                           `yaml:"allow_non_durable_store" json:"allow_non_durable_store"`
	CorrelationSecret    string                         `yaml:"correlation_secret" json:"-"`
	Submit               VideoSubmitConfig              `yaml:"submit" json:"submit"`
	Poll                 VideoPollConfig                `yaml:"poll" json:"poll"`
	Copy                 VideoCopyConfig                `yaml:"copy" json:"copy"`
	Reconcile            VideoReconcileConfig           `yaml:"reconcile" json:"reconcile"`
	Media                VideoMediaConfig               `yaml:"media" json:"media"`
	Artifacts            VideoArtifactsConfig           `yaml:"artifacts" json:"artifacts"`
	Retention            VideoRetentionConfig           `yaml:"retention" json:"retention"`
	Limits               VideoLimitsConfig              `yaml:"limits" json:"limits"`
	Providers            map[string]VideoProviderConfig `yaml:"providers" json:"providers"`
}
type VideoSubmitConfig struct {
	SyncWait                 time.Duration `yaml:"sync_wait" json:"sync_wait"`
	Deadline                 time.Duration `yaml:"deadline" json:"deadline"`
	UnknownReconcileDeadline time.Duration `yaml:"unknown_reconcile_deadline" json:"unknown_reconcile_deadline"`
	LeaseTTL                 time.Duration `yaml:"lease_ttl" json:"lease_ttl"`
}
type VideoPollConfig struct {
	MaxConcurrentTotal       int           `yaml:"max_concurrent_total" json:"max_concurrent_total"`
	PerProviderMaxConcurrent int           `yaml:"per_provider_max_concurrent" json:"per_provider_max_concurrent"`
	MaxInterval              time.Duration `yaml:"max_interval" json:"max_interval"`
	MaxConsecutiveFailures   int           `yaml:"max_consecutive_failures" json:"max_consecutive_failures"`
	MaxUnknownStatus         int           `yaml:"max_unknown_status" json:"max_unknown_status"`
	TimeoutReconcileWindow   time.Duration `yaml:"timeout_reconcile_window" json:"timeout_reconcile_window"`
}
type VideoCopyConfig struct {
	Deadline      time.Duration `yaml:"deadline" json:"deadline"`
	MaxConcurrent int           `yaml:"max_concurrent" json:"max_concurrent"`
}
type VideoReconcileConfig struct {
	AllowAbsentResubmit bool `yaml:"allow_absent_resubmit" json:"allow_absent_resubmit"`
}
type VideoMediaConfig struct {
	MaxInlineBytes      int64         `yaml:"max_inline_bytes" json:"max_inline_bytes"`
	FetchTimeout        time.Duration `yaml:"fetch_timeout" json:"fetch_timeout"`
	TotalIngressTimeout time.Duration `yaml:"total_ingress_timeout" json:"total_ingress_timeout"`
	MaxDecodedPixels    int64         `yaml:"max_decoded_pixels" json:"max_decoded_pixels"`
}
type VideoArtifactsConfig struct {
	Backend  string             `yaml:"backend" json:"backend"`
	TTL      time.Duration      `yaml:"ttl" json:"ttl"`
	MaxBytes int64              `yaml:"max_bytes" json:"max_bytes"`
	Disk     VideoDiskConfig    `yaml:"disk" json:"disk"`
	S3       VideoS3Config      `yaml:"s3" json:"s3"`
	Presign  VideoPresignConfig `yaml:"presign" json:"presign"`
}
type VideoDiskConfig struct {
	Root string `yaml:"root" json:"root"`
}
type VideoS3Config struct {
	Bucket    string `yaml:"bucket" json:"bucket"`
	Prefix    string `yaml:"prefix" json:"prefix"`
	Region    string `yaml:"region" json:"region"`
	AccessKey string `yaml:"access_key" json:"-"`
	SecretKey string `yaml:"secret_key" json:"-"`
	SSE       string `yaml:"sse" json:"sse"`
}
type VideoPresignConfig struct {
	Enabled bool          `yaml:"enabled" json:"enabled"`
	TTL     time.Duration `yaml:"ttl" json:"ttl"`
}
type VideoRetentionConfig struct {
	JobMetadata time.Duration `yaml:"job_metadata" json:"job_metadata"`
	Idempotency time.Duration `yaml:"idempotency" json:"idempotency"`
}
type VideoLimitsConfig struct {
	OrgMaxActiveJobs int `yaml:"org_max_active_jobs" json:"org_max_active_jobs"`
	OrgSubmitRPM     int `yaml:"org_submit_rpm" json:"org_submit_rpm"`
}
type VideoProviderConfig struct {
	Enabled                 bool                   `yaml:"enabled" json:"enabled"`
	APIKey                  string                 `yaml:"api_key" json:"-"`
	CredentialRef           string                 `yaml:"credential_ref" json:"credential_ref"`
	BaseURL                 string                 `yaml:"base_url" json:"base_url"`
	Region                  string                 `yaml:"region" json:"region"`
	AccountRef              string                 `yaml:"account_ref" json:"account_ref"`
	Models                  []string               `yaml:"models" json:"models"`
	Limits                  VideoProviderLimits    `yaml:"limits" json:"limits"`
	Deadlines               VideoProviderDeadlines `yaml:"deadlines" json:"deadlines"`
	Poll                    VideoProviderPoll      `yaml:"poll" json:"poll"`
	AllowUnpricedModels     bool                   `yaml:"allow_unpriced_models" json:"allow_unpriced_models"`
	TariffRevision          string                 `yaml:"tariff_revision" json:"tariff_revision"`
	SafetyIdentifierMode    string                 `yaml:"safety_identifier_mode" json:"safety_identifier_mode"`
	ExecutionExpiresAfter   int                    `yaml:"execution_expires_after" json:"execution_expires_after"`
	AcknowledgePublicOutput bool                   `yaml:"acknowledge_public_output" json:"acknowledge_public_output"`
	MinTokensWithVideoInput int64                  `yaml:"min_tokens_with_video_input" json:"min_tokens_with_video_input"`
}
type VideoProviderLimits struct {
	SubmitRPM      int `yaml:"submit_rpm" json:"submit_rpm"`
	PollQPS        int `yaml:"poll_qps" json:"poll_qps"`
	MaxActiveTasks int `yaml:"max_active_tasks" json:"max_active_tasks"`
}
type VideoProviderDeadlines struct {
	Connect   time.Duration `yaml:"connect" json:"connect"`
	Read      time.Duration `yaml:"read" json:"read"`
	Submit    time.Duration `yaml:"submit" json:"submit"`
	Run       time.Duration `yaml:"run" json:"run"`
	Reconcile time.Duration `yaml:"reconcile" json:"reconcile"`
}
type VideoProviderPoll struct {
	BaseInterval time.Duration `yaml:"base_interval" json:"base_interval"`
}

func defaultVideoConfig() VideoConfig {
	return VideoConfig{
		Store: "redis", Providers: make(map[string]VideoProviderConfig),
		Submit:    VideoSubmitConfig{SyncWait: 5 * time.Second, Deadline: 30 * time.Second, UnknownReconcileDeadline: 15 * time.Minute, LeaseTTL: 60 * time.Second},
		Poll:      VideoPollConfig{MaxConcurrentTotal: 32, PerProviderMaxConcurrent: 8, MaxInterval: 60 * time.Second, MaxConsecutiveFailures: 20, MaxUnknownStatus: 3, TimeoutReconcileWindow: 2 * time.Hour},
		Copy:      VideoCopyConfig{Deadline: 10 * time.Minute, MaxConcurrent: 8},
		Media:     VideoMediaConfig{MaxInlineBytes: 20971520, FetchTimeout: 20 * time.Second, TotalIngressTimeout: 60 * time.Second, MaxDecodedPixels: 36000000},
		Artifacts: VideoArtifactsConfig{Backend: "disk", TTL: 24 * time.Hour, MaxBytes: 2147483648, Disk: VideoDiskConfig{Root: "/var/lib/agentcc/video"}, S3: VideoS3Config{Prefix: "video/", SSE: "AES256"}, Presign: VideoPresignConfig{TTL: 15 * time.Minute}},
		Retention: VideoRetentionConfig{JobMetadata: 720 * time.Hour, Idempotency: 720 * time.Hour}, Limits: VideoLimitsConfig{OrgMaxActiveJobs: 10, OrgSubmitRPM: 60},
	}
}
func (c *Config) validateVideo() error {
	v := c.Video
	if v.Enabled {
		switch v.Store {
		case "redis":
			if !c.Redis.Enabled {
				return fmt.Errorf("video.store redis requires redis.enabled")
			}
		case "memory":
			if !v.AllowNonDurableStore {
				return fmt.Errorf("video.store memory requires video.allow_non_durable_store")
			}
		default:
			return fmt.Errorf("video.store must be redis or memory")
		}
		durations := map[string]time.Duration{"submit.deadline": v.Submit.Deadline, "submit.unknown_reconcile_deadline": v.Submit.UnknownReconcileDeadline, "submit.lease_ttl": v.Submit.LeaseTTL, "poll.max_interval": v.Poll.MaxInterval, "poll.timeout_reconcile_window": v.Poll.TimeoutReconcileWindow, "copy.deadline": v.Copy.Deadline, "media.fetch_timeout": v.Media.FetchTimeout, "media.total_ingress_timeout": v.Media.TotalIngressTimeout, "artifacts.ttl": v.Artifacts.TTL, "retention.job_metadata": v.Retention.JobMetadata, "retention.idempotency": v.Retention.Idempotency}
		for k, d := range durations {
			if d <= 0 {
				return fmt.Errorf("video.%s must be positive", k)
			}
		}
		if v.Submit.SyncWait < 0 || v.Submit.SyncWait > v.Submit.Deadline {
			return fmt.Errorf("video.submit.sync_wait must be within submit.deadline")
		}
		limits := map[string]int64{"poll.max_concurrent_total": int64(v.Poll.MaxConcurrentTotal), "poll.per_provider_max_concurrent": int64(v.Poll.PerProviderMaxConcurrent), "poll.max_consecutive_failures": int64(v.Poll.MaxConsecutiveFailures), "poll.max_unknown_status": int64(v.Poll.MaxUnknownStatus), "copy.max_concurrent": int64(v.Copy.MaxConcurrent), "media.max_inline_bytes": v.Media.MaxInlineBytes, "media.max_decoded_pixels": v.Media.MaxDecodedPixels, "artifacts.max_bytes": v.Artifacts.MaxBytes, "limits.org_max_active_jobs": int64(v.Limits.OrgMaxActiveJobs), "limits.org_submit_rpm": int64(v.Limits.OrgSubmitRPM)}
		for k, n := range limits {
			if n <= 0 {
				return fmt.Errorf("video.%s must be positive", k)
			}
		}
		switch v.Artifacts.Backend {
		case "disk":
			if strings.TrimSpace(v.Artifacts.Disk.Root) == "" {
				return fmt.Errorf("video.artifacts.disk.root required")
			}
		case "s3":
			if v.Artifacts.S3.Bucket == "" || v.Artifacts.S3.Region == "" {
				return fmt.Errorf("video.artifacts.s3 bucket and region required")
			}
		default:
			return fmt.Errorf("video.artifacts.backend must be disk or s3")
		}
		if v.Artifacts.Presign.Enabled && (v.Artifacts.Backend != "s3" || v.Artifacts.Presign.TTL <= 0 || v.Artifacts.Presign.TTL > 15*time.Minute) {
			return fmt.Errorf("video.artifacts.presign requires s3 and ttl in (0, 15m]")
		}
	}
	registry := capability.NewRegistry()
	for name, p := range v.Providers {
		if !p.Enabled {
			continue
		}
		prefix := "video.providers." + name + "."
		caps, ok := registry.Service(name)
		if !ok {
			return fmt.Errorf("%smodels: unsupported provider", prefix)
		}
		key := p.APIKey
		if p.CredentialRef != "" {
			ref, ok := strings.CutPrefix(p.CredentialRef, "provider:")
			if !ok {
				return fmt.Errorf("%scredential_ref must use provider:<name>", prefix)
			}
			inherited, ok := c.Providers[ref]
			if !ok {
				return fmt.Errorf("%scredential_ref not found", prefix)
			}
			if key == "" {
				key = inherited.APIKey
			}
		}
		if !videoCredentialValid(key) {
			return fmt.Errorf("%scredentials required (literal, expanded ENV or supported secret URI)", prefix)
		}
		if len(p.Models) == 0 {
			return fmt.Errorf("%smodels required", prefix)
		}
		for _, id := range p.Models {
			if _, err := registry.Model(name, id); err != nil {
				return fmt.Errorf("%smodels: %w", prefix, err)
			}
		}
		foundRegion := false
		for _, region := range caps.Regions {
			if region == p.Region {
				foundRegion = true
			}
		}
		if !foundRegion {
			return fmt.Errorf("%sregion unsupported", prefix)
		}
		u, err := url.Parse(p.BaseURL)
		if err != nil || u.Scheme != "https" || u.Host == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" {
			return fmt.Errorf("%sbase_url must be https without credentials, query or fragment", prefix)
		}
		if strings.TrimSpace(p.AccountRef) == "" {
			return fmt.Errorf("%saccount_ref required", prefix)
		}
		for k, n := range map[string]int{"submit_rpm": p.Limits.SubmitRPM, "poll_qps": p.Limits.PollQPS, "max_active_tasks": p.Limits.MaxActiveTasks} {
			if n <= 0 {
				return fmt.Errorf("%slimits.%s must be positive", prefix, k)
			}
		}
		for k, d := range map[string]time.Duration{"connect": p.Deadlines.Connect, "read": p.Deadlines.Read, "submit": p.Deadlines.Submit, "run": p.Deadlines.Run, "reconcile": p.Deadlines.Reconcile} {
			if d <= 0 {
				return fmt.Errorf("%sdeadlines.%s must be positive", prefix, k)
			}
		}
		if p.Deadlines.Reconcile >= 7*24*time.Hour {
			return fmt.Errorf("%sdeadlines.reconcile must be below provider retention (7d)", prefix)
		}
		if p.Poll.BaseInterval < caps.PollMinInterval {
			return fmt.Errorf("%spoll.base_interval below provider minimum", prefix)
		}
		if p.TariffRevision == "" && !p.AllowUnpricedModels || p.TariffRevision != "" && p.TariffRevision != tariff.RevisionFor(name) {
			return fmt.Errorf("%stariff_revision must be known or allow_unpriced_models enabled", prefix)
		}
		if (caps.OutputACL == video.ACLUnknown || caps.OutputACL == video.ACLPublicDefault || caps.OutputACL == "") && !p.AcknowledgePublicOutput {
			return fmt.Errorf("%sacknowledge_public_output required for unknown/public output ACL", prefix)
		}
		switch p.SafetyIdentifierMode {
		case "none":
		case "org_key_hmac":
			if !videoCredentialValid(v.CorrelationSecret) {
				return fmt.Errorf("video.correlation_secret required for org_key_hmac")
			}
		default:
			return fmt.Errorf("%ssafety_identifier_mode must be none or org_key_hmac", prefix)
		}
		// execution_expires_after is a BytePlus task parameter; other services
		// have no equivalent and must leave it unset.
		if name == "byteplus" && (p.ExecutionExpiresAfter < 3600 || p.ExecutionExpiresAfter > 259200 || time.Duration(p.ExecutionExpiresAfter)*time.Second < p.Deadlines.Run) {
			return fmt.Errorf("%sexecution_expires_after must be in [3600,259200] and cover deadlines.run", prefix)
		}
		if name != "byteplus" && p.ExecutionExpiresAfter != 0 {
			return fmt.Errorf("%sexecution_expires_after is only supported for byteplus", prefix)
		}
		if name != "byteplus" && p.MinTokensWithVideoInput != 0 {
			return fmt.Errorf("%smin_tokens_with_video_input is only supported for byteplus", prefix)
		}
		if p.MinTokensWithVideoInput < 0 {
			return fmt.Errorf("%smin_tokens_with_video_input cannot be negative", prefix)
		}
	}
	return nil
}
func videoCredentialValid(s string) bool {
	if strings.TrimSpace(s) == "" || strings.Contains(s, "${") {
		return false
	}
	scheme, rest, isURI := strings.Cut(s, "://")
	if !isURI {
		return true
	}
	return rest != "" && (scheme == "vault" || scheme == "aws-sm" || scheme == "gcp-sm" || scheme == "azure-kv")
}

// ValidMetadataEnforcement accepts the omitted legacy mode as Off.
func ValidMetadataEnforcement(mode string) bool {
	return mode == "" || mode == "off" || mode == "log_only" || mode == "reject"
}
