package pipeline

import (
	"context"
	"log/slog"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ProviderFunc is the function that calls the LLM provider.
type ProviderFunc func(ctx context.Context, rc *models.RequestContext) error

// Engine orchestrates the plugin pipeline.
//
// Performance optimizations over a naive sequential loop:
//   - Post-response plugins that implement PostParallel run concurrently.
//   - Plugins that implement SkipOnCacheHit are skipped when the request
//     was served from cache (short-circuited).
//   - Pre-request noop plugins (those whose ProcessRequest always returns
//     Continue with no side effects) are detected: plugins with Priority >= 500
//     that don't do pre-request work skip the pre-request call entirely.
type Engine struct {
	plugins []Plugin

	// Partitioned post-plugin lists for parallel execution.
	postSequential []Plugin // Must run sequentially (write shared state)
	postParallel   []Plugin // Safe to run concurrently (read-only observers)
}

// NewEngine creates a pipeline engine with the given plugins, sorted by priority.
func NewEngine(plugins ...Plugin) *Engine {
	sorted := make([]Plugin, len(plugins))
	copy(sorted, plugins)
	sort.Slice(sorted, func(i, j int) bool {
		return sorted[i].Priority() < sorted[j].Priority()
	})

	names := make([]string, len(sorted))
	for i, p := range sorted {
		names[i] = p.Name()
	}
	slog.Info("pipeline initialized", "plugins", names)

	// Partition post-plugins into sequential and parallel groups.
	var seq, par []Plugin
	for _, p := range sorted {
		if pp, ok := p.(PostParallel); ok && pp.IsPostParallel() {
			par = append(par, p)
		} else {
			seq = append(seq, p)
		}
	}

	sort.SliceStable(seq, func(i, j int) bool {
		return postPriority(seq[i]) < postPriority(seq[j])
	})

	if len(par) > 0 {
		parNames := make([]string, len(par))
		for i, p := range par {
			parNames[i] = p.Name()
		}
		slog.Info("pipeline post-parallel plugins", "plugins", parNames)
	}

	return &Engine{
		plugins:        sorted,
		postSequential: seq,
		postParallel:   par,
	}
}

// Process executes the plugin pipeline: pre-plugins → provider call → post-plugins.
func (e *Engine) Process(ctx context.Context, rc *models.RequestContext, providerCall ProviderFunc) error {
	attachInspection(ctx, rc)
	// Make the authoritative request context available to plugins without
	// copying correlation fields into client-visible metadata or changing the
	// context passed to the provider.
	pluginCtx := models.WithRequestContext(ctx, rc)
	// The fallback model rc.Provider was resolved for, if any, and that
	// provider. Once another candidate takes its place, the handler resolves
	// the provider again.
	boundFallback := rc.FallbackModel
	boundProvider := rc.Provider

	// Pre-plugins (always sequential — order matters for security gates).
	for i, p := range e.plugins {
		start := time.Now()
		result := p.ProcessRequest(pluginCtx, rc)
		elapsed := time.Since(start)
		rc.RecordTiming("pre_"+p.Name(), elapsed)

		if result.Error != nil {
			slog.Warn("pre-plugin error, short-circuiting",
				"plugin", p.Name(),
				"error", result.Error.Message,
				"request_id", rc.RequestID,
				"elapsed", elapsed,
			)
			rc.Flags.ShortCircuited = true
			rc.AddError(result.Error)
			e.RunPostPlugins(ctx, rc)
			return result.Error
		}
		// A primary alias or conditional route that rewrites the request to
		// another target model passes each plugin's model check at that
		// plugin's place in the order, failing with the direct denial.
		if rc.FallbackModel == "" {
			if target := rc.Flags.UpstreamOverride.Upstream; target != "" && target != rc.Model {
				if admission, ok := p.(ModelAdmission); ok {
					if err := admission.AdmitModel(pluginCtx, rc, target); err != nil {
						slog.Warn("target model refused",
							"plugin", p.Name(),
							"error", rc.RedactForLog(err.Message),
							"request_id", rc.RequestID,
						)
						rc.Flags.ShortCircuited = true
						rc.AddError(err)
						e.RunPostPlugins(ctx, rc)
						return err
					}
				}
			}
		}
		// A fallback model chosen before the pre-plugins ran passes each
		// plugin's model check at that plugin's place in the order, as the
		// requested model does, and so does the provider resolved for it. A
		// refused one is replaced by the next candidate the checks run so far
		// admit, if the handler offered any.
		if rc.FallbackModel != "" {
			var err *models.APIError
			providerRefused := false
			if admission, ok := p.(ModelAdmission); ok {
				err = admission.AdmitModel(pluginCtx, rc, rc.FallbackModel)
				if err == nil && !rc.FallbackUnbound {
					if target := rc.Flags.UpstreamOverride.Upstream; target != "" && target != rc.FallbackModel && !isProviderPrefixedModel(rc.FallbackModel, boundProvider, target) {
						err = admission.AdmitModel(pluginCtx, rc, target)
					}
				}
			}
			if err == nil && !rc.FallbackUnbound {
				if admission, ok := p.(ProviderAdmission); ok {
					err = admission.AdmitProvider(pluginCtx, rc, boundProvider)
					providerRefused = err != nil
				}
			}
			if err != nil {
				slog.Warn("fallback model refused",
					"plugin", p.Name(),
					"error", rc.RedactForLog(err.Message),
					"request_id", rc.RequestID,
				)
				// The provider resolved for the bound fallback is not called
				// once that fallback was refused, and not for any fallback
				// once the provider itself was refused.
				rc.FallbackUnbound = true
				if providerRefused && boundProvider != "" {
					rc.RefusedFallbackProvider = boundProvider
				}
				if next := e.nextAdmittedFallback(pluginCtx, rc, i, boundFallback, boundProvider); next != "" {
					rc.FallbackModel = next
					// The request still carries the refused fallback's model
					// name. Later plugins, the cache among them, see the
					// requested model's name instead, as they do for a fallback
					// taken after a failed provider call.
					if rc.Request != nil {
						rc.Request.Model = rc.Model
					}
					// What was recorded for the refused fallback, its provider
					// among it, no longer describes the request. A response
					// served without a provider call, such as a cache hit,
					// reports none of it; the handler records the provider and
					// fallback it calls when it calls one.
					rc.Provider = ""
					rc.Flags.FallbackUsed = false
					delete(rc.Metadata, "original_model")
					delete(rc.Metadata, "fallback_model")
				} else {
					// The caller asked for the requested model; it is told
					// why that one could not be served, not about a
					// fallback it did not ask for.
					var refusal error = err
					if rc.FallbackRefusal != nil {
						refusal = rc.FallbackRefusal
					}
					rc.Flags.ShortCircuited = true
					rc.AddError(refusal)
					e.RunPostPlugins(ctx, rc)
					return refusal
				}
			}
		}
		if result.Action == ShortCircuit {
			slog.Debug("pre-plugin short-circuited",
				"plugin", p.Name(),
				"request_id", rc.RequestID,
				"has_response", result.Response != nil,
			)
			rc.Flags.ShortCircuited = true
			if result.Response != nil {
				rc.Response = result.Response
			}
			if err := e.RunPostPlugins(ctx, rc); err != nil {
				return err
			}
			return nil
		}
	}

	// Provider call
	if err := ctx.Err(); err != nil {
		rc.Flags.Timeout = true
		e.RunPostPlugins(ctx, rc)
		return models.ErrRequestTimeout("request timed out before provider call")
	}

	start := time.Now()
	if err := providerCall(ctx, rc); err != nil {
		providerElapsed := time.Since(start)
		rc.RecordTiming("provider", providerElapsed)
		rc.AddError(err)
		// A decision vendor's error text can quote the content being judged,
		// and any upstream's can quote the request's provider key;
		// rc.LoggedError leaves both out.
		slog.Warn("provider call failed",
			"request_id", rc.RequestID,
			"provider", rc.Provider,
			"model", rc.Model,
			"error", rc.LoggedError(err),
			"elapsed", providerElapsed,
		)
		e.RunPostPlugins(ctx, rc)
		return err
	}
	rc.RecordTiming("provider", time.Since(start))

	// Post-plugins — skip for streaming requests; the stream handler
	// will call RunPostPlugins after the stream completes with final usage.
	if !rc.IsStream {
		if err := e.RunPostPlugins(ctx, rc); err != nil {
			return err
		}
	}
	return nil
}

// CheckAccess runs the request-side checks of the AccessGate plugins, in
// priority order, and returns the first refusal. A handler that calls the
// provider without Process, such as a lifecycle read, calls it first so the
// caller is admitted or refused as Process would.
func (e *Engine) CheckAccess(ctx context.Context, rc *models.RequestContext) *models.APIError {
	attachInspection(ctx, rc)
	ctx = models.WithRequestContext(ctx, rc)
	for _, p := range e.plugins {
		if g, ok := p.(AccessGate); !ok || !g.IsAccessGate() {
			continue
		}
		if result := p.ProcessRequest(ctx, rc); result.Error != nil {
			return result.Error
		}
		if rc.FallbackModel == "" {
			if target := rc.Flags.UpstreamOverride.Upstream; target != "" && target != rc.Model {
				if admission, ok := p.(ModelAdmission); ok {
					if err := admission.AdmitModel(ctx, rc, target); err != nil {
						return err
					}
				}
			}
		}
	}
	for _, p := range e.plugins {
		if admission, ok := p.(selectedRequestAdmission); ok {
			if err := admission.AdmitSelectedRequest(ctx, rc); err != nil {
				return err
			}
		}
	}
	return nil
}

// AdmitModel runs the ModelAdmission checks for model, in priority order, and
// returns the first refusal. It runs after the pre-plugins, whose results
// (the key's team, owner and role) these checks read.
func (e *Engine) AdmitModel(ctx context.Context, rc *models.RequestContext, model string) *models.APIError {
	if e == nil || model == "" {
		return nil
	}
	ctx = models.WithRequestContext(ctx, rc)
	for _, p := range e.plugins {
		if admission, ok := p.(ModelAdmission); ok {
			if err := admission.AdmitModel(ctx, rc, model); err != nil {
				return err
			}
		}
	}
	return nil
}

// AdmitProvider runs the ProviderAdmission checks for provider, in priority
// order, and returns the first refusal. Like AdmitModel it runs after the
// pre-plugins, whose results these checks read.
func (e *Engine) AdmitProvider(ctx context.Context, rc *models.RequestContext, provider string) *models.APIError {
	if e == nil || provider == "" {
		return nil
	}
	ctx = models.WithRequestContext(ctx, rc)
	for _, p := range e.plugins {
		if admission, ok := p.(ProviderAdmission); ok {
			if err := admission.AdmitProvider(ctx, rc, provider); err != nil {
				return err
			}
		}
	}
	return nil
}

// nextAdmittedFallback takes candidates from rc.FallbackCandidates, in order,
// until one passes the model checks of plugins[0..through], the plugins that
// have run, and returns it; the rest stay for a later refusal. It returns ""
// when none does.
//
// A candidate naming the bound fallback model again, the only candidate whose
// provider is known here, must also pass those plugins' provider checks for
// the bound provider. Every other candidate's provider is resolved, and held
// to the key's provider list and the provider checks, by the handler before
// it is called.
func (e *Engine) nextAdmittedFallback(ctx context.Context, rc *models.RequestContext, through int, boundFallback, boundProvider string) string {
	for len(rc.FallbackCandidates) > 0 {
		model := rc.FallbackCandidates[0]
		rc.FallbackCandidates = rc.FallbackCandidates[1:]
		if model == "" || model == rc.FallbackModel {
			continue
		}
		admitted := true
		for _, p := range e.plugins[:through+1] {
			if admission, ok := p.(ModelAdmission); ok {
				if admitErr := admission.AdmitModel(ctx, rc, model); admitErr != nil {
					slog.Warn("fallback candidate refused",
						"plugin", p.Name(),
						"error", rc.RedactForLog(admitErr.Message),
						"request_id", rc.RequestID,
					)
					admitted = false
					break
				}
			}
			if model == boundFallback && boundProvider != "" {
				if admission, ok := p.(ProviderAdmission); ok {
					if admitErr := admission.AdmitProvider(ctx, rc, boundProvider); admitErr != nil {
						slog.Warn("fallback candidate provider refused",
							"plugin", p.Name(),
							"error", rc.RedactForLog(admitErr.Message),
							"request_id", rc.RequestID,
						)
						rc.RefusedFallbackProvider = boundProvider
						admitted = false
						break
					}
				}
			}
		}
		if admitted {
			return model
		}
	}
	return ""
}

// isProviderPrefixedModel reports whether upstream is simply model with its
// matching "<provider>/" prefix stripped, rather than an alias to another model.
func isProviderPrefixedModel(model, providerID, upstream string) bool {
	prefix, bare, ok := strings.Cut(model, "/")
	return ok && strings.EqualFold(prefix, providerID) && bare == upstream
}

// RunPostPlugins runs post-processing plugins with optimized execution:
//  1. Sequential plugins run first (in priority order).
//  2. Parallel-safe plugins run concurrently after sequential ones complete.
//  3. Plugins implementing SkipOnCacheHit are skipped on cache hits.
//
// Exported so that streaming handlers can call it after the stream completes,
// when rc.Response and usage data are populated.
//
// It returns the first error a sequential plugin reported: an output
// guardrail's block, which Process hands to the handler so a non-streamed
// response is refused instead of sent. The error is also recorded on rc, so
// the plugins after it, logging among them, see the request as refused. A
// streamed response is already sent, so its caller has nothing to refuse.
func (e *Engine) RunPostPlugins(ctx context.Context, rc *models.RequestContext) *models.APIError {
	attachInspection(ctx, rc)
	// Streaming handlers can invoke RunPostPlugins directly after Process returns,
	// so reattach RequestContext here as well.
	ctx = models.WithRequestContext(ctx, rc)

	isCacheHit := rc.Flags.ShortCircuited && rc.Metadata["cache_status"] == "hit_exact"
	var blocked *models.APIError

	// Phase 1: Sequential post-plugins (e.g., cost → credits dependency chain).
	for _, p := range e.postSequential {
		if isCacheHit {
			if skipper, ok := p.(SkipOnCacheHit); ok && skipper.ShouldSkipOnCacheHit() {
				continue
			}
		}

		start := time.Now()
		result := p.ProcessResponse(ctx, rc)
		rc.RecordTiming("post_"+p.Name(), time.Since(start))

		if result.Error != nil {
			slog.Warn("post-plugin error",
				"plugin", p.Name(),
				"error", result.Error.Message,
				"request_id", rc.RequestID,
			)
			rc.AddError(result.Error)
			if blocked == nil {
				blocked = result.Error
			}
		}
	}

	// Phase 2: Parallel post-plugins (logging, audit, metrics, alerting, otel).
	//
	// All of them read the same RequestContext, whose Metadata and Timings are
	// plain maps. Nothing may write to rc inside this window: a concurrent map
	// read and write is a Go runtime fatal, not a recoverable panic, and takes
	// the process down along with every in-flight request. Locking the writes
	// would not help either — the readers are unsynchronized by design, and the
	// race detector fires on read-versus-write regardless of which side holds a
	// mutex. So each goroutine times itself into its own slot, and the timings
	// are recorded once the window has closed and execution is serial again.
	if len(e.postParallel) == 0 {
		return blocked
	}

	toRun := e.postParallel
	if isCacheHit {
		toRun = make([]Plugin, 0, len(e.postParallel))
		for _, p := range e.postParallel {
			if skipper, ok := p.(SkipOnCacheHit); ok && skipper.ShouldSkipOnCacheHit() {
				continue
			}
			toRun = append(toRun, p)
		}
	}

	durations := make([]time.Duration, len(toRun))
	var wg sync.WaitGroup
	for i, p := range toRun {
		wg.Add(1)
		go func(slot int, plug Plugin) {
			defer wg.Done()

			start := time.Now()
			result := plug.ProcessResponse(ctx, rc)
			durations[slot] = time.Since(start)

			if result.Error != nil {
				slog.Warn("post-plugin error",
					"plugin", plug.Name(),
					"error", result.Error.Message,
					"request_id", rc.RequestID,
				)
			}
		}(i, p)
	}
	wg.Wait()

	for i, p := range toRun {
		rc.RecordTiming("post_"+p.Name(), durations[i])
	}
	return blocked
}

// postPriority is where p's response-side work runs among the sequential
// post-plugins.
func postPriority(p Plugin) int {
	if pp, ok := p.(PostPriority); ok {
		return pp.PostPriority()
	}
	return p.Priority()
}

// PluginCount returns the number of registered plugins.
func (e *Engine) PluginCount() int {
	return len(e.plugins)
}

// Plugin returns a registered plugin for protocol adapters that must bind its policy.
func (e *Engine) Plugin(name string) Plugin {
	for _, p := range e.plugins {
		if p.Name() == name {
			return p
		}
	}
	return nil
}
