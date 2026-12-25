package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/scheduled"
)

// Replay only chat options. Credentials, proxy headers and async submission
// headers are never copied from the submitting request.
func scheduledReplayHeaders(r *http.Request) map[string]string {
	var headers map[string]string
	for _, name := range []string{
		"x-agentcc-metadata", "x-agentcc-session-id", "X-Guardrail-Policy", "x-agentcc-provider-lock",
		"x-agentcc-cache-ttl", "x-agentcc-cache-namespace", "x-agentcc-cache-force-refresh",
		"Cache-Control", "x-agentcc-timeout", "x-agentcc-request-timeout",
	} {
		if v := r.Header.Get(name); v != "" {
			if headers == nil {
				headers = make(map[string]string)
			}
			headers[name] = v
		}
	}
	return headers
}

// executionKey is used for routing decisions that precede the auth plugin.
func (h *Handlers) executionKey(ctx context.Context, rc *models.RequestContext) *auth.APIKey {
	if key := auth.ScheduledKey(ctx); key != nil {
		return key
	}
	return h.lookupRequestKey(rc)
}

// scheduledCurrentKey returns the submitting key as it is now, read again from
// the key store, for a scheduled replay. Updates and revocations replace the
// key object, so the copy bound at the start of the run is never used to
// decide what may be sent. The refusal is set when the key is gone, is no
// longer the bound identity (id, hash, organization) or is not active: the job
// is refused as not authorized and nothing is sent. Both are nil for ordinary
// requests.
func scheduledCurrentKey(ctx context.Context) (*auth.APIKey, *models.APIError) {
	k, bound := auth.CurrentScheduledKey(ctx)
	if !bound {
		return nil, nil
	}
	if k == nil {
		return nil, models.ErrForbidden(scheduled.ErrNotAuthorized.Error())
	}
	return k, nil
}

// Check the logical request, the destination provider and the model actually
// sent, before anything is sent, against the submitting key as it is now. The
// sent model must be granted itself (including any routing, conditional or
// failover model_override), or be the logical model (or a granted fallback's
// logical model) with its matching provider prefix stripped. Nothing is
// inferred from FallbackUsed.
func scheduledScopeRefusal(ctx context.Context, rc *models.RequestContext) *models.APIError {
	k, refusal := scheduledCurrentKey(ctx)
	if refusal != nil {
		return refusal
	}
	if k == nil {
		return nil
	}
	if !k.CanAccessModel(rc.Model) || !k.CanAccessProvider(rc.Provider) {
		return models.ErrForbidden(scheduled.ErrNotAuthorized.Error())
	}
	sent := rc.Request.Model
	// Routing also strips a provider prefix before sending the very same
	// model upstream; that is not a different model.
	if isProviderPrefixedModel(rc.Model, rc.Provider, sent) {
		return nil
	}
	if o := rc.Flags.UpstreamOverride; o.Logical != "" && o.Upstream == sent {
		if !k.CanAccessModel(o.Logical) {
			return models.ErrForbidden(scheduled.ErrNotAuthorized.Error())
		}
		if isProviderPrefixedModel(o.Logical, rc.Provider, sent) {
			return nil
		}
	}
	if k.CanAccessModel(sent) {
		return nil
	}
	return models.ErrForbidden(scheduled.ErrNotAuthorized.Error())
}

// scheduledGroupDenies reports whether the model access groups of k, a
// scheduled job's key as it is now, deny model, checked as the chat handler
// checks a key's groups. A key without groups, or a gateway without access
// groups, denies nothing.
func (h *Handlers) scheduledGroupDenies(k *auth.APIKey, model string) bool {
	if k == nil || !h.accessGroupChecker.IsEnabled() {
		return false
	}
	groups := splitCSV(k.Metadata["access_groups"])
	if len(groups) == 0 {
		return false
	}
	_, allowed := h.accessGroupChecker.Check(model, groups)
	return !allowed
}

func scheduledAccessGroupModel(rc *models.RequestContext) string {
	if rc.Flags.AccessGroupModel != "" {
		return rc.Flags.AccessGroupModel
	}
	return rc.Model
}

type scheduledGroupCheck func(*auth.APIKey) bool

func (h *Handlers) scheduledGroupsFor(logical string) scheduledGroupCheck {
	return func(k *auth.APIKey) bool { return h.scheduledGroupDenies(k, logical) }
}

type scheduledTargetGroupKey struct{}

type scheduledTargetGroupContext struct {
	requestedDenies scheduledGroupCheck
	fallbackModel   string
	fallbackDenies  scheduledGroupCheck
}

// Routing targets serve the same logical request. Carry its pre-complexity
// model check (and any bound resolution-time fallback check) into target
// admission, reading the key anew for each target.
func (h *Handlers) withScheduledTargetGroups(ctx context.Context, rc *models.RequestContext) context.Context {
	if auth.ScheduledKey(ctx) == nil {
		return ctx
	}
	g := scheduledTargetGroupContext{
		requestedDenies: h.scheduledGroupsFor(scheduledAccessGroupModel(rc)),
	}
	if fb := rc.Flags.FallbackAccessGroupModel; fb != "" {
		g.fallbackModel = fb
		g.fallbackDenies = h.scheduledGroupsFor(fb)
	}
	return context.WithValue(ctx, scheduledTargetGroupKey{}, g)
}

// scheduledDispatchRefusal is checked before every provider call of a
// scheduled replay, the retry of a target included: scheduledScopeRefusal,
// and the submitting key's current model access groups for both the model
// checked before complexity routing and any selected model fallback. It is
// nil for ordinary requests.
func (h *Handlers) scheduledDispatchRefusal(ctx context.Context, rc *models.RequestContext) *models.APIError {
	k, refusal := scheduledCurrentKey(ctx)
	if refusal != nil {
		return refusal
	}
	if k == nil {
		return nil
	}
	fallback := rc.Flags.FallbackAccessGroupModel
	if h.scheduledGroupDenies(k, scheduledAccessGroupModel(rc)) || (fallback != "" && h.scheduledGroupDenies(k, fallback)) {
		return models.ErrForbidden(scheduled.ErrNotAuthorized.Error())
	}
	return scheduledScopeRefusal(ctx, rc)
}

// scheduledUpstreamError records, for a scheduled replay, that a 401 or 403
// returned by a provider call is the provider's answer. Adapters map a
// vendor's authentication or permission error onto the gateway's own error
// types without recording the upstream status, and without it the job would
// be recorded as not authorized, a refusal of its own key. Any other error,
// and every error of an ordinary request, is returned unchanged.
func scheduledUpstreamError(ctx context.Context, err error) error {
	apiErr, ok := err.(*models.APIError)
	if !ok || apiErr.UpstreamStatus > 0 || !isScheduledReplay(ctx) ||
		(apiErr.Status != http.StatusUnauthorized && apiErr.Status != http.StatusForbidden) {
		return err
	}
	marked := *apiErr
	marked.UpstreamStatus = apiErr.Status
	return &marked
}

// scheduledRequestedModelRefusal checks the submitting key, read anew, against
// the requested model and its access groups. If the key is gone, inactive, or
// no longer grants the requested model, neither the requested model nor any
// fallback candidate can serve the job, so the run ends as not authorized.
func (h *Handlers) scheduledRequestedModelRefusal(ctx context.Context, rc *models.RequestContext) *models.APIError {
	k, refusal := scheduledCurrentKey(ctx)
	if refusal != nil {
		return refusal
	}
	if k == nil {
		return nil
	}
	if !k.CanAccessModel(rc.Model) || h.scheduledGroupDenies(k, scheduledAccessGroupModel(rc)) {
		return models.ErrForbidden(scheduled.ErrNotAuthorized.Error())
	}
	return nil
}

// scheduledCandidateRefusal checks a resolved model-fallback candidate before
// selection or dispatch. The current key must still grant the requested model
// (its model list and access groups) as well as the candidate's provider,
// logical or upstream model name, and access group. It is nil for a granted
// candidate or an ordinary request.
//
// A refused candidate is skipped, not the job, unless the second result (stop)
// is true: then the key itself is gone, changed, inactive, or no longer grants
// the requested model, so no candidate may be sent and the caller ends the run
// with the refusal.
func (h *Handlers) scheduledCandidateRefusal(ctx context.Context, rc *models.RequestContext, logical, sent, provider string) (*models.APIError, bool) {
	k, refusal := scheduledCurrentKey(ctx)
	if refusal != nil {
		return refusal, true
	}
	if k == nil {
		return nil, false
	}
	if !k.CanAccessModel(rc.Model) || h.scheduledGroupDenies(k, scheduledAccessGroupModel(rc)) {
		return models.ErrForbidden(scheduled.ErrNotAuthorized.Error()), true
	}
	if !h.scheduledGroupDenies(k, logical) && (k.CanAccessModel(logical) || k.CanAccessModel(sent)) && k.CanAccessProvider(provider) {
		return nil, false
	}
	return models.ErrForbidden(scheduled.ErrNotAuthorized.Error()), false
}

// scheduledTargetAdmission rejects the request if its key is no longer valid
// or its groups deny the requested model: switching providers cannot restore
// that grant. A target outside the key's model or provider list, or one
// without a model override that would inherit a bound fallback whose grant is
// gone, is skipped so an authorized target of the requested model can still
// serve.
func scheduledTargetAdmission(ctx context.Context, model, id, modelOverride string) error {
	k, refusal := scheduledCurrentKey(ctx)
	if refusal != nil {
		return routing.RejectDispatch(refusal)
	}
	if k == nil {
		return nil
	}
	groups, ok := ctx.Value(scheduledTargetGroupKey{}).(scheduledTargetGroupContext)
	if !ok || groups.requestedDenies == nil || groups.requestedDenies(k) || !k.CanAccessModel(model) {
		return routing.RejectDispatch(models.ErrForbidden(scheduled.ErrNotAuthorized.Error()))
	}
	if !k.CanAccessProvider(id) {
		return routing.ExcludeTarget(routing.RejectDispatch(models.ErrForbidden(scheduled.ErrNotAuthorized.Error())))
	}
	if modelOverride == "" && groups.fallbackModel != "" &&
		((groups.fallbackDenies != nil && groups.fallbackDenies(k)) || !k.CanAccessModel(groups.fallbackModel)) {
		return routing.ExcludeTarget(routing.RejectDispatch(models.ErrForbidden(scheduled.ErrNotAuthorized.Error())))
	}
	return nil
}

// scheduledExcludedTargets returns, for a scheduled replay, the providers of
// model's routing targets that scheduledTargetAdmission excludes because the
// key, as it is now, does not grant them, so that the routing strategy picks
// only among targets the key grants. An invalid key or loss of the requested
// model's group grant stops the walk with a refusal; an excluded target is never
// an error here (see scheduledResolutionRefused). Both are nil for ordinary
// requests and when registry has no router.
func scheduledExcludedTargets(ctx context.Context, registry *providers.Registry, model string) (map[string]bool, error) {
	if registry == nil || auth.ScheduledKey(ctx) == nil {
		return nil, nil
	}
	return registry.ExcludeTargets(model, func(id string) error {
		return scheduledTargetAdmission(ctx, model, id, "")
	})
}

// scheduledResolutionRefused reports whether a scheduled replay whose routing
// excluded the targets in excluded must be refused as not authorized because
// the resolution of its model with nothing excluded (what an unrestricted
// request gets), described by u, would have gone to an excluded provider: its
// routing pick could land only on excluded targets, or it could land on none
// and the model map's provider for the model is excluded. It is then refused
// exactly where an unrestricted resolution would have picked a provider the
// key does not grant, which the handler's own provider check refuses.
// Otherwise (nothing excluded, a granted target that could be picked, or no
// target to pick and no excluded model-map provider) it is false, and
// resolution, model fallbacks and errors go on as they would without the
// exclusions. The caller takes u from the same read of the targets and their
// health as the restricted resolution (Registry.ResolveForScopeWithUnrestricted),
// so a health change in between cannot make the two disagree.
func scheduledResolutionRefused(u providers.Unrestricted, excluded map[string]bool) bool {
	if len(excluded) == 0 {
		return false
	}
	if len(u.Picks) > 0 {
		for _, id := range u.Picks {
			if !excluded[id] {
				return false
			}
		}
		return true
	}
	return u.Lookup != "" && excluded[u.Lookup]
}

// isScheduledReplay reports whether ctx is a scheduled job's in-process
// replay, with a bound key or (in a deployment without key authentication)
// without one. Nothing a caller sends can set it.
func isScheduledReplay(ctx context.Context) bool {
	_, replay := ctx.Value(scheduledDispatchKey{}).(*atomic.Bool)
	return replay || auth.ScheduledKey(ctx) != nil
}

// keepsModelMapProvider reports whether provider failover must leave rc's
// resolved provider in place and dispatch to it directly: a scheduled replay
// whose model has routing targets but was resolved to the model map's
// provider because no target could be picked (the key's exclusions aside).
// A failover traversal would re-pick only among those targets, where
// resolution found none, and fail as unavailable without ever trying the
// provider the job was accepted for. Dispatch still checks that provider
// against the key as it is then. Live requests are unchanged.
func keepsModelMapProvider(ctx context.Context, rc *models.RequestContext) bool {
	return rc.Flags.ModelMapLookup && isScheduledReplay(ctx)
}

// scheduledDispatchKey holds, for one replay, whether a provider call started.
type scheduledDispatchKey struct{}

// markScheduledDispatch records that the replay in ctx is about to call a
// provider. After that a panic cannot tell whether the call completed upstream.
func markScheduledDispatch(ctx context.Context) {
	if sent, ok := ctx.Value(scheduledDispatchKey{}).(*atomic.Bool); ok {
		sent.Store(true)
	}
}

// scheduledToolRefusalKey holds, for one replay, the gateway's own tool
// refusal (models.ErrToolRefusal) that a provider call returned, as an
// *atomic.Pointer[models.APIError]. The marker is not part of the HTTP answer,
// so it reaches the executor only in process.
type scheduledToolRefusalKey struct{}

// recordScheduledToolRefusal keeps err's marked tool refusal for the replay in
// ctx. It does nothing for an ordinary request or for any other error.
func recordScheduledToolRefusal(ctx context.Context, err error) {
	slot, ok := ctx.Value(scheduledToolRefusalKey{}).(*atomic.Pointer[models.APIError])
	if !ok {
		return
	}
	var apiErr *models.APIError
	if errors.As(err, &apiErr) && apiErr.IsToolRefusal() {
		slot.Store(apiErr)
	}
}

// scheduledToolRefusalError is a replay's answer when the gateway refused the
// request's tool settings before any upstream call. Its text is the fixed
// status line of any other failed completion, so no provider or request text
// reaches the job; Unwrap gives the scheduler the marked refusal, which it
// does not re-queue because every attempt would be refused the same way.
type scheduledToolRefusalError struct{ refusal *models.APIError }

func (e *scheduledToolRefusalError) Error() string {
	return fmt.Sprintf("scheduled completion failed with status %d", http.StatusBadRequest)
}

func (e *scheduledToolRefusalError) Unwrap() error { return e.refusal }

// replayScheduled runs the in-process request. The scheduler's workers have no
// recover of their own, so a panic here would take the gateway down: it becomes
// an error that carries nothing of the panic value. Before any provider call it
// is retryable; after one it is terminal, so a call that may have completed
// upstream is not repeated.
func (s *Server) replayScheduled(w http.ResponseWriter, r *http.Request) (err error) {
	defer func() {
		if rec := recover(); rec != nil {
			slog.Error("scheduled: replay panicked", "type", fmt.Sprintf("%T", rec))
			if sent, ok := r.Context().Value(scheduledDispatchKey{}).(*atomic.Bool); ok && sent.Load() {
				err = scheduled.ErrOutcomeUnknown
				return
			}
			err = errors.New("scheduled execution failed unexpectedly")
		}
	}()
	middleware.RequestID(s.router).ServeHTTP(w, r)
	return nil
}

// scheduledRefusal classifies a 401/403 or a no-retry answer. "Not authorized"
// is only the gateway's own key and identity refusal; a guardrail block, an
// upstream refusal or any other policy gate is "refused by policy". Both are
// terminal.
func scheduledRefusal(w *httptest.ResponseRecorder) error {
	if w.Header().Get("x-agentcc-upstream-status") != "" {
		return scheduled.ErrRefusedByPolicy // the vendor's answer, not the gateway's
	}
	var body models.ErrorResponse
	if json.Unmarshal(w.Body.Bytes(), &body) != nil {
		return scheduled.ErrRefusedByPolicy
	}
	e := body.Error
	switch {
	case e.Type == models.ErrTypeAuthentication:
		return scheduled.ErrNotAuthorized
	case e.Type == models.ErrTypePermission && (e.Message == scheduled.ErrNotAuthorized.Error() ||
		strings.HasPrefix(e.Message, "API key ") || strings.HasPrefix(e.Message, "Inspection principal ") ||
		strings.HasPrefix(e.Message, "Access denied: IP address") || e.Message == "Client IP address could not be determined"):
		return scheduled.ErrNotAuthorized
	}
	return scheduled.ErrRefusedByPolicy
}

// scheduledGuardrailUnavailable reports whether w holds the gateway's
// guardrail_unavailable answer, a 503: a guardrail that could not run, not a
// decision about the request.
func scheduledGuardrailUnavailable(w *httptest.ResponseRecorder) bool {
	if w.Code != http.StatusServiceUnavailable {
		return false
	}
	var body models.ErrorResponse
	return json.Unmarshal(w.Body.Bytes(), &body) == nil && body.Error.Code == "guardrail_unavailable"
}

func (s *Server) executeScheduled(job *scheduled.ScheduledJob) (json.RawMessage, error) {
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Minute)
	defer cancel()
	h := s.handlers
	if h.keyStore == nil {
		if h.asyncKeyRequired || job.Principal != "local" || job.Submitter != (auth.ScheduledIdentity{}) {
			return nil, scheduled.ErrNotAuthorized
		}
	} else {
		if job.Principal != storedJobPrincipal(job.Submitter.KeyID, job.Submitter.OrgID) {
			return nil, scheduled.ErrNotAuthorized
		}
		if h.engine == nil {
			return nil, scheduled.ErrNotAuthorized
		}
		gate, _ := h.engine.Plugin("auth").(*authplugin.Plugin)
		if !gate.Authenticates(h.keyStore) {
			return nil, scheduled.ErrNotAuthorized
		}
		var ok bool
		ctx, ok = h.keyStore.BindScheduledKey(ctx, job.Submitter)
		if !ok {
			return nil, scheduled.ErrNotAuthorized
		}
	}

	// Force a single response without projecting the messages into Go structs:
	// chat's inspection boundary must still see unknown fields on the wire.
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(job.Request, &fields); err != nil || fields == nil {
		return nil, errors.New("invalid scheduled request")
	}
	for name := range fields {
		if strings.EqualFold(name, "stream") || strings.EqualFold(name, "stream_options") {
			delete(fields, name)
		}
	}
	// A map has no order: name the metadata that counted when the job was submitted.
	if metadata := models.FieldValue(job.Request, "metadata"); metadata != nil {
		fields["metadata"] = metadata
	}
	body, err := json.Marshal(fields)
	if err != nil {
		return nil, errors.New("invalid scheduled request")
	}
	dispatched := new(atomic.Bool)
	ctx = context.WithValue(ctx, scheduledDispatchKey{}, dispatched)
	toolRefusal := new(atomic.Pointer[models.APIError])
	ctx = context.WithValue(ctx, scheduledToolRefusalKey{}, toolRefusal)
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(body)).WithContext(ctx)
	// No proxy headers are replayed. The transport peer for this in-process
	// request is the address already extracted at submission, even if empty.
	r.RemoteAddr = job.ClientIP
	r.Header.Set("Content-Type", "application/json")
	for name, v := range job.Headers {
		r.Header.Set(name, v)
	}
	w := httptest.NewRecorder()
	if err := s.replayScheduled(w, r); err != nil {
		return nil, err
	}
	if w.Header().Get("x-should-retry") == "false" {
		// A guardrail that could not run before any provider call refused
		// nothing that was sent: the next attempt may find it available.
		if !dispatched.Load() && scheduledGuardrailUnavailable(w) {
			return nil, fmt.Errorf("scheduled completion failed with status %d", w.Code)
		}
		return nil, scheduledRefusal(w) // a policy gate refused release; do not repeat the call
	}
	// The gateway refused the tool settings itself, before any upstream call:
	// the scheduler sees the marked refusal and does not re-queue the job. An
	// upstream 400 with the same code leaves the slot empty and is retried.
	if w.Code == http.StatusBadRequest {
		if marked := toolRefusal.Load(); marked != nil {
			return nil, &scheduledToolRefusalError{refusal: marked}
		}
		// Preserve a local metadata refusal for the scheduler's permanent-error
		// handling. A provider's identically coded response is not this refusal.
		if !dispatched.Load() {
			var refusal models.ErrorResponse
			if json.Unmarshal(w.Body.Bytes(), &refusal) == nil && refusal.Error.Code == "metadata_required" {
				return nil, &models.APIError{Status: w.Code, Type: refusal.Error.Type, Code: refusal.Error.Code, Message: refusal.Error.Message, Param: refusal.Error.Param}
			}
		}
	}
	switch w.Code {
	case http.StatusUnauthorized, http.StatusForbidden:
		return nil, scheduledRefusal(w)
	case http.StatusOK:
		if json.Valid(w.Body.Bytes()) {
			return json.RawMessage(w.Body.Bytes()), nil
		}
		return nil, errors.New("invalid scheduled response")
	default:
		if us := w.Header().Get("x-agentcc-upstream-status"); us == "401" || us == "403" {
			return nil, scheduledRefusal(w)
		}
		if w.Code == http.StatusBadGateway {
			var errBody models.ErrorResponse
			if json.Unmarshal(w.Body.Bytes(), &errBody) == nil && (errBody.Error.Code == "provider_auth_failed" || errBody.Error.Code == "provider_401" || errBody.Error.Code == "provider_403") {
				return nil, scheduled.ErrRefusedByPolicy
			}
		}
		// Never copy a provider's free-form error into the job or scheduler log.
		return nil, fmt.Errorf("scheduled completion failed with status %d", w.Code)
	}
}
