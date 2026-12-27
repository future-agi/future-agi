package providers

import (
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/url"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/providers/systemone"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// OrgProviderCache caches per-org provider instances built from the provider
// configs orgs push through the control plane.
//
// An org that states its own base_url gets a provider built from its config
// alone. One that does not inherits the upstream (base_url, api_format,
// headers) of the config.yaml entry with the same provider ID, but never that
// entry's credentials: an org's requests authenticate as the org.
//
// Thread-safe: protects the cache with a RWMutex.
type OrgProviderCache struct {
	mu           sync.RWMutex
	providers    map[string]Provider              // key: "orgID:providerID"
	fingerprints map[string][32]byte              // key: "orgID:providerID" -> credential digest
	baseCfgs     map[string]config.ProviderConfig // providerID → base config

	// allowPrivateBaseURLs lets an org base_url point at private and LAN
	// addresses; see validateBaseURL.
	allowPrivateBaseURLs bool

	// queueTimeout is provider_defaults.queue_timeout, the queue wait of an
	// instance whose config leaves its own unset.
	queueTimeout time.Duration
}

// NewOrgProviderCache creates a cache pre-loaded with base provider configs.
// allowPrivateBaseURLs lets org base URLs point at private and LAN addresses.
func NewOrgProviderCache(baseCfgs map[string]config.ProviderConfig, allowPrivateBaseURLs bool) *OrgProviderCache {
	return &OrgProviderCache{
		providers:            make(map[string]Provider),
		fingerprints:         make(map[string][32]byte),
		baseCfgs:             baseCfgs,
		allowPrivateBaseURLs: allowPrivateBaseURLs && !config.IsCloudDeployment(),
	}
}

// credentialDigest hashes the credential fields that identify a cached org
// provider instance so any key rotation automatically evicts a stale instance.
func credentialDigest(apiKey string, tenantCfg *tenant.ProviderConfig) [32]byte {
	h := sha256.New()
	write := func(s string) {
		var lenBuf [8]byte
		n := uint64(len(s))
		for i := range lenBuf {
			lenBuf[i] = byte(n >> (8 * i))
		}
		h.Write(lenBuf[:])
		h.Write([]byte(s))
	}
	write(apiKey)
	if tenantCfg != nil {
		write(tenantCfg.APIKey)
		write(tenantCfg.BaseURL)
		write(tenantCfg.AWSAccessKeyID)
		write(tenantCfg.AWSSecretAccessKey)
		write(tenantCfg.AWSRegion)
		write(tenantCfg.AWSSessionToken)
		write(tenantCfg.ServiceAccountJSON)
		if tenantCfg.OAuthBearer {
			write("oauth_bearer:1")
		} else {
			write("oauth_bearer:0")
		}
		headerKeys := make([]string, 0, len(tenantCfg.Headers))
		for k := range tenantCfg.Headers {
			headerKeys = append(headerKeys, k)
		}
		sort.Strings(headerKeys)
		write(strconv.Itoa(len(headerKeys)))
		for _, k := range headerKeys {
			write(k)
			write(tenantCfg.Headers[k])
		}
	}
	var sum [32]byte
	h.Sum(sum[:0])
	return sum
}

// SetDefaultQueueTimeout sets the queue wait (provider_defaults.queue_timeout)
// of the instances built from now on whose config leaves queue_timeout unset.
func (c *OrgProviderCache) SetDefaultQueueTimeout(d time.Duration) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.queueTimeout = d
}

// Get returns a cached provider for the org+provider combo, or nil if not cached.
func (c *OrgProviderCache) Get(orgID, providerID string) Provider {
	c.mu.RLock()
	defer c.mu.RUnlock()
	return c.providers[orgID+":"+providerID]
}

// GetOrCreate returns an existing cached provider or creates a new one
// with the given API key.  Returns the provider and any creation error.
func (c *OrgProviderCache) GetOrCreate(orgID, providerID, apiKey string) (Provider, error) {
	return c.GetOrCreateWithTenantConfig(orgID, providerID, apiKey, nil)
}

// GetOrCreateWithTenantConfig is like GetOrCreate but accepts the org's
// tenant.ProviderConfig. The provider is built from that config alone when it
// states a base_url or service account, or when config.yaml has no entry for
// providerID (managed mode); otherwise it is layered onto that entry.
func (c *OrgProviderCache) GetOrCreateWithTenantConfig(orgID, providerID, apiKey string, tenantCfg *tenant.ProviderConfig, dryRun ...bool) (Provider, error) {
	key := orgID + ":" + providerID
	digest := credentialDigest(apiKey, tenantCfg)

	// Fast path: already cached with matching credentials.
	c.mu.RLock()
	if p, ok := c.providers[key]; ok {
		if fp, hasFP := c.fingerprints[key]; hasFP && fp == digest {
			c.mu.RUnlock()
			return p, nil
		}
	}
	c.mu.RUnlock()

	// Slow path: create new provider instance (evicting any stale credentials).
	c.mu.Lock()
	defer c.mu.Unlock()

	// Double-check under write lock.
	if p, ok := c.providers[key]; ok {
		if fp, hasFP := c.fingerprints[key]; hasFP && fp == digest {
			return p, nil
		}
		p.Close()
		delete(c.providers, key)
		delete(c.fingerprints, key)
	}

	baseCfg, ok := c.baseConfig(providerID, tenantCfg)
	if !ok {
		return nil, fmt.Errorf("no base config for provider %q", providerID)
	}
	if tenantCfg != nil {
		// Validate base URL to prevent SSRF via tenant-supplied config.
		if err := validateBaseURL(tenantCfg.BaseURL, c.allowPrivateBaseURLs); err != nil {
			return nil, fmt.Errorf("org %s provider %s: %w", orgID, providerID, err)
		}
	}

	orgCfg := resolveOrgConfig(baseCfg, apiKey, tenantCfg)
	if orgCfg.BaseURL == "" && !hasDefaultUpstream(providerID, orgCfg) {
		return nil, &ConfigurationError{
			ProviderID: providerID,
			Problem:    "base_url is required because no upstream endpoint is configured for this provider",
		}
	}
	if len(dryRun) > 0 && dryRun[0] {
		// Cold policy inspection must not call an adapter constructor: even
		// an unused, uncached adapter registers live concurrency state.
		// Warm probes returned the existing instance read-only above.
		p, err := inspectOrgProvider(orgInstanceID(providerID, orgID), orgCfg)
		if err != nil {
			return nil, fmt.Errorf("creating org provider %s/%s: %w", orgID, providerID, err)
		}
		return p, nil
	}
	// After the org's own values, which win, as the config.yaml entry's do.
	applyConcurrencyDefaults(&orgCfg, c.queueTimeout)
	if tenantCfg != nil && tenantCfg.BaseURL != "" {
		if IsSystemOneFormat(orgCfg.APIFormat) {
			// Decision calls go through the operator's proxy, whose dial sees
			// only the proxy's address, so the org's host is checked when the
			// transport picks the proxy (see netguard.Proxied).
			orgCfg.DialContext, orgCfg.Proxy = netguard.Proxied(net.Dialer{}, c.allowPrivateBaseURLs, decisionProxy)
		} else {
			orgCfg.DialContext = orgDialContext(c.allowPrivateBaseURLs)
			if orgCfg.APIFormat == "openai" {
				orgCfg.DecisionDialContext, orgCfg.DecisionProxy = netguard.Proxied(net.Dialer{}, c.allowPrivateBaseURLs, decisionProxy)
			}
		}
	}

	p, err := createProvider(orgInstanceID(providerID, orgID), orgCfg)
	if err != nil {
		return nil, fmt.Errorf("creating org provider %s/%s: %w", orgID, providerID, err)
	}

	if c.fingerprints == nil {
		c.fingerprints = make(map[string][32]byte)
	}
	c.providers[key] = p
	c.fingerprints[key] = digest
	slog.Info("created per-org provider",
		"org_id", orgID,
		"provider", providerID,
		"base_url", models.RedactCredentials(orgCfg.BaseURL),
		"api_format", orgCfg.APIFormat,
	)

	return p, nil
}

// CreateTransientWithKey constructs a one-shot provider instance for a single
// request using apiKey layered over tenantCfg (when present) or the base config
// for providerID. The instance is never inserted into the cache so per-request
// credentials cannot evict an org's stored provider or leak across requests;
// callers must Close the returned provider when the request ends.
func (c *OrgProviderCache) CreateTransientWithKey(orgID, providerID, apiKey string, tenantCfg *tenant.ProviderConfig) (Provider, error) {
	if strings.TrimSpace(apiKey) == "" {
		return nil, fmt.Errorf("provider key is required for transient provider %q", providerID)
	}
	baseCfg, ok := c.baseConfig(providerID, tenantCfg)
	if !ok {
		fallbackURL, fallbackFormat, hasFallback := defaultProviderEndpoint(providerID)
		if !hasFallback {
			return nil, fmt.Errorf("no base config for provider %q", providerID)
		}
		baseCfg = config.ProviderConfig{
			BaseURL:        fallbackURL,
			APIFormat:      fallbackFormat,
			DefaultTimeout: 60 * time.Second,
		}
	}
	if tenantCfg != nil && tenantCfg.BaseURL != "" {
		if err := validateBaseURL(tenantCfg.BaseURL, c.allowPrivateBaseURLs); err != nil {
			return nil, fmt.Errorf("org %s provider %s: %w", orgID, providerID, err)
		}
	}
	orgCfg := resolveOrgConfig(baseCfg, apiKey, tenantCfg)
	if orgCfg.BaseURL == "" && !hasDefaultUpstream(providerID, orgCfg) {
		return nil, &ConfigurationError{
			ProviderID: providerID,
			Problem:    "base_url is required because no upstream endpoint is configured for this provider",
		}
	}
	c.mu.RLock()
	qt := c.queueTimeout
	c.mu.RUnlock()
	applyConcurrencyDefaults(&orgCfg, qt)
	if tenantCfg != nil && tenantCfg.BaseURL != "" {
		if IsSystemOneFormat(orgCfg.APIFormat) {
			orgCfg.DialContext, orgCfg.Proxy = netguard.Proxied(net.Dialer{}, c.allowPrivateBaseURLs, decisionProxy)
		} else {
			orgCfg.DialContext = orgDialContext(c.allowPrivateBaseURLs)
			if orgCfg.APIFormat == "openai" {
				orgCfg.DecisionDialContext, orgCfg.DecisionProxy = netguard.Proxied(net.Dialer{}, c.allowPrivateBaseURLs, decisionProxy)
			}
		}
	}
	p, err := createProvider(orgInstanceID(providerID, orgID), orgCfg)
	if err != nil {
		return nil, fmt.Errorf("creating transient org provider %s/%s: %w", orgID, providerID, err)
	}
	return p, nil
}

// defaultProviderEndpoint returns the standard upstream endpoint and wire
// format for well-known providers when config.yaml has no entry for providerID.
func defaultProviderEndpoint(providerID string) (baseURL, apiFormat string, ok bool) {
	switch strings.ToLower(strings.TrimSpace(providerID)) {
	case "openai":
		return "https://api.openai.com/v1", "openai", true
	case "anthropic":
		return "https://api.anthropic.com", "anthropic", true
	case "gemini", "google":
		return "https://generativelanguage.googleapis.com", "gemini", true
	case "groq":
		return "https://api.groq.com/openai/v1", "openai", true
	case "mistral":
		return "https://api.mistral.ai/v1", "openai", true
	case "openrouter":
		return "https://openrouter.ai/api/v1", "openai", true
	case "xai":
		return "https://api.x.ai/v1", "openai", true
	case "deepseek":
		return "https://api.deepseek.com/v1", "openai", true
	case "together", "together_ai":
		return "https://api.together.xyz/v1", "openai", true
	case "fireworks", "fireworks_ai":
		return "https://api.fireworks.ai/inference/v1", "openai", true
	case "perplexity":
		return "https://api.perplexity.ai", "openai", true
	case "cohere":
		return "https://api.cohere.com/compatibility/v1", "openai", true
	case "github-models":
		return "https://models.inference.ai.azure.com", "openai", true
	case "kimi", "moonshot":
		return "https://api.moonshot.ai/v1", "openai", true
	case "qwen", "dashscope":
		return "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "openai", true
	case "meta", "llama":
		return "https://api.llama.com/v1", "openai", true
	case "devin":
		return "https://api.devin.ai/v1", "openai", true
	default:
		return "", "", false
	}
}

// DeprecationHost is a provider's host in the model shutdown calendar: for one in
// OpenAI's format at OpenAI's own API or at OpenRouter, that address
// (modeldb.OpenAIAPI, modeldb.OpenRouterAPI), otherwise its type
// (modeldb.DeprecationHost). A well-known provider without a base URL runs at its
// standard address.
func DeprecationHost(providerID, apiFormat, baseURL string) string {
	host := modeldb.DeprecationHost(apiFormat, baseURL)
	if host != "openai" {
		return host
	}
	if baseURL == "" {
		baseURL, _, _ = defaultProviderEndpoint(providerID)
	}
	u, err := url.Parse(strings.TrimSpace(baseURL))
	switch {
	case err != nil:
	case openai.IsOfficialHost(u.Hostname()):
		return modeldb.OpenAIAPI
	case strings.EqualFold(u.Hostname(), modeldb.OpenRouterAPI):
		return modeldb.OpenRouterAPI
	}
	return host
}

// orgInstanceID is the ID of the instance GetOrCreateWithTenantConfig builds
// from an org's own config for providerID. The gateway's own instances (the
// registry's) carry the provider ID alone.
func orgInstanceID(providerID, orgID string) string {
	return providerID + "_org_" + orgID
}

// IsOrgInstance reports whether p is an instance built from orgID's own
// provider config, and so calls its upstream with the org's credentials
// rather than the gateway's.
func IsOrgInstance(p Provider, orgID string) bool {
	if p == nil || orgID == "" {
		return false
	}
	// orgInstanceID's suffix, matched without building it: this runs on
	// every upstream attempt.
	id := p.ID()
	return strings.HasSuffix(id, orgID) && strings.HasSuffix(id[:len(id)-len(orgID)], "_org_")
}

// baseConfig returns the config an org provider is layered onto: the org's own
// upstream when it names one (or a service account), or when config.yaml has
// no entry for providerID; otherwise that entry. An org that names its own
// upstream must get exactly that upstream. Layering it onto a config.yaml
// entry that shares the provider ID would send the org's key to the
// operator's base_url instead.
func (c *OrgProviderCache) baseConfig(providerID string, tenantCfg *tenant.ProviderConfig) (config.ProviderConfig, bool) {
	baseCfg, ok := c.baseCfgs[providerID]
	if tenantCfg == nil || (ok && tenantCfg.BaseURL == "" && tenantCfg.ServiceAccountJSON == "") {
		return baseCfg, ok
	}
	// Managed mode: the org's upstream, with defaults for what it leaves
	// unset. resolveOrgConfig applies the rest of the org's config, and
	// applyConcurrencyDefaults the registry's concurrency defaults.
	baseURL := tenantCfg.BaseURL
	apiFormat := tenantCfg.APIFormat
	if !ok && baseURL == "" && tenantCfg.ServiceAccountJSON == "" {
		if fallbackURL, fallbackFormat, hasFallback := defaultProviderEndpoint(providerID); hasFallback {
			if apiFormat == "" || apiFormat == fallbackFormat || (fallbackFormat == "gemini" && apiFormat == "google") {
				baseURL = fallbackURL
			}
			if apiFormat == "" {
				apiFormat = fallbackFormat
			}
		}
	}
	apiFormat = EffectiveAPIFormat(providerID, apiFormat, baseURL)
	defaultTimeout := 60 * time.Second
	if ok && baseCfg.DefaultTimeout > 0 {
		defaultTimeout = baseCfg.DefaultTimeout
	}
	return config.ProviderConfig{
		BaseURL:        baseURL,
		APIFormat:      apiFormat,
		DefaultTimeout: defaultTimeout,
		// The operator's switch for this provider ID holds for every org's
		// instance of it. It only ever makes the gateway trust less.
		IgnoreProviderCost: ok && baseCfg.IgnoreProviderCost,
	}, true
}

// BaseDefaultTimeout returns the operator's configured default_timeout for
// providerID from config.yaml, or 0 when absent or unset.
func (c *OrgProviderCache) BaseDefaultTimeout(providerID string) time.Duration {
	if c == nil {
		return 0
	}
	if cfg, ok := c.baseCfgs[providerID]; ok && cfg.DefaultTimeout > 0 {
		return cfg.DefaultTimeout
	}
	return 0
}

// PriceTableName returns the PriceTableName of the provider
// GetOrCreateWithTenantConfig would build for the org, without building it,
// so the answer is the same before and after the org's first request. Only
// Gemini states a name; "" for every other format, and when nothing would be
// built.
func (c *OrgProviderCache) PriceTableName(providerID string, tenantCfg *tenant.ProviderConfig) string {
	format, ok := c.APIFormat(providerID, tenantCfg)
	if !ok {
		return ""
	}
	switch format {
	case "gemini", "google":
		base, _ := c.baseConfig(providerID, tenantCfg)
		return gemini.PriceTableNameFor(base.BaseURL)
	}
	return ""
}

// ConfiguredAPIFormat returns the api_format GetOrCreateWithTenantConfig would
// use for providerID and tenantCfg, without validating base_url or running DNS.
// Empty when there is no base config to build from.
func (c *OrgProviderCache) ConfiguredAPIFormat(providerID string, tenantCfg *tenant.ProviderConfig) string {
	baseCfg, ok := c.baseConfig(providerID, tenantCfg)
	if !ok {
		return ""
	}
	return baseCfg.APIFormat
}

// APIFormat returns the api_format GetOrCreateWithTenantConfig would build the
// org's provider with, without building it: no DNS lookup, no transport.
// False when there is nothing to build it from, or when the build is refused
// for what the config alone shows: a base_url refused without resolving its
// host, a config that leaves the upstream's base_url empty, or a System One
// provider with no endpoint. A host that resolves only to refused addresses
// is refused when the provider is built.
func (c *OrgProviderCache) APIFormat(providerID string, tenantCfg *tenant.ProviderConfig) (string, bool) {
	baseCfg, ok := c.baseConfig(providerID, tenantCfg)
	if !ok {
		return "", false
	}
	if tenantCfg != nil && checkBaseURL(tenantCfg.BaseURL, c.allowPrivateBaseURLs, false) != nil {
		return "", false
	}
	orgCfg := resolveOrgConfig(baseCfg, "", tenantCfg)
	if IsSystemOneFormat(baseCfg.APIFormat) && systemone.Check(providerID, orgCfg) != nil {
		return "", false
	}
	if orgCfg.BaseURL == "" && !hasDefaultUpstream(providerID, orgCfg) {
		return "", false // GetOrCreateWithTenantConfig's ConfigurationError
	}
	return baseCfg.APIFormat, true
}

// hasDefaultUpstream reports whether cfg, which may name no base_url, still
// names an upstream endpoint: a System One vendor's own default
// (systemone.Check), as TypeSafe and Perplexity Decider have. Any other
// provider with no base_url has no endpoint (ConfigurationError).
func hasDefaultUpstream(providerID string, cfg config.ProviderConfig) bool {
	if cfg.APIFormat == "deepgram" || cfg.APIFormat == "cartesia" {
		return true
	}
	return IsSystemOneFormat(cfg.APIFormat) && systemone.Check(providerID, cfg) == nil
}

// resolveOrgConfig clones a base provider config for one org. The upstream it
// names (base_url, api_format, headers, TLS) stays; everything the org states
// about itself wins over the rest, including a path prefix stated as empty.
// None of the operator's credentials carry over: the org authenticates with
// its own or not at all.
func resolveOrgConfig(baseCfg config.ProviderConfig, apiKey string, tenantCfg *tenant.ProviderConfig) config.ProviderConfig {
	orgCfg := baseCfg
	orgCfg.APIKey = apiKey
	orgCfg.AWSAccessKeyID = ""
	orgCfg.AWSSecretAccessKey = ""
	orgCfg.AllowAmbientGoogleAuth = false
	orgCfg.AWSSessionToken = ""
	orgCfg.CredentialsFile = ""
	orgCfg.ServiceAccountJSON = ""
	orgCfg.OAuthBearer = false
	if tenantCfg == nil {
		return orgCfg
	}

	orgCfg.OAuthBearer = tenantCfg.OAuthBearer
	if len(tenantCfg.Headers) > 0 {
		merged := make(map[string]string, len(baseCfg.Headers)+len(tenantCfg.Headers))
		for k, v := range baseCfg.Headers {
			overridden := false
			for tk := range tenantCfg.Headers {
				if strings.EqualFold(k, tk) {
					overridden = true
					break
				}
			}
			if !overridden {
				merged[k] = v
			}
		}
		for k, v := range tenantCfg.Headers {
			merged[k] = v
		}
		orgCfg.Headers = merged
	}
	orgCfg.AWSAccessKeyID = tenantCfg.AWSAccessKeyID
	orgCfg.AWSSecretAccessKey = tenantCfg.AWSSecretAccessKey
	orgCfg.AWSSessionToken = tenantCfg.AWSSessionToken
	orgCfg.ServiceAccountJSON = tenantCfg.ServiceAccountJSON
	if tenantCfg.AWSRegion != "" {
		orgCfg.AWSRegion = tenantCfg.AWSRegion
	}
	if tenantCfg.APIPathPrefix != nil {
		orgCfg.APIPathPrefix = tenantCfg.APIPathPrefix
	}
	if tenantCfg.PassUnknownOptions != nil {
		orgCfg.PassUnknownOptions = *tenantCfg.PassUnknownOptions
	}
	if len(tenantCfg.Models) > 0 {
		orgCfg.Models = tenantCfg.Models
	}
	if tenantCfg.Timeout > 0 {
		orgCfg.DefaultTimeout = time.Duration(tenantCfg.Timeout) * time.Second
	}
	if tenantCfg.MaxConcurrent > 0 {
		orgCfg.MaxConcurrent = tenantCfg.MaxConcurrent
	}
	if tenantCfg.ConnPoolSize > 0 {
		orgCfg.ConnPoolSize = tenantCfg.ConnPoolSize
	}
	return orgCfg
}

// BaseURLRejection says why validateBaseURL refused an org base_url.
type BaseURLRejection int

const (
	// BaseURLInvalid: not an http(s) URL with a host.
	BaseURLInvalid BaseURLRejection = iota
	// BaseURLUnresolvable: the host does not resolve.
	BaseURLUnresolvable
	// BaseURLPrivate: a private or LAN address. The operator can allow these.
	BaseURLPrivate
	// BaseURLLoopback: the gateway's own host. Never allowed.
	BaseURLLoopback
	// BaseURLForbidden: link-local, cloud metadata, multicast or unspecified.
	// Never allowed.
	BaseURLForbidden
)

// BaseURLError reports an org base_url the gateway refuses to call.
type BaseURLError struct {
	BaseURL string
	Host    string
	IP      net.IP // the offending address; nil when rejected before resolving
	Reason  BaseURLRejection
	Err     error // the parse or lookup failure, if any
}

func (e *BaseURLError) Error() string {
	if e.Reason == BaseURLInvalid {
		var parseErr *url.Error
		if errors.As(e.Err, &parseErr) {
			var escapeErr url.EscapeError
			if errors.As(parseErr.Err, &escapeErr) {
				return "invalid base_url (value not shown): invalid URL escape"
			}
			return "invalid base_url (value not shown): it does not parse as a URL"
		}
		if !strings.Contains(e.BaseURL, "://") && strings.ContainsAny(e.BaseURL, "@?") {
			return fmt.Sprintf("invalid base_url (value not shown): %v", e.Err)
		}
	}
	return models.RedactCredentials(e.message())
}

func (e *BaseURLError) message() string {
	switch e.Reason {
	case BaseURLUnresolvable:
		return fmt.Sprintf("cannot resolve base_url host %q: %v", e.Host, e.Err)
	case BaseURLPrivate:
		return fmt.Sprintf("base_url host %q resolves to private address %s: %s (set %s=true to allow private/LAN provider URLs)",
			e.Host, e.IP, e.BaseURL, config.EnvAllowPrivateProviderURLs)
	case BaseURLLoopback:
		return fmt.Sprintf("base_url host %q resolves to loopback address %s, which is never allowed: %s", e.Host, e.IP, e.BaseURL)
	case BaseURLForbidden:
		if e.IP == nil {
			return fmt.Sprintf("base_url host %q is a cloud metadata endpoint, which is never allowed: %s", e.Host, e.BaseURL)
		}
		return fmt.Sprintf("base_url host %q resolves to link-local, metadata, multicast or unspecified address %s, which is never allowed: %s",
			e.Host, e.IP, e.BaseURL)
	default:
		return fmt.Sprintf("invalid base_url %q: %v", e.BaseURL, e.Err)
	}
}

func (e *BaseURLError) Unwrap() error { return e.Err }

// PublicMessage explains the refusal to an API caller. It leaves out the
// resolved address, which would map the operator's internal DNS for them.
func (e *BaseURLError) PublicMessage() string {
	switch e.Reason {
	case BaseURLUnresolvable:
		return fmt.Sprintf("its base_url host %q does not resolve from the gateway", e.Host)
	case BaseURLPrivate:
		return "its base_url points to a private network address, which this gateway refuses by default. " +
			"A self-hosted deployment can allow private/LAN provider URLs by setting " +
			config.EnvAllowPrivateProviderURLs + "=true on the gateway and the backend"
	case BaseURLLoopback:
		return "its base_url points to a loopback address, which is never allowed: from the gateway that is the gateway itself. " +
			"Use the model server's host or service name (host.docker.internal for a server on the Docker host)"
	case BaseURLForbidden:
		return "its base_url points to a link-local or cloud metadata address, which is never allowed"
	default:
		return "its base_url is not a valid http(s) URL"
	}
}

var (
	// lookupIP resolves a base_url host; a variable so tests can stub DNS.
	lookupIP = net.LookupIP

	// orgDialContext opens the connections of an org provider that names its
	// own base_url, other than a decision provider; a variable so tests can
	// reach a test server on loopback.
	orgDialContext = func(allowPrivate bool) func(ctx context.Context, network, addr string) (net.Conn, error) {
		return netguard.DialContext(net.Dialer{}, allowPrivate)
	}

	baseURLRejections = map[netguard.Class]BaseURLRejection{
		netguard.Private:   BaseURLPrivate,
		netguard.Loopback:  BaseURLLoopback,
		netguard.Forbidden: BaseURLForbidden,
	}
)

// SetLookupIPForTest overrides the DNS lookup function used by base_url
// validation during tests and returns a cleanup function restoring the prior
// function.
func SetLookupIPForTest(fn func(string) ([]net.IP, error)) func() {
	prev := lookupIP
	if fn == nil {
		lookupIP = net.LookupIP
	} else {
		lookupIP = fn
	}
	return func() {
		lookupIP = prev
	}
}

// validateBaseURL checks an org-supplied base URL before the org's key is
// sent there, to refuse it early with the reason. Every address the host
// resolves to must pass netguard: private and LAN addresses only when
// allowPrivate is set; loopback, link-local, cloud metadata, multicast and
// unspecified addresses never. The provider's dialer checks again on every
// connection. Returns a *BaseURLError.
func validateBaseURL(baseURL string, allowPrivate bool) error {
	return checkBaseURL(baseURL, allowPrivate, true)
}

// checkBaseURL is validateBaseURL. With resolve false a host name that names
// no cloud metadata service passes unresolved, so only what the URL itself
// shows is refused.
func checkBaseURL(baseURL string, allowPrivate, resolve bool) error {
	if baseURL == "" {
		return nil
	}
	parsed, err := url.Parse(baseURL)
	if err != nil {
		return &BaseURLError{BaseURL: baseURL, Reason: BaseURLInvalid, Err: err}
	}
	if parsed.Scheme != "http" && parsed.Scheme != "https" {
		return &BaseURLError{BaseURL: baseURL, Reason: BaseURLInvalid, Err: fmt.Errorf("scheme must be http or https")}
	}
	host := strings.TrimSuffix(strings.ToLower(parsed.Hostname()), ".")
	if host == "" {
		return &BaseURLError{BaseURL: baseURL, Reason: BaseURLInvalid, Err: fmt.Errorf("no hostname")}
	}
	if netguard.IsMetadataHost(host) || (config.IsCloudDeployment() &&
		(host == "host.docker.internal" || host == "localhost" || strings.HasSuffix(host, ".localhost"))) {
		return &BaseURLError{BaseURL: baseURL, Host: host, Reason: BaseURLForbidden}
	}

	literal := host
	if i := strings.IndexByte(literal, '%'); i >= 0 {
		literal = literal[:i] // IPv6 zone, as netguard strips it
	}
	ips := []net.IP{net.ParseIP(literal)}
	if ips[0] == nil {
		if !resolve {
			return nil
		}
		ips, err = lookupIP(host)
		if err == nil && len(ips) == 0 {
			err = fmt.Errorf("no addresses")
		}
		if err != nil {
			return &BaseURLError{BaseURL: baseURL, Host: host, Reason: BaseURLUnresolvable, Err: err}
		}
	}
	for _, ip := range ips {
		if class := netguard.Classify(ip); !class.Allowed(allowPrivate) {
			return &BaseURLError{BaseURL: baseURL, Host: host, IP: ip, Reason: baseURLRejections[class]}
		}
	}
	return nil
}

// isCohereCompatURL reports whether baseURL targets Cohere's OpenAI
// compatibility API path (/compatibility/v1).
func isCohereCompatURL(baseURL string) bool {
	raw := strings.TrimSpace(baseURL)
	if raw == "" {
		return false
	}
	u, err := url.Parse(raw)
	if err != nil {
		return false
	}
	path := strings.TrimRight(strings.ToLower(u.Path), "/")
	return path == "/compatibility/v1" || strings.HasSuffix(path, "/compatibility/v1")
}

// EffectiveAPIFormat returns the wire API format for a provider config.
// When apiFormat is blank it infers the format from providerID and baseURL.
// Cohere's /compatibility/v1 endpoint speaks OpenAI wire format, so both a
// blank format and a mismatched "cohere" format on a /compatibility/v1 URL
// resolve to "openai".
func EffectiveAPIFormat(providerID, apiFormat, baseURL string) string {
	format := strings.TrimSpace(apiFormat)
	if format == "" {
		if isCohereCompatURL(baseURL) {
			return "openai"
		}
		return inferAPIFormat(providerID)
	}
	if strings.EqualFold(format, "cohere") && isCohereCompatURL(baseURL) {
		return "openai"
	}
	return format
}

// inferAPIFormat guesses the API format from the provider name.
func inferAPIFormat(providerID string) string {
	switch providerID {
	case "anthropic":
		return "anthropic"
	case "google", "gemini":
		return "gemini"
	case "cohere":
		return "cohere"
	case "deepgram":
		return "deepgram"
	case "cartesia":
		return "cartesia"
	case apiFormatTypeSafe:
		return APIFormatSystemOne
	default:
		return "openai"
	}
}

// Evict removes all cached providers for an org (called when org config changes).
func (c *OrgProviderCache) Evict(orgID string) {
	c.mu.Lock()
	defer c.mu.Unlock()

	for key, p := range c.providers {
		// Keys are formatted as "orgID:providerID".
		if len(key) > len(orgID) && key[:len(orgID)+1] == orgID+":" {
			p.Close()
			delete(c.providers, key)
			delete(c.fingerprints, key)
		}
	}
}

// EvictAll removes all cached providers (called on config reload).
func (c *OrgProviderCache) EvictAll() {
	c.mu.Lock()
	defer c.mu.Unlock()

	for key, p := range c.providers {
		p.Close()
		delete(c.providers, key)
		delete(c.fingerprints, key)
	}
}

// Count returns the number of cached provider instances.
func (c *OrgProviderCache) Count() int {
	c.mu.RLock()
	defer c.mu.RUnlock()
	return len(c.providers)
}
