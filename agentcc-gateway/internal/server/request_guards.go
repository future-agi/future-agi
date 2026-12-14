package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	maxCallerMetadataKeys       = 64
	maxCallerMetadataKeyLen     = 64
	maxCallerMetadataValueBytes = 4096
)

// validateCallerMetadataRaw checks a single JSON object (from x-agentcc-metadata
// header or request body metadata) against the caller metadata limits.
// Non-object JSON is ignored here so existing parseMetadataHeader warning behaviour stays intact.
func validateCallerMetadataRaw(raw json.RawMessage, source string) *models.APIError {
	if len(raw) == 0 {
		return nil
	}
	var m map[string]json.RawMessage
	if err := json.Unmarshal(raw, &m); err != nil || m == nil {
		return nil
	}
	if len(m) > maxCallerMetadataKeys {
		return models.ErrBadRequest(
			"invalid_metadata",
			fmt.Sprintf("%s has %d keys; maximum allowed is %d", source, len(m), maxCallerMetadataKeys),
		)
	}
	for k, rv := range m {
		if len(k) > maxCallerMetadataKeyLen {
			return models.ErrBadRequest(
				"invalid_metadata",
				fmt.Sprintf("%s key exceeds maximum length of %d characters", source, maxCallerMetadataKeyLen),
			)
		}
		var strVal string
		valLen := len(rv)
		if err := json.Unmarshal(rv, &strVal); err == nil {
			valLen = len(strVal)
		}
		if valLen > maxCallerMetadataValueBytes {
			return models.ErrBadRequest(
				"invalid_metadata",
				fmt.Sprintf("%s value for key %q exceeds maximum size of %d bytes", source, k, maxCallerMetadataValueBytes),
			)
		}
	}
	return nil
}

// validateCallerMetadataLimits validates both x-agentcc-metadata header and body metadata.
func validateCallerMetadataLimits(r *http.Request, body json.RawMessage) *models.APIError {
	if r != nil {
		if hdr := strings.TrimSpace(r.Header.Get("x-agentcc-metadata")); hdr != "" {
			if err := validateCallerMetadataRaw(json.RawMessage(hdr), "x-agentcc-metadata"); err != nil {
				return err
			}
		}
	}
	if len(body) > 0 {
		if err := validateCallerMetadataRaw(body, "metadata"); err != nil {
			return err
		}
	}
	return nil
}

// supportsMultiChoice reports whether a provider name or API format supports n > 1 chat completions.
func supportsMultiChoice(providerName string) bool {
	switch strings.ToLower(strings.TrimSpace(providerName)) {
	case "openai", "azure", "azure_openai", "gemini", "vertex", "vertex_ai", "google":
		return true
	default:
		return false
	}
}

// providerSupportsMultiChoice reports whether the resolved provider supports
// n > 1 chat completions. It goes by the api_format the gateway builds the
// provider with (the org's own entry when the org configures this provider,
// else config.yaml's), so an OpenAI-format provider under any name keeps n.
// Providers known to return a single choice whatever their format, such as
// openrouter, are refused by name.
func providerSupportsMultiChoice(providerName string, orgCfg *tenant.OrgConfig, cache *providers.OrgProviderCache) bool {
	normalized := strings.ToLower(strings.TrimSpace(providerName))
	switch normalized {
	case "openrouter", "anthropic", "bedrock", "aws_bedrock":
		return false
	}
	if supportsMultiChoice(normalized) {
		return true
	}
	var provCfg *tenant.ProviderConfig
	if orgCfg != nil {
		if pc, ok := orgCfg.Providers[providerName]; ok && pc != nil && pc.Enabled {
			provCfg = pc
		} else if pc, ok := orgCfg.Providers[normalized]; ok && pc != nil && pc.Enabled {
			provCfg = pc
		}
	}
	if cache != nil {
		if format := cache.ConfiguredAPIFormat(providerName, provCfg); format != "" {
			return supportsMultiChoice(format)
		}
	}
	if provCfg != nil {
		return supportsMultiChoice(provCfg.APIFormat)
	}
	return false
}
