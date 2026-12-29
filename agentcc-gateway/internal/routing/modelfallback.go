package routing

import (
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// FallbackAttemptKind is the kind of an attempt that moves down a configured
// model fallback chain: an auto-routed request's chain is its runners-up. A
// hop down the caller's own models[] is a request_fallback instead; the
// server, which knows the plan's source, decides that before asking here.
func FallbackAttemptKind(autoRouted bool) models.AttemptKind {
	if autoRouted {
		return models.AttemptAutoFallback
	}
	return models.AttemptModelFallback
}

// ModelFallbacks holds model fallback chains.
type ModelFallbacks struct {
	chains map[string][]string // model → ordered fallback models
}

// NewModelFallbacks creates a model fallback lookup.
func NewModelFallbacks(chains map[string][]string) *ModelFallbacks {
	if chains == nil {
		chains = make(map[string][]string)
	}
	return &ModelFallbacks{chains: chains}
}

// GetChain returns the fallback models for a given model (not including the model itself).
func (mf *ModelFallbacks) GetChain(model string) []string {
	if mf == nil {
		return nil
	}
	return mf.chains[model]
}

// LookupChain returns the fallback models configured for model and whether
// model has an entry at all: an explicit empty entry is present, and means
// the model has no chain rather than that another name's chain applies.
func (mf *ModelFallbacks) LookupChain(model string) ([]string, bool) {
	if mf == nil {
		return nil, false
	}
	chain, present := mf.chains[model]
	return chain, present
}

// ChainOfProvider finds in chains the entry for name, a "<provider>/<model>" id,
// that is saved with the provider in another letter case. A provider is found
// without regard to it, a model is not. Of several such entries the first in
// order counts. As with LookupChain, an empty entry is present.
func ChainOfProvider(chains map[string][]string, name string) ([]string, bool) {
	provider, model, ok := strings.Cut(name, "/")
	if !ok {
		return nil, false
	}
	found := ""
	for saved := range chains {
		p, m, _ := strings.Cut(saved, "/")
		if m == model && strings.EqualFold(p, provider) && (found == "" || saved < found) {
			found = saved
		}
	}
	return chains[found], found != ""
}

// LookupChainOfProvider is ChainOfProvider in mf.
func (mf *ModelFallbacks) LookupChainOfProvider(name string) ([]string, bool) {
	if mf == nil {
		return nil, false
	}
	return ChainOfProvider(mf.chains, name)
}

// HasFallbacks returns true if the model has any fallbacks configured.
func (mf *ModelFallbacks) HasFallbacks(model string) bool {
	if mf == nil {
		return false
	}
	return len(mf.chains[model]) > 0
}
