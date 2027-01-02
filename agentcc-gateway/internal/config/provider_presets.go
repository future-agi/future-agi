package config

import (
	"log/slog"
	"strings"
)

// ProviderPreset contains known defaults for a provider type.
type ProviderPreset struct {
	BaseURL   string
	APIFormat string

	// An explicit prefix prevents an omitted row from silently stripping /v1. "" is
	// for a host whose chat completions have no version segment (Perplexity).
	PathPrefix string
}

// KnownProviders maps provider type names to their default configurations.
var KnownProviders = map[string]ProviderPreset{
	"groq":             {BaseURL: "https://api.groq.com/openai", APIFormat: "openai", PathPrefix: "/v1"},
	"mistral":          {BaseURL: "https://api.mistral.ai", APIFormat: "openai", PathPrefix: "/v1"},
	"together":         {BaseURL: "https://api.together.ai", APIFormat: "openai", PathPrefix: "/v1"},
	"fireworks":        {BaseURL: "https://api.fireworks.ai/inference", APIFormat: "openai", PathPrefix: "/v1"},
	"deepinfra":        {BaseURL: "https://api.deepinfra.com", APIFormat: "openai", PathPrefix: "/v1/openai"},
	"perplexity":       {BaseURL: "https://api.perplexity.ai", APIFormat: "openai", PathPrefix: ""},
	"cerebras":         {BaseURL: "https://api.cerebras.ai", APIFormat: "openai", PathPrefix: "/v1"},
	"xai":              {BaseURL: "https://api.x.ai", APIFormat: "openai", PathPrefix: "/v1"},
	"huggingface":      {BaseURL: "https://router.huggingface.co", APIFormat: "openai", PathPrefix: "/v1"},
	"anyscale":         {BaseURL: "https://api.endpoints.anyscale.com", APIFormat: "openai", PathPrefix: "/v1"},
	"replicate":        {BaseURL: "https://api.replicate.com", APIFormat: "openai", PathPrefix: "/v1"},
	"openrouter":       {BaseURL: "https://openrouter.ai/api", APIFormat: "openai", PathPrefix: "/v1"},
	"minimax":          {BaseURL: "https://api.minimax.io", APIFormat: "openai", PathPrefix: "/v1"},
	"vercel":           {BaseURL: "https://ai-gateway.vercel.sh", APIFormat: "openai", PathPrefix: "/v1"},
	"orcarouter":       {BaseURL: "https://api.orcarouter.ai", APIFormat: "openai", PathPrefix: "/v1"},
	"telnyx":           {BaseURL: "https://api.telnyx.com/v2/ai", APIFormat: "openai", PathPrefix: "/openai"},
	"api-route":        {BaseURL: "https://global.api-route.com", APIFormat: "openai", PathPrefix: "/v1"},
	"atlascloud":       {BaseURL: "https://api.atlascloud.ai", APIFormat: "openai", PathPrefix: "/v1"},
	"nodecode":         {BaseURL: "https://api.nodecode.ai", APIFormat: "openai", PathPrefix: "/v1"},
	"greenpt":          {BaseURL: "https://api.greenpt.ai", APIFormat: "openai", PathPrefix: "/v1"},
	"parasail":         {BaseURL: "https://api.parasail.io", APIFormat: "openai", PathPrefix: "/v1"},
	"nebius":           {BaseURL: "https://api.studio.nebius.com", APIFormat: "openai", PathPrefix: "/v1"},
	"sglang_dedicated": {APIFormat: "openai", PathPrefix: "/v1"},
	"azure":            {APIFormat: "azure"},
	"twelvelabs":       {BaseURL: "https://api.twelvelabs.io/v1.3", APIFormat: "twelvelabs"},
}

// IsVercel reports whether a provider's name or type is Vercel AI Gateway's: "vercel" in
// config.yaml, "vercel-ai-gateway" as the console saves it.
func IsVercel(name string) bool {
	return strings.EqualFold(name, "vercel") || strings.EqualFold(name, "vercel-ai-gateway")
}

// ApplyProviderPreset fills in known defaults without replacing explicit config.
// Both config loading and programmatically constructed registries use it.
func ApplyProviderPreset(cfg *ProviderConfig) {
	if cfg.Type == "" {
		return
	}
	preset, ok := KnownProviders[cfg.Type]
	if !ok {
		return
	}
	if cfg.BaseURL == "" && preset.BaseURL != "" {
		cfg.BaseURL = preset.BaseURL
	}
	if cfg.APIFormat == "" && preset.APIFormat != "" {
		cfg.APIFormat = preset.APIFormat
	}
	if cfg.Type == "minimax" && len(cfg.Models) == 0 {
		cfg.Models = []string{"MiniMax-M3.1-Flash", "MiniMax-M3"}
	}
	if cfg.APIPathPrefix == nil && preset.APIFormat == "openai" {
		prefix := preset.PathPrefix
		if prefix == "" && cfg.BaseURL != preset.BaseURL {
			// That is so at the vendor's own address, not at a proxy's.
			prefix = DefaultAPIPathPrefix
		}
		cfg.APIPathPrefix = &prefix
	}
}

// logPresetDefaults reports which required fields a preset filled in, so a
// blank base_url (for example an unset ${VAR}) that now falls back to the
// vendor's public endpoint is visible at startup. It never logs credentials.
func logPresetDefaults(name string, before, after ProviderConfig) {
	var filled []string
	if before.BaseURL == "" && after.BaseURL != "" {
		filled = append(filled, "base_url")
	}
	if before.APIFormat == "" && after.APIFormat != "" {
		filled = append(filled, "api_format")
	}
	if len(filled) == 0 {
		return
	}
	slog.Info("config: provider preset filled defaults",
		"provider", name, "preset", after.Type, "fields", filled)
}

// applyProviderPresets resolves every provider's preset defaults in place, the
// first step of Validate, so a config built without Load (a test, or a
// programmatically constructed config) is validated against the endpoint the
// gateway will dial too. Load has already applied them (and logged what they
// filled); reapplying is idempotent. Explicit fields always win.
func (c *Config) applyProviderPresets() {
	for name, p := range c.Providers {
		ApplyProviderPreset(&p)
		c.Providers[name] = p
	}
}
