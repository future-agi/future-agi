package server

import (
	"encoding/json"
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing/affinity"
)

const (
	headerPromptCacheKey      = "x-agentcc-prompt-cache-key"
	headerPromptCacheAffinity = "x-agentcc-prompt-cache-affinity"
	metaPromptCacheKey        = "prompt_cache_key"
	metaPromptCacheAffinity   = "prompt_cache_affinity_provider"
	maxPromptCacheKeyLen      = 256
)

func (h *Handlers) promptCacheStore() *affinity.PromptCacheStore {
	h.promptCacheOnce.Do(func() {
		if h.promptCache == nil {
			h.promptCache = affinity.NewPromptCacheStore(
				affinity.DefaultPromptCacheEntries,
				affinity.DefaultPromptCacheTTL,
				nil,
			)
		}
	})
	return h.promptCache
}

// extractPromptCacheKey returns the sanitized prompt_cache_key from the body
// field (if non-empty), the x-agentcc-prompt-cache-key header, or the
// X-Omega-Session-Id header (for Omega TUI/Eval prefix-cache pinning).
func extractPromptCacheKey(r *http.Request, bodyKey string) string {
	key := strings.TrimSpace(bodyKey)
	if key == "" && r != nil {
		key = strings.TrimSpace(r.Header.Get(headerPromptCacheKey))
	}
	if key == "" && r != nil {
		key = strings.TrimSpace(r.Header.Get(headerOmegaSessionID))
	}
	if len(key) > maxPromptCacheKeyLen {
		key = key[:maxPromptCacheKeyLen]
	}
	return key
}

// extractPromptCacheKeyFromExtra reads a string "prompt_cache_key" from Extra.
func extractPromptCacheKeyFromExtra(r *http.Request, extra map[string]json.RawMessage) string {
	var bodyKey string
	if raw, ok := extra["prompt_cache_key"]; ok && len(raw) > 0 {
		_ = json.Unmarshal(raw, &bodyKey)
	}
	return extractPromptCacheKey(r, bodyKey)
}

func promptCacheOrg(rc *models.RequestContext) string {
	if rc == nil {
		return ""
	}
	if org := rc.Metadata["org_id"]; org != "" {
		return org
	}
	return rc.Metadata["key_org_id"]
}

func (h *Handlers) stickyPromptCacheProvider(rc *models.RequestContext, model string) string {
	if h == nil || rc == nil {
		return ""
	}
	key := strings.TrimSpace(rc.Metadata[metaPromptCacheKey])
	if key == "" {
		return ""
	}
	if len(key) > maxPromptCacheKeyLen {
		key = key[:maxPromptCacheKeyLen]
	}
	if pid, ok := h.promptCacheStore().Get(promptCacheOrg(rc), model, key); ok {
		return pid
	}
	return ""
}

func (h *Handlers) pinPromptCacheProvider(rc *models.RequestContext, model, providerID string) {
	if h == nil || rc == nil || providerID == "" {
		return
	}
	key := strings.TrimSpace(rc.Metadata[metaPromptCacheKey])
	if key == "" {
		return
	}
	if len(key) > maxPromptCacheKeyLen {
		key = key[:maxPromptCacheKeyLen]
	}
	h.promptCacheStore().Set(promptCacheOrg(rc), model, key, providerID)
	rc.SetMetadata(metaPromptCacheAffinity, providerID)
}
