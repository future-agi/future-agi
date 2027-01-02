package config

import (
	"errors"
	"os"
	"reflect"
	"strings"
)

// An unappliedSetting is one the gateway reads from its config and nothing in
// this build acts on.
type unappliedSetting struct {
	key  string
	set  func(c *Config) bool
	note string
}

// refusedSettings leave a part that is turned on without what it signs in
// with. A gateway with one set did not start in v1.68 either.
var refusedSettings = []unappliedSetting{
	{"cache.azure_blob.sas_token without a connection string", func(c *Config) bool {
		b := c.Cache.AzureBlob
		return c.Cache.Enabled && c.Cache.Backend == "azure-blob" && b.SASToken != "" && b.ConnectionString == "" &&
			os.Getenv("AZURE_STORAGE_CONNECTION_STRING") == ""
	}, "the cache signs in with cache.azure_blob.connection_string only"},
}

// limitSet reports whether a limit was set: 0 is no limit.
func limitSet(v, def int) bool { return v > 0 && v != def }

// ignoredSettings change nothing in this build. The gateway starts and names
// each in one warning (UnappliedSettings), with the setting that works where
// there is one.
var ignoredSettings = []unappliedSetting{
	{"security.admin_listen_addr", func(c *Config) bool { return c.Security.AdminListenAddr != "" },
		"the admin routes do not move; set admin.listen_addr, which moves them"},
	{"security.trusted_hosts", func(c *Config) bool { return len(c.Security.TrustedHosts) > 0 },
		"the Host of a request is not checked; check it in the proxy in front of the gateway"},
	{"logging.request_logging.exclude_paths", func(c *Config) bool {
		return c.Logging.RequestLogging.Enabled && len(c.Logging.RequestLogging.ExcludePaths) > 0
	}, "the requests on these paths are logged too; logging.request_logging.enabled turns the log off, and privacy.default_content_mode says what it keeps"},
	{"mcp.responses_passthrough.byok: deny", func(c *Config) bool { return c.MCP.ResponsesPassthrough.BYOK == "deny" },
		"no request is refused by it"},
	{"runtime_tokens.enabled", func(c *Config) bool { return c.RuntimeTokens.Enabled },
		"no runtime token is accepted; a caller needs a virtual key"},
	{"security.scrub_response_headers", changed(func(c *Config) any { return c.Security.ScrubResponseHeaders }), "nothing is scrubbed, on or off"},
	{"security.request_shield", changed(func(c *Config) any { return c.Security.RequestShield }), "there is no request shield, on or off"},
	{"runs.envelopes", func(c *Config) bool {
		e, def := c.Runs.Envelopes, loadDefaults().Runs.Envelopes
		return limitSet(e.MaxTreeDepth, def.MaxTreeDepth) || limitSet(e.LoopWindow, def.LoopWindow) ||
			limitSet(e.LoopThreshold, def.LoopThreshold) || limitSet(e.FanoutWindowS, def.FanoutWindowS)
	}, "no run is stopped by them; an organization's routing.agents.envelopes.defaults.max_calls limits the calls of its runs"},
	{"identity.chain_max_hops", func(c *Config) bool {
		return limitSet(c.Identity.ChainMaxHops, loadDefaults().Identity.ChainMaxHops)
	}, "no request is refused for the length of its chain; mcp.max_agent_depth limits nested agent calls over MCP"},
	{"mcp.responses_passthrough.managed", changed(func(c *Config) any { return c.MCP.ResponsesPassthrough.Managed }),
		"nothing is allowed or denied by it"},
	{"generations.ttl", changed(func(c *Config) any { return c.Generations.TTL }), "no generation record is kept"},
	{"identity.grant_cache_ttl", changed(func(c *Config) any { return c.Identity.GrantCacheTTL }), "no grant is cached"},
	{"responses.hollow", changed(func(c *Config) any { return c.Responses.Hollow }), "an empty answer is passed on as it is"},
	{"telemetry.overhead_header", changed(func(c *Config) any { return c.Telemetry.OverheadHeader }), "no such header is sent, on or off"},
	{"otel.propagate_for_agents", changed(func(c *Config) any { return c.OTel.PropagateForAgents }), "agent calls carry no trace context, on or off"},
	{"cache.azure_blob.sas_token", func(c *Config) bool { return c.Cache.AzureBlob.SASToken != "" }, "cache.azure_blob.connection_string is used"},
	{"cache.semantic.threshold", changed(func(c *Config) any { return c.Cache.Semantic.Threshold }), "only a prompt with the same words in the same order is answered from the cache; a similar one is sent to the provider and charged"},
	{"mcp.approvals.default_ttl", changed(func(c *Config) any { return c.MCP.Approvals.DefaultTTL }), "each approval rule sets its own ttl_seconds"},
	{"mcp.callback_max_calls", changed(func(c *Config) any { return c.MCP.CallbackMaxCalls }), "no callback token is issued"},
	{"mcp.oauth.callback_issuer", func(c *Config) bool { return c.MCP.OAuth.CallbackIssuer != "" }, "no callback token is issued"},
	{"mcp.oauth.callback_signing_key", func(c *Config) bool { return c.MCP.OAuth.CallbackSigningKey != "" }, "no callback token is issued"},
	{"mcp.oauth_adapters", changed(func(c *Config) any { return c.MCP.OAuthAdapters }), "when a user's token is refreshed is fixed"},
	{"mcp.metrics.tool_labels", func(c *Config) bool { return c.MCP.Metrics.ToolLabels }, "metrics carry no tool label"},
	{"mcp.shaping", changed(func(c *Config) any { return c.MCP.Shaping }), "a tool result is not shortened; mcp.max_result_bytes limits its size"},
	{"budgets.hold", changed(func(c *Config) any { return c.Budgets.Hold }), "budget holds use budgets.default_hold_usd; budgets.hold has no effect"},
}

// changed reports whether get's value is not the default one.
func changed(get func(*Config) any) func(*Config) bool {
	return func(c *Config) bool { return !reflect.DeepEqual(get(c), get(loadDefaults())) }
}

// validateUnapplied refuses a config that sets a refusedSettings key, naming
// every one of them at once and none of their values.
func (c *Config) validateUnapplied() error {
	set := named(refusedSettings, c)
	if len(set) == 0 {
		return nil
	}
	return errors.New("set in the config and not applied by this gateway, so remove each: " + strings.Join(set, "; "))
}

// UnappliedSettings names, for the startup warning, the settings c changes that
// this build does not act on, without their values.
func (c *Config) UnappliedSettings() []string { return named(ignoredSettings, c) }

func named(settings []unappliedSetting, c *Config) []string {
	var out []string
	for _, s := range settings {
		if s.set(c) {
			out = append(out, s.key+" ("+s.note+")")
		}
	}
	return out
}
