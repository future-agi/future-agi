package pipeline

import (
	"context"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Action represents what the pipeline should do after a plugin runs.
type Action int

const (
	// Continue tells the pipeline to proceed to the next plugin.
	Continue Action = iota
	// ShortCircuit tells the pipeline to skip the provider call (e.g., cache hit, rate limit).
	ShortCircuit
)

// PluginResult is returned by a plugin after processing.
type PluginResult struct {
	Action   Action
	Response *models.ChatCompletionResponse
	Error    *models.APIError
}

// ResultContinue returns a result that continues the pipeline.
func ResultContinue() PluginResult {
	return PluginResult{Action: Continue}
}

// ResultShortCircuit returns a result that stops the pipeline with a response.
func ResultShortCircuit(resp *models.ChatCompletionResponse) PluginResult {
	return PluginResult{Action: ShortCircuit, Response: resp}
}

// ResultError returns a result that stops the pipeline with an error.
func ResultError(err *models.APIError) PluginResult {
	return PluginResult{Action: ShortCircuit, Error: err}
}

// Plugin is the interface that all pipeline plugins implement.
type Plugin interface {
	// Name returns the plugin's identifier.
	Name() string

	// Priority returns the execution order (lower runs first).
	Priority() int

	// ProcessRequest is called before the provider call.
	// Return ShortCircuit to skip the provider call.
	ProcessRequest(ctx context.Context, rc *models.RequestContext) PluginResult

	// ProcessResponse is called after the provider call (or after short-circuit).
	// Post-plugins always run, even if the provider returned an error.
	ProcessResponse(ctx context.Context, rc *models.RequestContext) PluginResult
}

// PostParallel is an optional interface plugins can implement to indicate their
// ProcessResponse can safely run concurrently with other parallel-safe plugins.
// Plugins that only read from RequestContext (logging, metrics, audit, alerting)
// should implement this. Plugins that write shared state (cost→credits chain)
// must NOT implement this.
//
// "Only read" is literal and it is load-bearing. A plugin in this group MUST
// treat rc as immutable for the whole of ProcessResponse: no SetMetadata, no
// RecordTiming, no AddError, no writes to any rc field. Its peers read
// rc.Metadata and rc.Timings directly, including whole-map range loops, so a
// single write from any of them is a concurrent map read/write — a Go runtime
// fatal that kills the process, not a panic anything can recover. Taking
// rc.mu does not make a write safe here, because the readers hold nothing.
// The engine writes nothing during this window either; anything a plugin needs
// to record belongs on its own output, not on rc.
type PostParallel interface {
	// IsPostParallel returns true if ProcessResponse is safe to run concurrently.
	IsPostParallel() bool
}

// PostPriority is an optional interface for a plugin whose response-side work
// must run at another point than its request-side check. Budgets check spend
// early, before guardrails, but record it only after the cost plugin has
// priced the request. Sequential post-plugins run in PostPriority order, and a
// plugin without it keeps its Priority.
type PostPriority interface {
	PostPriority() int
}

// PostCommit is an optional interface for a plugin whose response-side work
// publishes the response for reuse by later requests, as the cache does. The
// engine runs these plugins after every sequential post-plugin, whatever its
// PostPriority, and only for a response all of them accepted on a request
// that recorded no error. A handler's ResponseCommit runs before them, and the
// PostParallel observers after them.
type PostCommit interface {
	IsPostCommit() bool
}

// AccessGate is an optional interface for a plugin whose request-side check
// decides whether the caller may use the gateway at all, such as the address
// lists and the key's own restrictions. Engine.CheckAccess runs these checks
// alone, for handlers that call a provider without the whole pipeline.
type AccessGate interface {
	IsAccessGate() bool
}

// ModelAdmission is an optional interface for a plugin whose request-side
// check depends on the model, such as role permissions and per-model budgets.
// AdmitModel applies that check to model in place of rc.Model, so a model the
// gateway substitutes for the requested one, a model fallback, is held to the
// same rules. It must not record spend or change rc.
type ModelAdmission interface {
	AdmitModel(ctx context.Context, rc *models.RequestContext, model string) *models.APIError
}

// ProviderAdmission is an optional interface for a plugin whose request-side
// check depends on the provider, such as role provider permissions.
// AdmitProvider applies that check to provider in place of rc.Provider, so a
// provider the gateway moves a request to after the pre-plugins ran is held to
// the same rules. It must not change rc.
type ProviderAdmission interface {
	AdmitProvider(ctx context.Context, rc *models.RequestContext, provider string) *models.APIError
}

// SkipOnCacheHit is an optional interface plugins can implement to indicate
// their ProcessResponse should be skipped when the request was served from cache.
// Cost calculation and credits deduction are meaningless on cache hits.
type SkipOnCacheHit interface {
	// ShouldSkipOnCacheHit returns true if this plugin's post-processing
	// should be skipped when rc.Flags.ShortCircuited is true from a cache hit.
	ShouldSkipOnCacheHit() bool
}
