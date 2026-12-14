package config

import (
	"context"
	"crypto/rsa"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"net/url"
	"os"
	"runtime"
	"strconv"
	"strings"
	"time"

	video "github.com/futureagi/agentcc-gateway/internal/providers/video"
	"github.com/futureagi/agentcc-gateway/internal/video/capability"
	"github.com/futureagi/agentcc-gateway/internal/video/tariff"
	"gopkg.in/yaml.v3"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
)

// Config is the top-level gateway configuration.
type Config struct {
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
}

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
	Prefix         string        `yaml:"prefix" json:"prefix"` // global key prefix, default "agentcc:"
	RequireDurable bool          `yaml:"require_durable" json:"require_durable"`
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
	Enabled         bool                         `yaml:"enabled" json:"enabled"`
	Endpoint        string                       `yaml:"endpoint" json:"endpoint"`
	MaxAgentDepth   int                          `yaml:"max_agent_depth" json:"max_agent_depth"`
	ToolCallTimeout time.Duration                `yaml:"tool_call_timeout" json:"tool_call_timeout"`
	SessionTTL      time.Duration                `yaml:"session_ttl" json:"session_ttl"`
	Separator       string                       `yaml:"separator" json:"separator"`
	Servers         map[string]MCPServerConfig   `yaml:"servers" json:"servers"`
	Guardrails      MCPGuardrailConfig           `yaml:"guardrails" json:"guardrails"`
	ToolVersions    map[string]ToolVersionConfig `yaml:"tool_versions" json:"tool_versions"`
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
}

// MCPAuthConfig holds auth settings for an upstream MCP server.
type MCPAuthConfig struct {
	Type   string `yaml:"type" json:"type"`     // "bearer", "api_key", "none"
	Token  string `yaml:"token" json:"token"`   // for bearer
	Header string `yaml:"header" json:"header"` // for api_key
	Key    string `yaml:"key" json:"key"`       // for api_key
}

// PrivacyConfig controls message redaction in logs.
type PrivacyConfig struct {
	Enabled  bool                  `yaml:"enabled" json:"enabled"`
	Mode     string                `yaml:"mode" json:"mode"` // "full", "patterns", "none"
	Patterns []RedactPatternConfig `yaml:"redact_patterns" json:"redact_patterns"`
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
	ValidationEnabled *bool                          `yaml:"validation_enabled" json:"validation_enabled"` // nil = default true
	Overrides         map[string]ModelOverrideConfig `yaml:"overrides" json:"overrides"`

	// CatalogueURL is fetched at startup and every CatalogueSyncInterval for a
	// newer pricing catalogue (LiteLLM format). Empty turns the sync off, for
	// air-gapped deployments. Read at startup only; a reload does not change it.
	CatalogueURL          string        `yaml:"catalogue_url" json:"catalogue_url"`
	CatalogueSyncInterval time.Duration `yaml:"catalogue_sync_interval" json:"catalogue_sync_interval"` // default 24h, minimum 1h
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
	Name          string                    `yaml:"name" json:"name"`
	Key           string                    `yaml:"key" json:"-"`
	Owner         string                    `yaml:"owner" json:"owner"`
	KeyType       string                    `yaml:"key_type" json:"key_type"`             // "byok" (default) or "managed"
	CreditBalance float64                   `yaml:"credit_balance" json:"credit_balance"` // initial USD balance for managed keys
	Models        []string                  `yaml:"models" json:"models"`
	Providers     []string                  `yaml:"providers" json:"providers"`
	RateLimitRPM  int                       `yaml:"rate_limit_rpm" json:"rate_limit_rpm"`
	RateLimitTPM  int                       `yaml:"rate_limit_tpm" json:"rate_limit_tpm"`
	Metadata      map[string]string         `yaml:"metadata" json:"metadata"`
	ExpiresAt     string                    `yaml:"expires_at" json:"expires_at"`
	AllowedIPs    []string                  `yaml:"allowed_ips" json:"allowed_ips,omitempty"`
	AllowedTools  []string                  `yaml:"allowed_tools" json:"allowed_tools,omitempty"`
	DeniedTools   []string                  `yaml:"denied_tools" json:"denied_tools,omitempty"`
	Guardrails    *KeyGuardrailPolicyConfig `yaml:"guardrails" json:"guardrails,omitempty"`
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
	// MaxInFlight caps concurrent active requests before shedding with 503 Retry-After: 1.
	MaxInFlight           int           `yaml:"max_in_flight" json:"max_in_flight"`
	DefaultRequestTimeout time.Duration `yaml:"default_request_timeout" json:"default_request_timeout"`

	// MaxRequestTimeout is the longest a request may run, whatever a client
	// asks for in x-agentcc-timeout or a per-model timeout states. Unset, it
	// becomes WriteTimeout, which is the bound a request used to get anyway.
	// It may be set above WriteTimeout: the middleware holds the response
	// write deadline at this ceiling, so WriteTimeout no longer decides when
	// a request the gateway resolved a deadline for can still answer.
	MaxRequestTimeout time.Duration `yaml:"max_request_timeout" json:"max_request_timeout"`

	// HTTPEnabled serves plain HTTP on Port. Nil means true, so a config
	// file that predates TLS keeps its listener. Turn it off once every
	// caller has moved to the TLS listener.
	HTTPEnabled *bool `yaml:"http_enabled" json:"http_enabled,omitempty"`

	// TLS serves HTTPS on its own port, from a certificate and key file
	// that are reloaded when they change.
	TLS ServerTLSConfig `yaml:"tls" json:"tls"`

	// SecurityHeaders are the baseline response headers on every response.
	SecurityHeaders SecurityHeadersConfig `yaml:"security_headers" json:"security_headers"`

	// envErrors are listener switches in the environment that are not true
	// or false; Validate refuses them.
	envErrors []string
}

// SecurityHeadersConfig sets the baseline response headers: nosniff, frame
// DENY, no-referrer and a CSP that loads nothing on every response, and
// Strict-Transport-Security on requests that arrived over HTTPS.
type SecurityHeadersConfig struct {
	// Enabled is nil for on, so a config file that predates it gets them.
	Enabled *bool `yaml:"enabled" json:"enabled,omitempty"`
	// HSTSMaxAge is the Strict-Transport-Security max-age, a duration such
	// as 8760h; one year by default, 0s to send no Strict-Transport-Security.
	// In the config file a bare 0 also means 0s; any other bare number is
	// refused, since a duration needs its unit.
	HSTSMaxAge time.Duration `yaml:"hsts_max_age" json:"hsts_max_age"`
	// HSTSIncludeSubdomains adds includeSubDomains. Turn it on only once
	// every subdomain of the gateway's host serves HTTPS.
	HSTSIncludeSubdomains bool `yaml:"hsts_include_subdomains" json:"hsts_include_subdomains"`
	// HSTSPreload adds preload; it needs includeSubDomains and a max-age of
	// at least a year.
	HSTSPreload bool `yaml:"hsts_preload" json:"hsts_preload"`
}

// Security header defaults and limits.
const (
	DefaultHSTSMaxAge = 365 * 24 * time.Hour
	// MinHSTSPreloadMaxAge is the shortest max-age a preload list accepts.
	MinHSTSPreloadMaxAge = 365 * 24 * time.Hour
)

// On reports whether the security headers are sent.
func (s SecurityHeadersConfig) On() bool { return s.Enabled == nil || *s.Enabled }

// ServerTLSConfig is the gateway's own HTTPS listener.
type ServerTLSConfig struct {
	Enabled bool `yaml:"enabled" json:"enabled"`
	// Port is the HTTPS port; 8443 by default.
	Port int `yaml:"port" json:"port"`
	// CertFile is PEM: the leaf first, then any intermediates, all served.
	CertFile string `yaml:"cert_file" json:"cert_file"`
	KeyFile  string `yaml:"key_file" json:"key_file"`
	// MinVersion is "1.2" (the default) or "1.3".
	MinVersion string `yaml:"min_version" json:"min_version"`
	// ReloadInterval is how often the files are re-read; a changed pair is
	// served from the next handshake on. Between 0 and 1m, 30s by default.
	ReloadInterval time.Duration `yaml:"reload_interval" json:"reload_interval"`
}

// Server TLS defaults and limits.
const (
	DefaultTLSPort           = 8443
	DefaultTLSMinVersion     = "1.2"
	DefaultTLSReloadInterval = 30 * time.Second
	// MaxTLSReloadInterval keeps a rotated certificate served within a minute.
	MaxTLSReloadInterval = time.Minute
)

// HTTPOn reports whether the plain HTTP listener is on.
func (s ServerConfig) HTTPOn() bool { return s.HTTPEnabled == nil || *s.HTTPEnabled }

// ServingAddr is the address the gateway answers on: the HTTP listener, or
// the HTTPS one when HTTP is off.
func (c *Config) ServingAddr() string {
	if c.Server.HTTPOn() {
		return c.Addr()
	}
	return c.TLSAddr()
}

// TLSAddr returns the HTTPS listen address.
func (c *Config) TLSAddr() string {
	return net.JoinHostPort(c.Server.Host, strconv.Itoa(c.Server.TLS.Port))
}

type ProviderConfig struct {
	// AllowAmbientGoogleAuth is set only for the operator registry, never for tenant overrides.
	AllowAmbientGoogleAuth bool   `yaml:"-" json:"-"`
	BaseURL                string `yaml:"base_url" json:"base_url"`
	APIKey                 string `yaml:"api_key" json:"-"`
	APIFormat              string `yaml:"api_format" json:"api_format"`

	// APIPathPrefix is the version segment placed between base_url and each
	// endpoint — "/v1" unless the provider says otherwise. Set it to "" for an
	// upstream that serves /chat/completions with no version (Perplexity's
	// Sonar API), or to something else entirely (DeepInfra uses /v1/openai).
	//
	// nil takes the preset's value, or "/v1". A pointer because "" is a
	// meaningful setting distinct from unset. openai-format providers only.
	APIPathPrefix  *string           `yaml:"api_path_prefix" json:"api_path_prefix"`
	DefaultTimeout time.Duration     `yaml:"default_timeout" json:"default_timeout"`
	MaxConcurrent  int               `yaml:"max_concurrent" json:"max_concurrent"`
	ConnPoolSize   int               `yaml:"conn_pool_size" json:"conn_pool_size"`
	Headers        map[string]string `yaml:"headers" json:"headers"`
	Models         []string          `yaml:"models" json:"models"`
	Priority       int               `yaml:"priority" json:"priority"`
	Weight         int               `yaml:"weight" json:"weight"`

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

// ProviderCredentials lists the credential values of every configured
// provider: API keys, AWS secret keys and session tokens, the private key of
// a Google service account, and the values of headers whose name marks a
// credential (with the token alone as well, for a value that follows a known
// scheme such as "Bearer <token>").
// The gateway removes them from the error text it records, since an upstream
// can quote its key back.
func (c *Config) ProviderCredentials() []string {
	if c == nil {
		return nil
	}
	var out []string
	for _, p := range c.Providers {
		for _, s := range []string{p.APIKey, p.AWSSecretAccessKey, p.AWSSessionToken, ServiceAccountPrivateKey(p.ServiceAccountJSON)} {
			if s != "" {
				out = append(out, s)
			}
		}
		for name, value := range p.Headers {
			value = strings.TrimSpace(value)
			if value == "" || !credentialHeaderName(name) {
				continue
			}
			out = append(out, value)
			if token := schemeToken(value); token != "" {
				out = append(out, token)
			}
		}
	}
	return out
}

// ServiceAccountPrivateKey is the private_key of a Google service account
// key file's JSON, or "" when there is none to read.
func ServiceAccountPrivateKey(serviceAccountJSON string) string {
	if strings.TrimSpace(serviceAccountJSON) == "" {
		return ""
	}
	var account struct {
		PrivateKey string `json:"private_key"`
	}
	if err := json.Unmarshal([]byte(serviceAccountJSON), &account); err != nil {
		return ""
	}
	return account.PrivateKey
}

// VideoCredentials lists the credentials the video service calls out with:
// each video provider's API key and the S3 artifact store's secret key. The
// gateway removes them from the error text it records, as it does
// ProviderCredentials. Call it once secret references are resolved.
func (c *Config) VideoCredentials() []string {
	if c == nil {
		return nil
	}
	var out []string
	for _, p := range c.Video.Providers {
		if p.APIKey != "" {
			out = append(out, p.APIKey)
		}
	}
	if s := c.Video.Artifacts.S3.SecretKey; s != "" {
		out = append(out, s)
	}
	return out
}

// AgentCredentials lists the credentials the gateway sends to the external
// A2A agents and upstream MCP servers it is configured with: bearer tokens and
// API key values. The gateway removes them from the error text it records, as
// it does ProviderCredentials, since an upstream can quote them back.
func (c *Config) AgentCredentials() []string {
	if c == nil {
		return nil
	}
	var out []string
	for _, a := range c.A2A.Agents {
		for _, s := range []string{a.Auth.Token, a.Auth.Key} {
			if s != "" {
				out = append(out, s)
			}
		}
	}
	for _, m := range c.MCP.Servers {
		for _, s := range []string{m.Auth.Token, m.Auth.Key} {
			if s != "" {
				out = append(out, s)
			}
		}
	}
	return out
}

// credentialSchemes are the authorization schemes after which a header value
// carries the token as its second word.
var credentialSchemes = []string{"bearer", "basic", "token", "apikey", "digest", "key"}

// nonCredentialHeaderSuffixes end the names of headers that carry an
// identifier, a type, a version or a limit rather than a credential.
var nonCredentialHeaderSuffixes = []string{
	"-id", "-type", "-scheme", "-version", "-scope", "-scopes", "-limit", "-budget",
}

// nonCredentialHeaderNames are exact header names known to carry no
// credential. Only whole names are listed, never a prefix.
var nonCredentialHeaderNames = []string{"idempotency-key", "x-portkey-provider"}

// schemeToken returns the token of a "<scheme> <token>" header value when the
// scheme is a known one, or "" otherwise.
func schemeToken(value string) string {
	scheme, token, ok := strings.Cut(value, " ")
	if !ok {
		return ""
	}
	for _, known := range credentialSchemes {
		if strings.EqualFold(scheme, known) {
			return strings.TrimSpace(token)
		}
	}
	return ""
}

// credentialHeaderName reports whether a configured header carries a
// credential, such as Authorization, x-api-key or api-key.
func credentialHeaderName(name string) bool {
	lower := strings.ToLower(strings.TrimSpace(name))
	for _, known := range nonCredentialHeaderNames {
		if lower == known {
			return false
		}
	}
	for _, suffix := range nonCredentialHeaderSuffixes {
		if strings.HasSuffix(lower, suffix) {
			return false
		}
	}
	for _, needle := range []string{"auth", "key", "token", "secret", "password", "credential", "signature", "cookie"} {
		if strings.Contains(lower, needle) {
			return true
		}
	}
	return false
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

// RateLimitConfig controls request rate limiting.
type RateLimitConfig struct {
	Enabled   bool `yaml:"enabled" json:"enabled"`
	GlobalRPM int  `yaml:"global_rpm" json:"global_rpm"`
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
}

// SemanticCacheConfig controls semantic similarity caching.
type SemanticCacheConfig struct {
	Enabled    bool           `yaml:"enabled" json:"enabled"`
	Backend    string         `yaml:"backend" json:"backend"`     // "memory" (default), "qdrant", "weaviate", "pinecone"
	Threshold  float64        `yaml:"threshold" json:"threshold"` // 0.0-1.0 cosine similarity
	Dimensions int            `yaml:"dimensions" json:"dimensions"`
	MaxEntries int            `yaml:"max_entries" json:"max_entries"`
	Qdrant     QdrantConfig   `yaml:"qdrant" json:"qdrant"`
	Weaviate   WeaviateConfig `yaml:"weaviate" json:"weaviate"`
	Pinecone   PineconeConfig `yaml:"pinecone" json:"pinecone"`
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
	FailureAction string `yaml:"failure_action" json:"failure_action"` // "stop" or "disclaimer"
}

// GuardrailRuleConfig defines a single guardrail rule.
type GuardrailRuleConfig struct {
	Name      string        `yaml:"name" json:"name"`
	Stage     string        `yaml:"stage" json:"stage"`   // "pre" or "post"
	Mode      string        `yaml:"mode" json:"mode"`     // "sync" or "async"
	Action    string        `yaml:"action" json:"action"` // "block", "warn", "log"
	Threshold float64       `yaml:"threshold" json:"threshold"`
	Timeout   time.Duration `yaml:"timeout" json:"timeout"`
	// Config contains provider-specific options (for example, max_new_tokens
	// for the ibm_ai external guardrail adapter).
	Config map[string]interface{} `yaml:"config" json:"config"`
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

// FastestConfig controls fastest-response (race) mode.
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

// MirrorConfig controls traffic mirroring for shadow testing.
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
	OnStatusCodes     []int         `yaml:"on_status_codes" json:"on_status_codes"`
	HalfOpenMaxProbes int           `yaml:"half_open_max_probes" json:"half_open_max_probes"` // 0 = unlimited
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
	MaxQueueSize  int           `yaml:"max_queue_size" json:"max_queue_size"`
	MaxRetries    int           `yaml:"max_retries" json:"max_retries"`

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

	// IncludeBodies attaches the prompt and completion to each span. Off by
	// default: it sends user content to the collector, and it is a separate
	// decision from logging.request_logging.include_bodies because the two
	// go to different places and are signed off separately. Content is
	// redacted with the org's privacy config exactly as the request log is.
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
	Name    string            `yaml:"name" json:"name"`
	Type    string            `yaml:"type" json:"type"` // webhook, slack, log
	URL     string            `yaml:"url" json:"url,omitempty"`
	Headers map[string]string `yaml:"headers" json:"headers,omitempty"`
}

type AdminConfig struct {
	Token         string `yaml:"token" json:"-"`
	PreviousToken string `yaml:"previous_token" json:"-"`
	// ListenAddr binds admin routes (/-/*) to a dedicated internal listener
	// when non-empty (for example "127.0.0.1:8081" or ":8081"). When empty,
	// admin routes are mounted on the main gateway listener.
	ListenAddr string `yaml:"listen_addr" json:"listen_addr,omitempty"`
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
	SyncInterval  time.Duration `yaml:"sync_interval" json:"sync_interval"`     // periodic re-sync (0 = disabled)
}

// EnvAllowPrivateProviderURLs names the env var behind
// OrgProvidersConfig.AllowPrivateURLs. The Django backend reads the same name
// for model discovery and saving providers, so one setting covers both.
const EnvAllowPrivateProviderURLs = "AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS"

// OrgProvidersConfig governs the providers orgs configure through the control
// plane (not the ones in this file's providers section, which are trusted).
type OrgProvidersConfig struct {
	// AllowPrivateURLs lets an org provider's base_url point at private and
	// LAN addresses (RFC 1918, 100.64.0.0/10, fc00::/7, fec0::/10, and host names such
	// as Docker service names that resolve to them): a local Ollama or vLLM.
	// Off by default, since on a shared gateway it lets any org reach
	// internal hosts. Loopback, link-local, cloud metadata, multicast and
	// unspecified addresses stay refused regardless.
	//
	// The same setting governs every other outbound address an org or API
	// caller chooses: org guardrail endpoints (futureagi base_url, webhook
	// url, external provider endpoints), org alert channel URLs, and the
	// webhook_url of a scheduled completion. With it off, an org config
	// pointing at an in-cluster service is refused; an org presidio config
	// without an endpoint (default http://localhost:5001) is refused either
	// way.
	AllowPrivateURLs bool `yaml:"allow_private_urls" json:"allow_private_urls"`

	// PlatformEvalOrigins are the origins (scheme://host[:port]) of this
	// platform's own evaluation API. The control plane fills an organization's
	// Future AGI check with its own base URL (often http://localhost:8000 on a
	// self-hosted install), so a check whose base_url is exactly one of these
	// origins connects like the operator's checks do, with the organization's
	// own keys only. The control plane URL and https://api.futureagi.com are
	// always included, and so is BASE_URL when set: the API's own address,
	// which a Docker install's gateway reads from the same .env. Set with
	// AGENTCC_PLATFORM_EVAL_ORIGINS (comma-separated).
	PlatformEvalOrigins []string `yaml:"platform_eval_origins" json:"platform_eval_origins"`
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
	TrustedProxies int      `yaml:"trusted_proxies" json:"trusted_proxies"` // number of trusted proxy hops for X-Forwarded-For
	Allow          []string `yaml:"allow" json:"allow"`                     // allowed IPs/CIDRs (empty = all allowed)
	Deny           []string `yaml:"deny" json:"deny"`                       // denied IPs/CIDRs (takes precedence over allow)
}

// DefaultConfig starts a new configuration. Persist these settings when authoring
// one; a file without them must keep its original admission policy on reload.
func DefaultConfig() *Config {
	cfg := loadDefaults()
	cfg.Routing.CircuitBreaker.HalfOpenMaxProbes = 1
	cfg.Routing.CircuitBreaker.GateDirectCalls = true
	return cfg
}

// loadDefaults contains only defaults compatible with an existing deployment.
func loadDefaults() *Config {
	return &Config{
		ModelDatabase: ModelDatabaseConfig{
			CatalogueURL:          modeldb.DefaultCatalogueURL,
			CatalogueSyncInterval: modeldb.DefaultSyncInterval,
		},
		Video: defaultVideoConfig(),
		Server: ServerConfig{
			Port:                  8080,
			Host:                  "0.0.0.0",
			ReadHeaderTimeout:     5 * time.Second,
			ReadTimeout:           60 * time.Second,
			WriteTimeout:          300 * time.Second,
			IdleTimeout:           120 * time.Second,
			ShutdownTimeout:       30 * time.Second,
			MaxRequestBodySize:    50 * 1024 * 1024, // 50MB
			MaxInFlight:           max(runtime.GOMAXPROCS(0)*64, 512),
			MaxHeaderBytes:        1 << 20, // 1MB (matches Go's default)
			DefaultRequestTimeout: 60 * time.Second,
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
		RateLimiting: RateLimitConfig{Enabled: true},
		Cache: CacheConfig{
			Enabled:    false,
			DefaultTTL: 5 * time.Minute,
			MaxEntries: 10000,
		},
		Guardrails: GuardrailsConfig{
			Enabled:        false,
			FailOpen:       true,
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
			Enabled:         false,
			Endpoint:        "/mcp",
			MaxAgentDepth:   10,
			ToolCallTimeout: 30 * time.Second,
			SessionTTL:      30 * time.Minute,
			Separator:       "_",
		},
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

	if path != "" {
		if err := loadFromFile(cfg, path); err != nil {
			return nil, fmt.Errorf("loading config file: %w", err)
		}
	}

	loadFromEnv(cfg)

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

	// Unset, the ceiling is write_timeout, the bound a request got anyway. A
	// ceiling above it is kept: middleware.Timeout holds the response write
	// deadline at the ceiling, so write_timeout is a default for a client that
	// reads slowly, not a limit on how long a request may take.
	if cfg.Server.MaxRequestTimeout <= 0 {
		cfg.Server.MaxRequestTimeout = cfg.Server.WriteTimeout
	}

	if err := cfg.Validate(); err != nil {
		return nil, fmt.Errorf("config validation: %w", err)
	}

	return cfg, nil
}

func loadFromFile(cfg *Config, path string) error {
	data, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	warnUnreadKeys(data)
	// Expand ${VAR} and $VAR references from environment variables.
	expanded := os.ExpandEnv(string(data))
	var doc yaml.Node
	if err := yaml.Unmarshal([]byte(expanded), &doc); err != nil {
		return err
	}
	if doc.Kind == 0 {
		// An empty or comment-only file sets nothing.
		return nil
	}
	if err := bareZeroHSTSMaxAge(&doc); err != nil {
		return err
	}
	return doc.Decode(cfg)
}

// bareZeroHSTSMaxAge reads server.security_headers.hsts_max_age: 0 as "0s".
// The decoder takes a duration only as a string such as 8760h, but 0 is the
// documented way to send no Strict-Transport-Security, and refusing it would
// stop the gateway at startup. Any other bare number is refused with the
// fix, since it is unclear whether it meant seconds or something else.
func bareZeroHSTSMaxAge(doc *yaml.Node) error {
	if doc.Kind != yaml.DocumentNode || len(doc.Content) == 0 {
		return nil
	}
	n := doc.Content[0]
	for _, key := range []string{"server", "security_headers", "hsts_max_age"} {
		n = mappingValue(n, key)
		if n == nil {
			return nil
		}
	}
	if n.Kind != yaml.ScalarNode || n.ShortTag() != "!!int" {
		return nil
	}
	var v int64
	if err := n.Decode(&v); err != nil || v != 0 {
		return fmt.Errorf("line %d: server.security_headers.hsts_max_age %s is a bare number; use a duration like 31536000s or 8760h, or 0s to send no Strict-Transport-Security", n.Line, n.Value)
	}
	n.Value, n.Tag = "0s", "!!str"
	return nil
}

// mappingValue returns the value under key in a YAML mapping, or nil when n
// is not a mapping or has no such key.
func mappingValue(n *yaml.Node, key string) *yaml.Node {
	if n == nil || n.Kind != yaml.MappingNode {
		return nil
	}
	for i := 0; i+1 < len(n.Content); i += 2 {
		if n.Content[i].Value == key {
			return n.Content[i+1]
		}
	}
	return nil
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
	if !errors.As(dec.Decode(loadDefaults()), &typeErr) {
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

// envListenerSwitch applies a listener switch (true or false) from the
// environment. Unlike envDuration, a value that is not true or false is kept
// for Validate to refuse, never ignored: ignoring it could leave a listener on
// that the operator meant to turn off.
func (s *ServerConfig) envListenerSwitch(name string, dst *bool) {
	v := os.Getenv(name)
	if v == "" {
		return
	}
	b, err := strconv.ParseBool(strings.TrimSpace(v))
	if err != nil {
		s.envErrors = append(s.envErrors, fmt.Sprintf("%s must be true or false, got %q", name, v))
		return
	}
	*dst = b
}

// envInt is envDuration for a plain integer.
func envInt(name string, dst *int) {
	v := os.Getenv(name)
	if v == "" {
		return
	}
	n, err := strconv.Atoi(v)
	if err != nil {
		slog.Warn("ignoring environment variable: not a whole number",
			"env", name, "value", v)
		return
	}
	*dst = n
}

func loadFromEnv(cfg *Config) {
	envInt("AGENTCC_MAX_IN_FLIGHT", &cfg.Server.MaxInFlight)
	for name, target := range map[string]*bool{"AGENTCC_VIDEO_ENABLED": &cfg.Video.Enabled, "AGENTCC_VIDEO_KILL_SWITCH": &cfg.Video.KillSwitch} {
		if value, ok := os.LookupEnv(name); ok {
			if b, err := strconv.ParseBool(value); err == nil {
				*target = b
			}
		}
	}
	envInt("AGENTCC_PORT", &cfg.Server.Port)
	if v := os.Getenv("AGENTCC_HOST"); v != "" {
		cfg.Server.Host = v
	}
	if v := os.Getenv("AGENTCC_LOG_LEVEL"); v != "" {
		cfg.Logging.Level = v
	}
	if v, ok := os.LookupEnv("AGENTCC_ADMIN_TOKEN"); ok {
		cfg.Admin.Token = v
	}
	if v, ok := os.LookupEnv("AGENTCC_ADMIN_TOKEN_PREVIOUS"); ok {
		cfg.Admin.PreviousToken = v
	}
	if v, ok := os.LookupEnv("AGENTCC_ADMIN_LISTEN_ADDR"); ok {
		cfg.Admin.ListenAddr = strings.TrimSpace(v)
	} else {
		cfg.Admin.ListenAddr = strings.TrimSpace(cfg.Admin.ListenAddr)
	}
	envDuration("AGENTCC_DEFAULT_REQUEST_TIMEOUT", &cfg.Server.DefaultRequestTimeout)
	envDuration("AGENTCC_MAX_REQUEST_TIMEOUT", &cfg.Server.MaxRequestTimeout)
	envDuration("AGENTCC_SHUTDOWN_TIMEOUT", &cfg.Server.ShutdownTimeout)

	// Listeners: plain HTTP on AGENTCC_PORT, HTTPS on AGENTCC_TLS_PORT.
	// A typo in either switch fails startup rather than being ignored: an
	// ignored AGENTCC_TLS_ENABLED=yes would serve plain HTTP only.
	if os.Getenv("AGENTCC_HTTP_ENABLED") != "" {
		httpOn := cfg.Server.HTTPOn()
		cfg.Server.envListenerSwitch("AGENTCC_HTTP_ENABLED", &httpOn)
		cfg.Server.HTTPEnabled = &httpOn
	}
	cfg.Server.envListenerSwitch("AGENTCC_TLS_ENABLED", &cfg.Server.TLS.Enabled)
	envInt("AGENTCC_TLS_PORT", &cfg.Server.TLS.Port)
	if v := os.Getenv("AGENTCC_TLS_CERT_FILE"); v != "" {
		cfg.Server.TLS.CertFile = v
	}
	if v := os.Getenv("AGENTCC_TLS_KEY_FILE"); v != "" {
		cfg.Server.TLS.KeyFile = v
	}
	if v := os.Getenv("AGENTCC_TLS_MIN_VERSION"); v != "" {
		cfg.Server.TLS.MinVersion = v
	}
	envDuration("AGENTCC_TLS_RELOAD_INTERVAL", &cfg.Server.TLS.ReloadInterval)

	// Security response headers. A switch that is not true or false fails
	// startup, as the listener switches do.
	if os.Getenv("AGENTCC_SECURITY_HEADERS_ENABLED") != "" {
		headersOn := cfg.Server.SecurityHeaders.On()
		cfg.Server.envListenerSwitch("AGENTCC_SECURITY_HEADERS_ENABLED", &headersOn)
		cfg.Server.SecurityHeaders.Enabled = &headersOn
	}
	envDuration("AGENTCC_HSTS_MAX_AGE", &cfg.Server.SecurityHeaders.HSTSMaxAge)
	cfg.Server.envListenerSwitch("AGENTCC_HSTS_INCLUDE_SUBDOMAINS", &cfg.Server.SecurityHeaders.HSTSIncludeSubdomains)

	// Control plane env overrides.
	if v := os.Getenv("AGENTCC_CONTROL_PLANE_URL"); v != "" {
		cfg.ControlPlane.URL = v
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
	if v := os.Getenv("AGENTCC_WEBHOOK_SECRET"); v != "" {
		cfg.ControlPlane.WebhookSecret = v
	}
	if v := os.Getenv("AGENTCC_PLATFORM_EVAL_ORIGINS"); v != "" {
		for _, origin := range strings.Split(v, ",") {
			if origin = strings.TrimSpace(origin); origin != "" {
				cfg.OrgProviders.PlatformEvalOrigins = append(cfg.OrgProviders.PlatformEvalOrigins, origin)
			}
		}
	}
	// The API's BASE_URL, which it names in each organization's Future AGI
	// check. Docker installs set it in .env, which their gateway reads too.
	if v := strings.TrimSpace(os.Getenv("BASE_URL")); v != "" {
		cfg.OrgProviders.PlatformEvalOrigins = append(cfg.OrgProviders.PlatformEvalOrigins, v)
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
		} else {
			slog.Warn("ignoring environment variable: not true or false",
				"env", "AGENTCC_AUTH_ENABLED", "value", v)
		}
	}
	if v := os.Getenv("AGENTCC_INTERNAL_API_KEY"); v != "" {
		cfg.Auth.Enabled = true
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
	if v := strings.TrimSpace(os.Getenv("AGENTCC_REDIS_REQUIRE_DURABLE")); v != "" {
		switch strings.ToLower(v) {
		case "1", "true", "yes":
			cfg.Redis.RequireDurable = true
		case "0", "false", "no":
			cfg.Redis.RequireDurable = false
		}
	}
}

// Validate checks that the config is valid.
func (c *Config) Validate() error {
	if c.Server.Port < 1 || c.Server.Port > 65535 {
		return fmt.Errorf("server.port must be between 1 and 65535, got %d", c.Server.Port)
	}
	if err := c.Server.validateListeners(); err != nil {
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
	// A default above the ceiling is a request the gateway would clamp on every
	// call, so it is a configuration mistake rather than something to normalize.
	if c.Server.MaxRequestTimeout > 0 && c.Server.MaxRequestTimeout < c.Server.DefaultRequestTimeout {
		return fmt.Errorf("server.default_request_timeout (%s) is above the ceiling server.max_request_timeout (%s)",
			c.Server.DefaultRequestTimeout, c.Server.MaxRequestTimeout)
	}

	for name, p := range c.Providers {
		if p.BaseURL == "" {
			return fmt.Errorf("provider %q: base_url is required", name)
		}
		if p.APIFormat == "" {
			return fmt.Errorf("provider %q: api_format is required", name)
		}
	}

	if err := c.validateVideo(); err != nil {
		return err
	}

	if err := c.validateLicenseAuth(); err != nil {
		return err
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

// validateListeners refuses a server with no listener, or a TLS listener it
// could not start. The certificate itself is checked when it is loaded.
func (s ServerConfig) validateListeners() error {
	if len(s.envErrors) > 0 {
		return fmt.Errorf("%s", strings.Join(s.envErrors, "; "))
	}
	t := s.TLS
	if !s.HTTPOn() && !t.Enabled {
		return fmt.Errorf("server.http_enabled is false and server.tls.enabled is false: turn on at least one listener")
	}
	if !t.Enabled {
		return nil
	}
	if t.CertFile == "" || t.KeyFile == "" {
		return fmt.Errorf("server.tls.enabled needs server.tls.cert_file and server.tls.key_file (AGENTCC_TLS_CERT_FILE, AGENTCC_TLS_KEY_FILE)")
	}
	if t.Port < 1 || t.Port > 65535 {
		return fmt.Errorf("server.tls.port must be between 1 and 65535, got %d", t.Port)
	}
	if s.HTTPOn() && t.Port == s.Port {
		return fmt.Errorf("server.tls.port %d is also server.port: the HTTP and HTTPS listeners need their own ports", t.Port)
	}
	if _, err := ParseTLSMinVersion(t.MinVersion); err != nil {
		return err
	}
	if t.ReloadInterval <= 0 || t.ReloadInterval > MaxTLSReloadInterval {
		return fmt.Errorf("server.tls.reload_interval must be above 0 and at most %s, got %s", MaxTLSReloadInterval, t.ReloadInterval)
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

// validate refuses a Strict-Transport-Security setting a browser would not
// apply as written. It is checked while the headers are off too, so turning
// them on later cannot surface an old mistake.
func (s SecurityHeadersConfig) validate() error {
	if s.HSTSMaxAge < 0 {
		return fmt.Errorf("server.security_headers.hsts_max_age must be 0 or more, got %s", s.HSTSMaxAge)
	}
	if s.HSTSPreload && (!s.HSTSIncludeSubdomains || s.HSTSMaxAge < MinHSTSPreloadMaxAge) {
		return fmt.Errorf("server.security_headers.hsts_preload needs hsts_include_subdomains and an hsts_max_age of at least %s", MinHSTSPreloadMaxAge)
	}
	return nil
}

// ParseTLSMinVersion returns the crypto/tls version for server.tls.min_version.
func ParseTLSMinVersion(v string) (uint16, error) {
	switch strings.TrimSpace(v) {
	case "", "1.2":
		return tls.VersionTLS12, nil
	case "1.3":
		return tls.VersionTLS13, nil
	}
	return 0, fmt.Errorf("server.tls.min_version must be \"1.2\" or \"1.3\", got %q", v)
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
	path = trimDefaultPrefix(path)
	if prefix == "" {
		return base + path
	}
	if strings.HasSuffix(base, prefix) {
		return base + path
	}
	return base + prefix + path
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
