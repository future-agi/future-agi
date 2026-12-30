package pipeline

import (
	"context"
	"fmt"
	"log/slog"
	"runtime/debug"
	"slices"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// ProviderFunc is the function that calls the LLM provider.
type ProviderFunc func(ctx context.Context, rc *models.RequestContext) error

// RequestCommit commits request-side state once every pre-plugin has admitted
// the request and immediately before the provider call. See
// ProcessWithRequestCommit and ProcessWithCommits. The error it returns stops
// provider dispatch and is written to the caller as it is.
type RequestCommit func(ctx context.Context, rc *models.RequestContext) *models.APIError

// ResponseCommit makes a response durable once the response-side checks have
// accepted it, for example by storing it for later retrieval. See
// ProcessWithResponseCommit. The error it returns is written to the caller as
// it is, so it carries a fixed message.
type ResponseCommit func(ctx context.Context, rc *models.RequestContext) *models.APIError

// guardrailPolicyPriority matches GuardrailPlugin.Priority() so an invalid
// X-Guardrail-Policy header is refused after auth/RBAC and before cache,
// rate-limit, budget, or provider dispatch even when guardrails are disabled.
const guardrailPolicyPriority = 34

func validateGuardrailPolicyHeader(rc *models.RequestContext) *models.APIError {
	reqPolicyStr := rc.Metadata["x-guardrail-policy"]
	if reqPolicyStr == "" {
		return nil
	}
	if _, valid := policy.ParseRequestPolicy(reqPolicyStr); !valid {
		rc.Flags.GuardrailRefused = true
		return models.ErrBadRequest(
			"invalid_policy",
			fmt.Sprintf("invalid X-Guardrail-Policy value: %q (valid: log-only, disabled, strict)", reqPolicyStr),
		)
	}
	return nil
}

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
	plugins   []Plugin
	preCommit []Plugin // Run sequentially after all pre-plugins admit the request

	// Partitioned post-plugin lists for parallel execution.
	postSequential []Plugin // Must run sequentially (write shared state)
	postCommit     []Plugin // Publish an accepted response (the cache)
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

	// Partition post-plugins into sequential, publishing and parallel groups,
	// and collect plugins with a request-side commit step in priority order.
	var preCom []Plugin
	var seq, pub, par []Plugin
	for _, p := range sorted {
		if _, ok := p.(PreCommit); ok {
			preCom = append(preCom, p)
		}
		if pc, ok := p.(PostCommit); ok && pc.IsPostCommit() {
			pub = append(pub, p)
		} else if isObserver(p) {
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
		preCommit:      preCom,
		postSequential: seq,
		postCommit:     pub,
		postParallel:   par,
	}
}

// isObserver reports whether p only reads the request (PostParallel).
func isObserver(p Plugin) bool {
	pp, ok := p.(PostParallel)
	return ok && pp.IsPostParallel()
}

// Process executes the plugin pipeline: pre-plugins → request commit → provider call → post-plugins.
func (e *Engine) Process(ctx context.Context, rc *models.RequestContext, providerCall ProviderFunc) error {
	return e.process(ctx, rc, providerCall, nil, nil)
}

// ProcessWithRequestCommit is Process with a handler-supplied request commit
// that runs at most once, after every pre-plugin and PreCommit plugin has
// admitted the request and immediately before the provider call. A commit
// failure prevents provider dispatch, runs post-plugins, and returns the error.
func (e *Engine) ProcessWithRequestCommit(ctx context.Context, rc *models.RequestContext, providerCall ProviderFunc, commit RequestCommit) error {
	return e.process(ctx, rc, providerCall, commit, nil)
}

// ProcessWithResponseCommit is Process for a handler that makes the response
// durable, such as storing it for later retrieval. commit runs at most once,
// after the provider has answered and every sequential post-plugin has
// accepted the response, and before the publishers (the cache) and the
// parallel observers (logging, tracing). A commit that fails refuses the
// response: its content is dropped and its usage kept, nothing publishes it,
// the observers see the error, and Process returns it for the handler to
// write. The provider is not called again.
//
// A refused, short-circuited or streamed request has no accepted response
// here, so commit does not run for it.
func (e *Engine) ProcessWithResponseCommit(ctx context.Context, rc *models.RequestContext, providerCall ProviderFunc, commit ResponseCommit) error {
	return e.process(ctx, rc, providerCall, nil, commit)
}

// ProcessWithCommits runs both a request-side commit (before provider dispatch)
// and a response-side commit (after sequential post-plugins accept the answer).
func (e *Engine) ProcessWithCommits(ctx context.Context, rc *models.RequestContext, providerCall ProviderFunc, reqCommit RequestCommit, respCommit ResponseCommit) error {
	return e.process(ctx, rc, providerCall, reqCommit, respCommit)
}

func (e *Engine) process(ctx context.Context, rc *models.RequestContext, providerCall ProviderFunc, reqCommit RequestCommit, commit ResponseCommit) error {
	// Admission ends before all pre-plugins (including rate consumption and
	// credit reserve), upstream dispatch, and post-plugin settlement/export.
	if rc.Flags.AdmissionDryRun != nil {
		return nil
	}
	models.LeaveBodyLine(ctx)
	attachInspection(ctx, rc)
	// Make the authoritative request context available to plugins without
	// copying correlation fields into client-visible metadata or changing the
	// context passed to the provider.
	pluginCtx := models.WithRequestContext(ctx, rc)
	boundFallback := rc.FallbackModel
	boundProvider := rc.Provider

	// Pre-plugins (always sequential — order matters for security gates).
	guardrailPolicyChecked := false
	for i, p := range e.plugins {
		if !guardrailPolicyChecked && p.Priority() > guardrailPolicyPriority {
			guardrailPolicyChecked = true
			if err := validateGuardrailPolicyHeader(rc); err != nil {
				rc.Flags.ShortCircuited = true
				rc.AddError(err)
				e.RunPostPlugins(ctx, rc)
				return err
			}
		}
		// A caller let in after its time ran out gets the timeout below. A
		// plugin from here on would refuse it for a body it cannot read in time.
		// The observers still see the request: the trace starts its span here.
		if p.Priority() >= guardrailPolicyPriority && ctx.Err() != nil && !isObserver(p) {
			continue
		}
		if p.Name() == "guardrails" {
			guardrailPolicyChecked = true
		}
		start := time.Now()
		result := p.ProcessRequest(pluginCtx, rc)
		elapsed := time.Since(start)
		rc.RecordTiming("pre_"+p.Name(), elapsed)

		if result.Error != nil {
			slog.Warn("pre-plugin error, short-circuiting",
				"plugin", p.Name(),
				"error", rc.RedactForLog(result.Error.Message),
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
				rc.FallbackUnbound = true
				if providerRefused && boundProvider != "" {
					rc.RefusedFallbackProvider = boundProvider
				}
				if next := e.nextAdmittedFallback(pluginCtx, rc, i, boundFallback, boundProvider); next != "" {
					rc.FallbackModel = next
					if rc.Request != nil {
						rc.Request.Model = rc.Model
					}
					rc.Provider = ""
					rc.Flags.FallbackUsed = false
					delete(rc.Metadata, "original_model")
					delete(rc.Metadata, "fallback_model")
				} else {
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

	if !guardrailPolicyChecked {
		if err := validateGuardrailPolicyHeader(rc); err != nil {
			rc.Flags.ShortCircuited = true
			rc.AddError(err)
			e.RunPostPlugins(ctx, rc)
			return err
		}
	}

	// Provider call
	if err := ctx.Err(); err != nil {
		ended := models.ErrEndedBeforeCall(ctx)
		if models.ShutdownError(ctx, err) != nil {
			rc.AddError(ended)
		} else {
			rc.Flags.Timeout = true
		}
		e.RunPostPlugins(ctx, rc)
		return ended
	}

	// Request-side commit step: runs only after all pre-plugins admit the
	// request and before provider dispatch.
	for _, p := range e.preCommit {
		start := time.Now()
		result := p.(PreCommit).CommitRequest(pluginCtx, rc)
		elapsed := time.Since(start)
		rc.RecordTiming("pre_commit_"+p.Name(), elapsed)

		if result.Error != nil {
			slog.Warn("pre-commit plugin error, short-circuiting",
				"plugin", p.Name(),
				"error", rc.RedactForLog(result.Error.Message),
				"request_id", rc.RequestID,
				"elapsed", elapsed,
			)
			rc.Flags.ShortCircuited = true
			rc.AddError(result.Error)
			e.RunPostPlugins(ctx, rc)
			return result.Error
		}
		if result.Action == ShortCircuit {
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
	if reqCommit != nil {
		start := time.Now()
		err := reqCommit(ctx, rc)
		rc.RecordTiming("pre_commit", time.Since(start))
		if err != nil {
			rc.Flags.ShortCircuited = true
			rc.AddError(err)
			e.RunPostPlugins(ctx, rc)
			return err
		}
	}

	start := time.Now()
	// Any HTTP request the provider call makes marks the request as sent to
	// a model (x-agentcc-dispatched), on every route.
	if err := providerCall(models.WithDispatchTrace(ctx), rc); err != nil {
		providerElapsed := time.Since(start)
		rc.AddTiming("provider", providerElapsed)
		models.RecordProviderLatency(ctx, providerElapsed)
		if cut := models.ShutdownError(ctx, err); cut != nil {
			err = cut
		}
		err = routing.BudgetHopError(rc, err)
		rc.AddError(err)
		slog.Warn("provider call failed",
			"request_id", rc.RequestID,
			"provider", rc.Provider,
			"model", rc.Model,
			"error", loggedError(rc, err),
			"elapsed", providerElapsed,
		)
		e.RunPostPlugins(ctx, rc)
		return err
	}
	providerElapsed := time.Since(start)
	rc.AddTiming("provider", providerElapsed)
	models.RecordProviderLatency(ctx, providerElapsed)

	// Post-plugins — skip for streaming requests; the stream handler
	// will call RunPostPlugins after the stream completes with final usage.
	if !rc.IsStream {
		if err := e.runPostPlugins(ctx, rc, commit); err != nil {
			return err
		}
	}
	return nil
}

// RunRequestPlugins runs the request stage of the plugins named, in
// priority order, and returns the first error, which it records on rc. It is
// for a handler that sends the request to the provider without Process (a
// video job), so the plugins named still refuse a request before the
// provider gets it: the auth plugin, which writes the key's identity the
// guardrail plugin reads, and the guardrail plugin. A plugin that
// short-circuits is passed over: such a handler has no answer to serve in
// place of the provider's. No post-plugin runs.
func (e *Engine) RunRequestPlugins(ctx context.Context, rc *models.RequestContext, names ...string) *models.APIError {
	if rc.Flags.AdmissionDryRun != nil {
		return nil
	}
	if e == nil {
		return nil
	}
	for _, p := range e.plugins {
		if !slices.Contains(names, p.Name()) {
			continue
		}
		start := time.Now()
		result := p.ProcessRequest(ctx, rc)
		rc.RecordTiming("pre_"+p.Name(), time.Since(start))
		if result.Error != nil {
			rc.AddError(result.Error)
			return result.Error
		}
		if apiErr := models.WithheldAnswerError(rc); apiErr != nil {
			return apiErr
		}
	}
	return nil
}

// RunResponsePlugins runs the response stage of the plugins named, in post
// order, and returns the first error, which it records on rc. It is for a
// handler that receives an answer outside Process (a background response's
// answer, refreshed on GET), so the plugins named still check that answer
// before it is served (the guardrail plugin's output checks), or book its cost
// once. No other plugin runs.
func (e *Engine) RunResponsePlugins(ctx context.Context, rc *models.RequestContext, names ...string) *models.APIError {
	if rc.Flags.AdmissionDryRun != nil {
		return nil
	}
	if e == nil {
		return nil
	}
	for _, p := range append(slices.Clone(e.postSequential), e.postParallel...) {
		if !slices.Contains(names, p.Name()) {
			continue
		}
		start := time.Now()
		result := p.ProcessResponse(ctx, rc)
		rc.RecordTiming("post_"+p.Name(), time.Since(start))
		if result.Error != nil {
			rc.AddError(result.Error)
			return result.Error
		}
		if apiErr := models.WithheldAnswerError(rc); apiErr != nil {
			return apiErr
		}
	}
	return nil
}

// CheckAccess runs the request-side checks of the AccessGate plugins, in
// priority order, and returns the first refusal. A handler that calls the
// provider without Process, such as a lifecycle read, calls it first so the
// caller is admitted or refused as Process would.
func (e *Engine) CheckAccess(ctx context.Context, rc *models.RequestContext) *models.APIError {
	if rc.Flags.AdmissionDryRun != nil {
		return nil
	}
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

// HasModelAdmission reports whether the RBAC plugin implementing ModelAdmission
// is registered on the engine.
func (e *Engine) HasModelAdmission() bool {
	if e == nil {
		return false
	}
	for _, p := range e.plugins {
		if p.Name() != "rbac" {
			continue
		}
		if _, ok := p.(ModelAdmission); ok {
			return true
		}
	}
	return false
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

// loggedError is what the failure log records. A decision vendor's error
// text can quote the content being judged, so decision calls log only the
// error code and status, as the request log and span do. A provider that
// cannot be reached fails with the URL it called, which can carry its key,
// so credentials are redacted from what is left: URL credentials, registered
// values, and the provider credentials recorded for this request, such as an
// org's own key, which an upstream's error text can quote back.
func loggedError(rc *models.RequestContext, err error) string {
	return models.RedactCredentials(rc.LoggedError(err))
}

// isProviderPrefixedModel reports whether upstream is simply model with its
// matching "<provider>/" prefix stripped, rather than an alias to another model.
func isProviderPrefixedModel(model, providerID, upstream string) bool {
	prefix, bare, ok := strings.Cut(model, "/")
	return ok && strings.EqualFold(prefix, providerID) && bare == upstream
}

// RunPostPlugins runs post-processing plugins with optimized execution:
//  1. Sequential plugins run first (in PostPriority order).
//  2. PostCommit plugins (the cache) publish the response, only when every
//     sequential plugin accepted it and the request recorded no error.
//  3. Parallel-safe plugins run concurrently after the others complete.
//  4. Plugins implementing SkipOnCacheHit are skipped on cache hits.
//
// Exported so that streaming handlers can call it after the stream completes,
// when rc.Response and usage data are populated.
//
// It returns the first error a sequential or publishing plugin reported: an
// output guardrail's block, which Process hands to the handler so a non-streamed
// response is refused instead of sent. The error is also recorded on rc, so
// the plugins after it, logging among them, see the request as refused. A
// streamed response is already sent, so its caller has nothing to refuse.
func (e *Engine) RunPostPlugins(ctx context.Context, rc *models.RequestContext) *models.APIError {
	return e.runPostPlugins(ctx, rc, nil)
}

// runPostPlugins is RunPostPlugins with the handler's optional response
// commit, which runs between the sequential plugins and the publishers.
func (e *Engine) runPostPlugins(ctx context.Context, rc *models.RequestContext, commit ResponseCommit) *models.APIError {
	// Includes direct streaming cleanup: no settlement, logging, metrics or spans.
	if rc.Flags.AdmissionDryRun != nil {
		return nil
	}
	if reason := models.MetadataValidationError(ctx); reason != "" {
		rc.Metadata["metadata_error"] = reason
	}
	attachInspection(ctx, rc)
	// Streaming handlers can invoke RunPostPlugins directly after Process returns,
	// so reattach RequestContext here as well.
	ctx = models.WithRequestContext(ctx, rc)

	isCacheHit := rc.Flags.CacheHit || (rc.Flags.ShortCircuited && strings.HasPrefix(rc.Metadata["cache_status"], "hit"))
	if rc.Response != nil || rc.EmbeddingResponse != nil || rc.ImageResponse != nil ||
		rc.TranscriptionResp != nil || rc.TranslationResp != nil || rc.RerankResponse != nil ||
		rc.SearchResponse != nil || rc.OCRResponse != nil || rc.DecisionResponse != nil {
		rc.Flags.ResponsePayloadObserved = true
	}
	// Snapshot provider counters before any policy can withdraw a response.
	if !isCacheHit {
		rc.CaptureProviderUsage()
	}
	var blocked *models.APIError
	var finalizers []func(bool)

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
		if result.FinalizeResponse != nil {
			finalizers = append(finalizers, result.FinalizeResponse)
		}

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

	// Phase 2: commit and publish a response every sequential plugin accepted.
	// A publisher such as the cache serves the response to later requests, so
	// it runs only after all the response-side checks, accounting included,
	// and after the handler's commit has succeeded.
	if commit != nil && blocked == nil && len(rc.Errors) == 0 {
		blocked = commitResponse(ctx, rc, commit)
	}
	accepted := blocked == nil && len(rc.Errors) == 0
	for i := range finalizers {
		idx := i
		if !accepted {
			idx = len(finalizers) - 1 - i
		}
		finalizers[idx](accepted)
	}
	if accepted {
		blocked = e.publish(ctx, rc, isCacheHit)
	}

	// Phase 3: Parallel post-plugins (logging, audit, metrics, alerting, otel).
	//
	// All of them read the same RequestContext, whose Metadata and Timings are
	// plain maps. Nothing may write to rc inside this window: a concurrent map
	// read and write is a Go runtime fatal, not a recoverable panic, and takes
	// the process down along with every in-flight request. Locking the writes
	// would not help either — the readers are unsynchronized by design, and the
	// race detector fires on read-versus-write regardless of which side holds a
	// mutex. So each goroutine times itself into its own slot, and the timings
	// are recorded once the window has closed and execution is serial again.
	//
	// The HTTP server's panic recovery does not cover these goroutines, so each
	// recovers its own plugin: an observer that panics loses its own record of
	// the request and nothing else.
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
			defer func() {
				if r := recover(); r != nil {
					slog.Error("post-plugin panic",
						"plugin", plug.Name(),
						"panic", r,
						"stack", string(debug.Stack()),
						"request_id", rc.RequestID,
					)
				}
			}()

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

// commitResponse runs the handler's commit once. When it fails, the response
// is refused the way an output guardrail's block refuses it: the content goes
// and the usage stays, since the provider billed the request and the
// sequential plugins have already counted it.
func commitResponse(ctx context.Context, rc *models.RequestContext, commit ResponseCommit) *models.APIError {
	start := time.Now()
	err := commit(ctx, rc)
	rc.RecordTiming("response_commit", time.Since(start))
	if err == nil {
		return nil
	}
	slog.Warn("response commit failed",
		"code", err.Code,
		"request_id", rc.RequestID,
	)
	rc.AddError(err)
	if rc.Response != nil {
		rc.Response = &models.ChatCompletionResponse{Model: rc.Response.Model, Usage: rc.Response.Usage}
	}
	return err
}

// publish runs the PostCommit plugins in order. Their errors are handled as a
// sequential plugin's are: recorded on rc, and the first one returned.
func (e *Engine) publish(ctx context.Context, rc *models.RequestContext, isCacheHit bool) *models.APIError {
	var blocked *models.APIError
	for _, p := range e.postCommit {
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
	return blocked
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

// ModelAdmission is an optional interface implemented by plugins that admit
// resolved or fallback models after the initial pre-plugin pass.
type ModelAdmission interface {
	AdmitModel(ctx context.Context, rc *models.RequestContext, model string) *models.APIError
}

// ProviderAdmission is an optional interface implemented by plugins that admit
// a resolved provider ID after the initial pre-plugin pass.
type ProviderAdmission interface {
	AdmitProvider(ctx context.Context, rc *models.RequestContext, provider string) *models.APIError
}

// AttemptHold is an optional interface implemented by plugins that hold a
// request's cost while it is in flight, to hold that of the attempt about to be
// sent, which can cost more than the one before it.
type AttemptHold interface {
	HoldAttempt(ctx context.Context, rc *models.RequestContext, kind models.AttemptKind, provider, model string) *models.APIError
}

// HoldAttempt runs the AttemptHold plugins for an attempt of kind, for model
// on provider (an empty model is the one the request names), and returns the
// first refusal.
func (e *Engine) HoldAttempt(ctx context.Context, rc *models.RequestContext, kind models.AttemptKind, provider, model string) *models.APIError {
	if e == nil {
		return nil
	}
	for _, p := range e.plugins {
		if hold, ok := p.(AttemptHold); ok {
			if err := hold.HoldAttempt(ctx, rc, kind, provider, model); err != nil {
				return err
			}
		}
	}
	return nil
}

// AdmitModel runs the ModelAdmission checks for model, in priority order, and
// returns the first refusal.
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
// order, and returns the first refusal.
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
