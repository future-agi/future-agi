package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"slices"
	"strconv"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/responses"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	responseStoreRetryBudget    = 250 * time.Millisecond
	responseStoreMaxAttempts    = 3
	responseStoreInitialBackoff = 25 * time.Millisecond
	keptResponseWait            = time.Second
)

type responseContinuation struct {
	binding         string
	providerID      string
	store           bool
	retriever       providers.ResponsesRetriever
	providerSecrets []string
	recordID        *sync.Once // a stream's ID is written to Redis once
	payer           []byte     // who pays for a background answer (backgroundPayer)
}

// extractPreviousResponseID reads the exact "previous_response_id" JSON field
// from a Responses request body (never matching case-variant keys).
func extractPreviousResponseID(body []byte) (string, *models.APIError) {
	var fields map[string]json.RawMessage
	if json.Unmarshal(body, &fields) != nil {
		return "", nil
	}
	raw, ok := fields["previous_response_id"]
	if !ok {
		return "", nil
	}
	var previous string
	if json.Unmarshal(raw, &previous) != nil {
		return "", models.ErrBadRequest("invalid_previous_response_id", "previous_response_id must be a string")
	}
	return previous, nil
}

// resolveContinuationTarget returns the provider, and its ID, that created the
// response a /v1/responses request names in previous_response_id, so
// multi-target load balancing does not pick a different target and fail with
// 404. Unknown, expired, deleted, or foreign IDs still return 404; if the
// creating provider is no longer available, a clear 503 error is returned. A
// response recorded without its provider has none, and no error.
func (h *Handlers) resolveContinuationTarget(
	ctx context.Context,
	orgID string,
	orgCfg *tenant.OrgConfig,
	ownerOrgID string,
	previousID string,
) (providers.Provider, string, *models.APIError) {
	if h.responsesStore == nil {
		return nil, "", models.ErrNotFound("response_not_found", "Response not found")
	}
	providerID, continuationBinding, found, err := h.responsesStore.ContinuationMetaErr(previousID, ownerOrgID)
	if err != nil {
		return nil, "", storeUnavailableAPIError("responses", err)
	}
	if !found {
		return nil, "", models.ErrNotFound("response_not_found", "Response not found")
	}
	if providerID == "" {
		return nil, "", nil
	}

	var candidate providers.Provider
	matchesBinding := func(p providers.Provider) bool {
		if continuationBinding == "" {
			return true
		}
		bound, ok := p.(providers.ResponsesBindingProvider)
		return ok && bound.ResponsesBinding(ctx) == continuationBinding
	}
	if orgCfg != nil && orgID != "" && h.orgProviderCache != nil {
		if own, err := h.orgProviderOverride(orgID, orgCfg, providerID); err == nil && own != nil {
			if _, ok := own.(providers.ResponsesProvider); ok {
				candidate = own
			}
		}
	}
	if h.registry != nil {
		if global, ok := h.registry.GetProvider(providerID); ok {
			if _, ok := global.(providers.ResponsesProvider); ok {
				if candidate == nil || (!matchesBinding(candidate) && matchesBinding(global)) {
					candidate = global
				}
			}
		}
	}
	if candidate == nil {
		return nil, "", models.ErrServiceUnavailable(fmt.Sprintf(
			"The provider %q that created previous_response_id is no longer available",
			providerID,
		))
	}
	return candidate, providerID, nil
}

// createdResponse reports whether p, with the credential it has now, created
// response id of ownerOrgID, and so can continue it.
func (h *Handlers) createdResponse(ctx context.Context, p providers.Provider, id, ownerOrgID string) (bool, error) {
	bound, ok := p.(providers.ResponsesBindingProvider)
	if !ok || h.responsesStore == nil {
		return false, nil
	}
	return h.responsesStore.CanContinueErr(id, ownerOrgID, bound.ResponsesBinding(ctx))
}

// resolveResponsesAccount is resolveAccountPoolProviderWithErr for a Responses
// request that continues previousID ("" for none): the account that created that
// response goes before the others.
func (h *Handlers) resolveResponsesAccount(ctx context.Context, rc *models.RequestContext, orgID, model, previousID, ownerOrgID string) (providers.Provider, string, bool, error) {
	if previousID != "" {
		var storeErr error
		p, upstream, ok, _ := h.resolveAccountPoolProviderExcluding(ctx, rc, orgID, model, nil, func(sel *accountpool.SelectedAccount) bool {
			if storeErr != nil {
				return false // the store does not answer: ask it once, not for each account
			}
			p, err := buildAccountPoolProviderWithOptions(h.orgProviderCache, h.copilotPoolCache, sel.Account.WorkspaceID, sel, sel.Credentials.ActiveSecret(), h.allowConfigBaseURLForOAuth)
			if err != nil {
				return false
			}
			var created bool
			created, storeErr = h.createdResponse(ctx, p, previousID, ownerOrgID)
			return created
		})
		if ok {
			return p, upstream, true, nil
		}
	}
	return h.resolveAccountPoolProviderWithErr(ctx, rc, orgID, model)
}

// moveToCreator moves a request that was routed to another provider to pinned,
// the provider providerID that created the response it continues, and returns
// the model to send there: the id the org registered for its own provider, or
// the one that the model's routing target names for the gateway's. What the
// first route wrote on rc goes. ok is false, and rc as it was, when providerID
// does not serve the model for this key.
func (h *Handlers) moveToCreator(ctx context.Context, rc *models.RequestContext, orgID string, orgCfg *tenant.OrgConfig, pinned providers.Provider, providerID string) (sent string, ok bool) {
	own := providers.IsOrgInstance(pinned, orgID)
	var host, override string
	listed := false
	if own {
		host, listed = orgProviderListing(orgCfg.Providers[providerID], providerID, rc.Model)
	}
	if !listed {
		if override, ok = h.gatewayTargetModel(ctx, rc, providerID); !ok {
			return "", false
		}
	}

	h.releaseAccountPoolReservation(rc)
	for _, key := range []string{
		"account_pool_id", "account_pool_scope", "account_pool_workspace_id", metaAccountPoolModel,
		"billing_mode", "managed_model", "org_provider", "org_provider_model_match", metaOrgUpstreamModel,
		"routing_strategy", "routing_rule", routing.RouteReasonConditional, "model_map_matched", "model_map_provider",
	} {
		rc.DeleteMetadata(key)
	}
	rc.RoutedModel, rc.RoutedSent = "", ""
	rc.Flags.UpstreamOverride = models.UpstreamOverride{}
	rc.Provider = providerID
	if own {
		rc.Metadata["billing_mode"] = billingBYOK
	}
	switch {
	case listed:
		rc.Metadata["org_provider_model_match"] = rc.Model
		noteOrgUpstreamModel(rc, rc.Model, host)
		return passThroughModel(rc, rc.Model), true
	case override != "":
		noteRoutedModel(rc, providerID, rc.Model, override)
		return override, true
	}
	return rc.Model, true
}

// gatewayTargetModel reports whether the gateway's provider providerID serves
// rc.Model, as one of its routing targets or because it lists it, for a key
// that may use the gateway's providers, and returns the target's
// model_override.
func (h *Handlers) gatewayTargetModel(ctx context.Context, rc *models.RequestContext, providerID string) (override string, ok bool) {
	if h.registry == nil || h.orgProvidersOnly(ctx, rc) {
		return "", false
	}
	if router := h.registry.Router(); router != nil {
		for _, target := range router.Snapshot(rc.Model).Targets() {
			if target.ProviderID == providerID {
				return target.ModelOverride, true
			}
		}
	}
	return "", slices.Contains(h.registry.ProvidersFor(rc.Model), providerID)
}

// prepareResponseContinuation runs after pre-plugins and native admission, on
// the exact body and credential context about to be dispatched. An upstream ID
// is not authority: it must have been created here by the authenticated org on
// the same upstream binding. Unknown, expired, deleted and foreign IDs all give
// the same refusal, including when storage/binding support is unavailable.
func (h *Handlers) prepareResponseContinuation(ctx context.Context, rp providers.ResponsesProvider, body []byte, ownerOrgID string, forceNoStore bool) (responseContinuation, *models.APIError) {
	c := responseContinuation{store: !forceNoStore, recordID: new(sync.Once)}
	if bound, ok := rp.(providers.ResponsesBindingProvider); ok {
		c.binding = bound.ResponsesBinding(ctx)
	}
	// Use exact JSON field names, not encoding/json's case-insensitive struct
	// matching: an uppercase lookalike must not hide the reference on the wire.
	var fields map[string]json.RawMessage
	if json.Unmarshal(body, &fields) != nil {
		return c, models.ErrBadRequest("invalid_json", "Invalid Responses request")
	}
	if raw, ok := fields["store"]; ok {
		var store *bool
		if json.Unmarshal(raw, &store) != nil {
			return c, models.ErrBadRequest("invalid_store", "store must be a boolean")
		}
		if store != nil && !forceNoStore {
			c.store = *store
		}
	}
	var previous string
	if raw, ok := fields["previous_response_id"]; ok {
		if json.Unmarshal(raw, &previous) != nil {
			return c, models.ErrBadRequest("invalid_previous_response_id", "previous_response_id must be a string")
		}
	}
	if previous != "" {
		var known bool
		if h.responsesStore != nil {
			var err error
			if known, err = h.responsesStore.CanContinueErr(previous, ownerOrgID, c.binding); err != nil {
				return c, storeUnavailableAPIError("responses", err)
			}
		}
		if !known {
			return c, models.ErrNotFound("response_not_found", "Response not found")
		}
	}
	return c, nil
}

// keptResponse is the body of response id as the gateway keeps it for ownerOrgID, or
// nil. The body of a streamed answer is kept a moment after its last event, when the
// checks on it are through, and a quick client continues it before: one that is on
// its way is waited for.
func (h *Handlers) keptResponse(ctx context.Context, rp providers.ResponsesProvider, id, ownerOrgID string) []byte {
	if h.responsesStore == nil {
		return nil
	}
	binding := ""
	if bound, ok := rp.(providers.ResponsesBindingProvider); ok {
		binding = bound.ResponsesBinding(ctx)
	}
	for until := time.Now().Add(keptResponseWait); ; {
		if kept := h.responsesStore.Get(id, ownerOrgID); kept != nil {
			return kept.Body
		}
		if time.Now().After(until) || !h.responsesStore.CanContinue(id, ownerOrgID, binding) {
			return nil
		}
		select {
		case <-ctx.Done():
			return nil
		case <-time.After(20 * time.Millisecond):
		}
	}
}

// refuseContinuation is a refusal of prepareResponseContinuation as the error
// of its dispatch. A shared store that does not answer is no provider's failure
// and is the same for every target.
func refuseContinuation(refusal *models.APIError) error {
	if refusal.Status == http.StatusServiceUnavailable {
		return routing.RejectDispatch(refusal)
	}
	return refusal
}

// storedRefresh returns the call that reads a stored response's answer from its
// origin, or nil when the answer is final. A response read from Redis names its
// provider only: the org's current configuration of that provider is asked, or
// the gateway's own, whichever is still the upstream, with the credential, that
// made the response. An answer that can no longer be read is refused, not shown
// as pending.
func (h *Handlers) storedRefresh(ctx context.Context, stored *responses.StoredResponse) (func(context.Context) ([]byte, error), *models.APIError) {
	if stored.Refresh != nil || !stored.Pending {
		return stored.Refresh, nil
	}
	refresh := func(p providers.Provider, secrets ...string) func(context.Context) ([]byte, error) {
		bound, ok := p.(providers.ResponsesBindingProvider)
		if !ok || stored.ContinuationBinding == "" || bound.ResponsesBinding(ctx) != stored.ContinuationBinding {
			return nil
		}
		retriever, ok := p.(providers.ResponsesRetriever)
		if !ok {
			return nil
		}
		return h.responseRefresh(responseContinuation{store: true, retriever: retriever, providerSecrets: secrets}, stored.ID)
	}
	if h.tenantStore != nil {
		orgCfg := h.tenantStore.Get(stored.OrgID)
		own, err := h.orgProviderOverride(stored.OrgID, orgCfg, stored.ProviderID)
		if err != nil {
			slog.Warn("responses: an organization's provider cannot be built to read a background response", "org_id", stored.OrgID, "provider", stored.ProviderID, "error", err)
		} else if own != nil {
			if call := refresh(own, orgCfg.Providers[stored.ProviderID].APIKey); call != nil {
				return call, nil
			}
		}
	}
	if h.registry != nil {
		if p, ok := h.registry.GetProvider(stored.ProviderID); ok {
			if call := refresh(p); call != nil {
				return call, nil
			}
		}
	}
	return nil, errBackgroundOriginChanged()
}

func errBackgroundOriginChanged() *models.APIError {
	return &models.APIError{
		Status:  http.StatusConflict,
		Type:    models.ErrTypeInvalidRequest,
		Code:    "response_provider_changed",
		Message: "This background response cannot be retrieved: the key or the settings of the provider that created it have changed. Send the request again.",
	}
}

// responseRefresh reads response id from the provider that created it. It
// retains only that provider and its secrets, never a request context or
// routing state that may change before a later GET.
func (h *Handlers) responseRefresh(c responseContinuation, id string) func(context.Context) ([]byte, error) {
	c.providerSecrets = append([]string(nil), c.providerSecrets...)
	return func(ctx context.Context) ([]byte, error) {
		body, _, err := c.retriever.GetResponse(ctx, id)
		if err != nil {
			return nil, err
		}
		return h.echoKeptResponse(redactResponsesBodyWithSecrets(body, c.providerSecrets...), c), nil
	}
}

// rememberResponse records only IDs received from a successful upstream call.
// A streaming created/in-progress event records ownership before exposing its
// ID, but not a retrievable body: GET must not bypass output checks. The final
// body is published only after those checks pass, as for non-streamed answers.
func (h *Handlers) rememberResponse(body []byte, ownerOrgID string, c responseContinuation, readable bool, honorResponseOptOut bool) {
	_ = h.rememberResponseErr(context.Background(), body, ownerOrgID, c, readable, honorResponseOptOut)
}

// rememberResponseErr persists a response and retries only the store write
// within a bounded deadline. Callers surface persistent write failures so
// clients know the response was not stored for later GET retrieval.
func (h *Handlers) rememberResponseErr(ctx context.Context, body []byte, ownerOrgID string, c responseContinuation, readable bool, honorResponseOptOut bool) error {
	if h.responsesStore == nil || !c.store {
		return nil
	}
	var parsed struct {
		ID     string `json:"id"`
		Store  *bool  `json:"store"`
		Status string `json:"status"`
	}
	var err error
	answerInTurn(ctx, body, func() { err = json.Unmarshal(body, &parsed) })
	if err != nil || parsed.ID == "" || (honorResponseOptOut && parsed.Store != nil && !*parsed.Store) {
		return nil
	}
	if !readable {
		h.recordStreamID(parsed.ID, ownerOrgID, c)
		return nil
	}
	var refresh func(context.Context) ([]byte, error)
	if c.retriever != nil && (parsed.Status == "queued" || parsed.Status == "in_progress") {
		refresh = h.responseRefresh(c, parsed.ID)
	}

	deadline := time.Now().Add(responseStoreRetryBudget)
	backoff := responseStoreInitialBackoff
	var lastErr error
	for attempt := 1; attempt <= responseStoreMaxAttempts; attempt++ {
		_, err := h.responsesStore.PutBackgroundErr(parsed.ID, ownerOrgID, c.binding, c.providerID, body, c.payer, refresh)
		if err == nil {
			return nil
		}
		lastErr = err
		if errors.Is(err, responses.ErrPayloadTooLarge) {
			// Without its body the response can still be continued.
			if _, err := h.responsesStore.PutWithRefreshErr(parsed.ID, ownerOrgID, c.binding, c.providerID, nil, nil); err != nil {
				slog.Warn("responses: failed to record a large response's id", "response_id", parsed.ID, "error", err)
			}
			break
		}
		if attempt == responseStoreMaxAttempts {
			break
		}
		remaining := time.Until(deadline)
		if remaining <= 0 {
			break
		}
		wait := backoff
		if wait > remaining {
			wait = remaining
		}
		timer := time.NewTimer(wait)
		select {
		case <-ctx.Done():
			timer.Stop()
			slog.Warn("responses: failed to persist response in store", "response_id", parsed.ID, "error", lastErr)
			return lastErr
		case <-timer.C:
		}
		backoff *= 2
	}
	slog.Warn("responses: failed to persist response in store", "response_id", parsed.ID, "error", lastErr)
	return lastErr
}

// recordStreamID lets a caller continue response id before, or without, a final
// answer that is stored: right after the last event, and when the stream ended
// incomplete or the caller left it. The stream does not wait for Redis.
func (h *Handlers) recordStreamID(id, ownerOrgID string, c responseContinuation) {
	put := func() {
		if _, err := h.responsesStore.PutWithRefreshErr(id, ownerOrgID, c.binding, c.providerID, nil, nil); err != nil {
			slog.Warn("responses: failed to record a stream's response id", "response_id", id, "error", err)
		}
	}
	if !h.responsesStore.Shared() {
		put()
		return
	}
	c.recordID.Do(func() { go put() })
}

// echoKeptResponse makes body, an upstream's response, say store true when the
// gateway keeps it (c.store) though the upstream does not: some upstreams echo
// store false on every response, and a client would read that as not kept.
func (h *Handlers) echoKeptResponse(body []byte, c responseContinuation) []byte {
	if h.responsesStore == nil || !c.store {
		return body
	}
	var parsed struct {
		ID    string `json:"id"`
		Store *bool  `json:"store"`
	}
	if json.Unmarshal(body, &parsed) != nil || parsed.ID == "" || parsed.Store == nil || *parsed.Store {
		return body
	}
	return setResponseStore(body, true)
}

// echoKeptResponseEvent is echoKeptResponse for the response a stream event
// carries. A failed or incomplete response, or one over the line limit it is
// stored within, is not kept, so its event stays as the upstream sent it.
func (h *Handlers) echoKeptResponseEvent(ev streaming.Event, c responseContinuation) streaming.Event {
	if !bytes.Contains(ev.Raw, []byte(`"store"`)) || len(ev.Raw) > maxResponsesUsageLineBytes {
		return ev
	}
	var payload struct {
		Type     string          `json:"type"`
		Response json.RawMessage `json:"response"`
	}
	if json.Unmarshal(ev.Data(), &payload) != nil {
		return ev
	}
	switch payload.Type {
	case "response.created", "response.queued", "response.in_progress", "response.completed":
		ev.Raw = bytes.Replace(ev.Raw, payload.Response, h.echoKeptResponse(payload.Response, c), 1)
	}
	return ev
}

// setResponseStore sets the top-level "store" of a JSON response body, so a
// client can tell whether a later GET will find it. Every other byte is kept.
func setResponseStore(body []byte, store bool) []byte {
	dec := json.NewDecoder(bytes.NewReader(body))
	if tok, err := dec.Token(); err != nil || tok != json.Delim('{') {
		return body
	}
	open := int(dec.InputOffset())
	start, end, empty := 0, 0, true
	for dec.More() {
		key, err := dec.Token()
		if err != nil {
			return body
		}
		var value json.RawMessage
		if dec.Decode(&value) != nil {
			return body
		}
		empty = false
		if key == "store" {
			end = int(dec.InputOffset())
			start = end - len(value)
		}
	}
	value := strconv.FormatBool(store)
	if end > 0 {
		return slices.Concat(body[:start], []byte(value), body[end:])
	}
	field := `"store":` + value
	if !empty {
		field += ","
	}
	return slices.Concat(body[:open], []byte(field), body[open:])
}
