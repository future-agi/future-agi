package openai

import (
	"bytes"
	"encoding/json"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

const extraProviderOptions = "providerOptions"

var managedNoTrainingOptions = []byte(`{"gateway":{"disallowPromptTraining":true}}`)

// PinManagedVercel writes the managed no-training gateway restriction into req
// whenever eff denies data collection (or leaves it unset, failing closed).
// When eff explicitly allows data collection, any stale providerOptions are
// cleared and nil is returned. Strict ZDR is never asserted here; ZDR policies
// are enforced at eligibility.
func PinManagedVercel(req *models.ChatCompletionRequest, eff models.EffectiveDataPolicy) json.RawMessage {
	if req == nil {
		return nil
	}
	if eff.DataCollection == "allow" {
		ClearVercelRouting(req)
		return nil
	}
	obj := append(json.RawMessage(nil), managedNoTrainingOptions...)
	setExtra(req, extraProviderOptions, obj)
	return obj
}

// ClearVercelRouting removes any gateway-written providerOptions field from req
// before dispatching to another upstream or a BYOK attempt.
func ClearVercelRouting(req *models.ChatCompletionRequest) {
	if req == nil || len(req.Extra) == 0 {
		return
	}
	delete(req.Extra, extraProviderOptions)
}

// HasVercelRouting reports whether req carries a providerOptions extra field.
func HasVercelRouting(req *models.ChatCompletionRequest) bool {
	if req == nil || len(req.Extra) == 0 {
		return false
	}
	_, ok := req.Extra[extraProviderOptions]
	return ok
}

// ClearManagedNoTrainingPin removes providerOptions from req only when its value
// is the exact zero-cost server-owned no-training pin written by PinManagedVercel.
// Arbitrary caller or plugin-added providerOptions remain untouched so strict
// budget rechecks continue to reject them.
func ClearManagedNoTrainingPin(req *models.ChatCompletionRequest) {
	if req == nil || len(req.Extra) == 0 {
		return
	}
	if raw, ok := req.Extra[extraProviderOptions]; ok && bytes.Equal(raw, managedNoTrainingOptions) {
		delete(req.Extra, extraProviderOptions)
	}
}
