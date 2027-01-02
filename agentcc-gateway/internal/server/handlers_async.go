package server

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"net"
	"net/http"
	"slices"
	"strconv"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/async"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/credentials"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	ipaclplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ipacl"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// AsyncMiddleware checks for x-agentcc-async header and routes to async processing.
// If the header is not set, returns false and the caller should proceed normally.
// If the header is set, queues the job and writes the response, returning true.
//
// provider and orgCfg are what routing resolved for rc. The job runs on them,
// through the same pipeline as the synchronous request (runNonStream), so it
// reaches only the providers that request could reach and is gated and
// billed the same way.
//
// jobTimeout is the timeout ChatCompletion resolved for the request before
// the request ceiling (requestTimeout, or requestTimeoutFor under a rollout
// candidate's config), on the model the request named before routing
// (call-order step 11): the same rule, and the same model, as the
// synchronous request's timeout, even when routing then renamed the model.
func (h *Handlers) AsyncMiddleware(w http.ResponseWriter, r *http.Request, rc *models.RequestContext, provider providers.Provider, orgCfg *tenant.OrgConfig, jobTimeout time.Duration) bool {
	if h.asyncWorker == nil {
		return false
	}

	if r.Header.Get("x-agentcc-async") != "true" {
		return false
	}

	// Defense-in-depth: bundle-funded requests must never be queued async
	// (their hold/concurrency lease settles when the HTTP handler returns).
	if models.BundleFunded(rc) {
		models.WriteError(w, &models.APIError{
			Status:  http.StatusBadRequest,
			Type:    models.ErrTypeInvalidRequest,
			Code:    "bundle_async_not_supported",
			Message: "Asynchronous execution (x-agentcc-async) is not supported on model-bundle funded requests",
		})
		return true
	}

	if rc.Request == nil {
		return false
	}
	if u, ok := provider.(interface {
		UnsupportedChatRoute(*models.ChatCompletionRequest) *models.APIError
	}); ok {
		if apiErr := u.UnsupportedChatRoute(rc.Request); apiErr != nil {
			models.WriteError(w, apiErr)
			return true
		}
	}

	// Refused to a key limited to its org's providers, which is every org key,
	// as before this port. The job now runs on the provider routing admitted
	// (asyncExecutor), but outside the handler's call-order hooks
	// (idempotency, run budget), which settle when the handler returns,
	// before the job runs. Opening async to org keys is feature work, not
	// part of the org-scope port (release/gateway-launch).
	if h.orgProvidersOnly(r.Context(), rc) {
		models.WriteError(w, errDeferredRunUnavailable("async inference"))
		return true
	}

	// A managed-service (license) token may call only POST
	// /v1/chat/completions, so it could never read or delete its job, and
	// the job would sit in the no-org tenant that every no-org key reads.
	// Refuse it here, before any provider is called or the request metered.
	if middleware.IsLicenseAuthorized(r.Context()) {
		models.WriteError(w, models.ErrBadRequest("async_not_supported",
			"Async inference (x-agentcc-async) is not available to a managed service token, which cannot read job results; send the request without x-agentcc-async."))
		return true
	}

	// The job runs outside the run-budget hook, which reads the cost limits of a
	// call. A job is taken with one, as before, and the log says that it is not applied,
	// also when an earlier call gave the run its budget.
	if rc.Agent.MaxCostUSD != nil || rc.Agent.BudgetRemainingUSD != nil || rc.Agent.BudgetUSD != nil || rc.Billing.RunBudgetRemainingUSD != nil {
		slog.Warn("an async job runs without the cost limit of its request or run", "request_id", rc.RequestID,
			"run", cmp.Or(rc.Agent.BudgetScope, rc.Agent.RunID))
	}

	// Parse TTL from header.
	ttl := asyncResultTTL(r.Header.Get("x-agentcc-async-job-result-ttl"))

	// The job belongs to the org of the key KeyAuth authenticated, the same
	// org GetAsyncJob and DeleteAsyncJob check, and to that key's principal:
	// its org for an org key, the key itself for a key without an org.
	caller, ok := h.asyncCaller(w, r)
	if !ok {
		return true
	}
	orgID := caller.orgID

	// The job's own timeout. ChatCompletion held rc's timeout_ms at
	// server.max_request_timeout, the ceiling on a synchronous response; a
	// job writes none, so it runs to the timeout its request asked for
	// (jobTimeout), held only at async.max_job_timeout
	// (async.Worker.jobTimeout). The job and its executor copy rc below, and
	// this 202 carries no x-agentcc-timeout-ms.
	rc.Metadata["timeout_ms"] = strconv.FormatInt(jobTimeout.Milliseconds(), 10)
	if own := models.GatewayTimeout(r.Context()); own > 0 {
		rc.Metadata[async.MetaGatewayTimeoutMS] = strconv.FormatInt(own.Milliseconds(), 10)
	}
	if rc.Provider != "" && rc.Metadata["billing_mode"] == billingBYOK {
		rc.Metadata[metaQueuedOrgProvider] = rc.Provider
	}

	queuedReq := rc.Request
	if rc.Model != "" && rc.Request.Model != rc.Model {
		// Preserve the requested model so async policy checks key on the same
		// requested model as the synchronous path and re-resolve overrides and
		// fallbacks cleanly at execution time.
		reqCopy := *rc.Request
		reqCopy.Model = rc.Model
		queuedReq = &reqCopy
	}

	now := time.Now()
	jobMeta := jobMetadata(rc.Metadata)
	if jobMeta == nil {
		jobMeta = make(map[string]string, 1)
	}
	if rc.FallbackModel != "" {
		delete(jobMeta, "original_model")
		delete(jobMeta, "fallback_model")
		delete(jobMeta, "org_provider_model_match")
	}
	// Async jobs always produce full stored responses; never replay HTTP
	// conditional revalidation headers into the background worker.
	stripEdgeRevalidation(jobMeta)
	var jobRouting *models.RoutingOptions
	if rc != nil && hasJobRoutingOptions(&rc.Routing) {
		r := rc.Routing
		jobRouting = &r
	}
	job := &async.Job{
		ID:                 async.GenerateJobID(),
		Status:             async.StatusQueued,
		OrgID:              orgID,
		Principal:          caller.principal,
		SubmitterKeyID:     caller.identity.KeyID,
		SubmitterOrgID:     caller.identity.OrgID,
		SubmitterHash:      caller.keyHash,
		EndpointType:       rc.EndpointType,
		Request:            queuedReq,
		Metadata:           jobMeta,
		CallerMetadataKeys: slices.Clone(rc.CustomMetadataKeys),
		Routing:            jobRouting,
		Exec:               h.asyncExecutor(r.Context(), r.Header, rc, provider, orgCfg),
		CreatedAt:          now,
		TTL:                ttl,
		ExpiresAt:          now.Add(ttl + 24*time.Hour), // extra buffer before GC
	}

	// Once submitted, the job belongs to the store and a worker may already be
	// updating it, so read its state back through a locked snapshot. A job
	// the queue refuses is not stored: the request gets the reason.
	jobID, createdAt := job.ID, job.CreatedAt
	status, expiresAt := job.Status, job.ExpiresAt
	if err := h.asyncWorker.SubmitErr(job); err != nil {
		if apiErr, ok := err.(*models.APIError); ok {
			models.WriteError(w, apiErr)
		} else if errors.Is(err, async.ErrPayloadTooLarge) {
			models.WriteError(w, &models.APIError{
				Status:  http.StatusRequestEntityTooLarge,
				Type:    models.ErrTypeInvalidRequest,
				Code:    "payload_too_large",
				Message: async.ErrPayloadTooLarge.Error(),
			})
		} else {
			writeStoreUnavailable(w, "async job", err)
		}
		return true
	}
	// Ownership of any pooled-account quota reservation now belongs to the queued job: its
	// executor (jobRC), or on a shared store the replica that claims it, which reads it from
	// the job's metadata. Clear it on rc so ChatCompletion's defer does not release it at 202.
	delete(rc.Metadata, accountPoolReservationKey)
	if h.asyncStore != nil {
		if snap := h.asyncStore.Get(jobID); snap != nil {
			status, expiresAt = snap.Status, snap.ExpiresAt
		}
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusAccepted)
	json.NewEncoder(w).Encode(map[string]interface{}{
		"job_id":     jobID,
		"status":     status,
		"created_at": createdAt,
		"expires_at": expiresAt,
	})

	return true
}

// asyncResultTTL reads x-agentcc-async-job-result-ttl, whole seconds, held at
// async.MaxResultTTL. An unreadable value, or one that is not above zero, is
// ignored: the job keeps async.DefaultResultTTL.
func asyncResultTTL(v string) time.Duration {
	secs, err := strconv.ParseInt(v, 10, 64)
	if errors.Is(err, strconv.ErrRange) {
		err = nil // ParseInt returned the nearest int64, which the limit below holds
	}
	if err != nil || secs <= 0 {
		return async.DefaultResultTTL
	}
	// Compared in seconds: a larger value would overflow time.Duration.
	if secs > int64(async.MaxResultTTL/time.Second) {
		return async.MaxResultTTL
	}
	return time.Duration(secs) * time.Second
}

// asyncExecutor returns the job executor for an async request: it runs a copy
// of rc, taken now because the handler releases rc when it returns, on
// provider through runNonStream, under the key or license authorization that
// admitted the request. It never resolves a provider itself.
func (h *Handlers) asyncExecutor(reqCtx context.Context, header http.Header, rc *models.RequestContext, provider providers.Provider, orgCfg *tenant.OrgConfig) async.Executor {
	jobRC := rc.CloneRequest()
	if orgCfg != nil {
		jobRC.AddLogSecrets(orgCfg.ProviderSecrets()...)
	}
	// Async results are JSON, and only a non-stream request runs the
	// post-plugins (cost, credits, logging) inside the pipeline.
	jobRC.IsStream = false
	stripEdgeRevalidation(jobRC.Metadata)
	admitted := middleware.WithAuthorizationOf(context.Background(), reqCtx)
	// The request's retry headers and x-agentcc-config retry section were
	// validated before routing; the job retries as the request would have.
	retries, _ := routing.ParseRetryOverrides(header)
	retries = mergeConfigRetryOverrides(reqCtx, retries, orgCfg)

	return func(ctx context.Context) (*async.Execution, error) {
		defer jobRC.Release() // runs the finalizers the job's pre-plugins registered
		defer h.releaseAccountPoolReservation(jobRC)
		jobRC.StartTime = time.Now()
		models.AddContextLogSecrets(ctx, jobRC.LogSecrets()...)
		ctx, done := answer.WithOwnMemory(ctx, reqCtx)
		defer done()
		jobCtx := withAsyncJobContext(routing.WithRetryOverrides(answer.WithTurnsOf(middleware.WithAuthorizationOf(ctx, admitted), reqCtx), retries))
		// A key rotation promoted since the job was queued: run on the
		// instance serving now (an org's own provider stays as captured).
		_, err := h.runNonStream(jobCtx, jobRC, h.registry.CurrentInstance(provider), orgCfg)
		if err != nil {
			err, _ = attemptLimitAnswer(jobRC, err)
		}
		// A job whose answer an output check withheld fails with that
		// guardrail's error, as its synchronous request would.
		err = pipelineErr(jobRC, err)
		err = endedModelFailure(jobRC, err)
		if err == nil && jobRC.Response != nil {
			// The response checks writeChatResponse makes for a sync request.
			presentUsageCost(jobRC)
			if apiErr := h.checkToolCalls(jobRC, jobRC.Response); apiErr != nil {
				err = apiErr
				jobRC.Response = nil
			}
		}
		models.AddContextLogSecrets(ctx, jobRC.LogSecrets()...)
		result := &async.Execution{
			Response:         jobRC.Response,
			Provider:         jobRC.Provider,
			CredentialSource: jobRC.CredentialSource,
			Metadata:         jobMetadata(jobRC.Metadata),
		}
		return result, err
	}
}

// GetAsyncJob handles GET /v1/async/{job_id}.
func (h *Handlers) GetAsyncJob(w http.ResponseWriter, r *http.Request) {
	if h.asyncStore == nil {
		models.WriteError(w, &models.APIError{
			Status:  http.StatusNotImplemented,
			Type:    models.ErrTypeServer,
			Code:    "not_configured",
			Message: "Async inference is not configured",
		})
		return
	}

	jobID := r.URL.Query().Get("job_id")
	if jobID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_job_id", "job_id is required"))
		return
	}

	caller, ok := h.asyncCaller(w, r)
	if !ok {
		return
	}
	if err := h.resultNetworkAdmission(r, &caller); err != nil {
		models.WriteError(w, err)
		return
	}
	// Another org's job, or another key's job, answers 404, the same as a
	// missing one.
	job, err := h.asyncStore.GetForOwnerErr(jobID, caller.orgID, caller.principal)
	if err != nil {
		writeStoreUnavailable(w, "async job", err)
		return
	}
	if job == nil {
		models.WriteError(w, models.ErrNotFound("job_not_found", "Async job not found"))
		return
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(job.ToResponse())
}

// DeleteAsyncJob handles DELETE /v1/async/{job_id}.
func (h *Handlers) DeleteAsyncJob(w http.ResponseWriter, r *http.Request) {
	if h.asyncStore == nil {
		models.WriteError(w, &models.APIError{
			Status:  http.StatusNotImplemented,
			Type:    models.ErrTypeServer,
			Code:    "not_configured",
			Message: "Async inference is not configured",
		})
		return
	}

	jobID := r.URL.Query().Get("job_id")
	if jobID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_job_id", "job_id is required"))
		return
	}

	caller, ok := h.asyncCaller(w, r)
	if !ok {
		return
	}
	if err := h.resultNetworkAdmission(r, &caller); err != nil {
		models.WriteError(w, err)
		return
	}
	// Check ownership and delete in one step and, if the job is running,
	// cancel its provider call. Another org's or another key's job answers
	// 404, the same as a missing one, and is left untouched.
	removed, err := h.asyncStore.DeleteForOwnerErr(jobID, caller.orgID, caller.principal)
	if err != nil {
		writeStoreUnavailable(w, "async job", err)
		return
	}
	if removed == nil {
		models.WriteError(w, models.ErrNotFound("job_not_found", "Async job not found"))
		return
	}
	// A job removed while it was still queued never reaches the executor that
	// would release its pooled-account quota reservation, so its delete does.
	// A job that a worker had claimed keeps it until its executor returns.
	if removed.Status == async.StatusQueued && h.accountPoolMgr != nil {
		h.accountPoolMgr.Quota().ReleaseFor(removed.Metadata["account_pool_id"], removed.Metadata[accountPoolReservationKey])
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(map[string]interface{}{
		"job_id":  jobID,
		"status":  "cancelled",
		"deleted": true,
	})
}

// asyncWorkerConfig reads the async: section of cfg. A job's org chooses
// the provider instance it runs on, and the caller its timeout header, so
// only the operator's config may bound how long a job holds a worker that
// every org shares.
func asyncWorkerConfig(cfg *config.Config) async.WorkerConfig {
	return async.WorkerConfig{
		MaxWorkers:       cfg.Async.MaxWorkers,
		MaxWorkersPerOrg: cfg.Async.MaxWorkersPerOrg,
		MaxJobTimeout:    MaxAsyncJobTimeout(cfg),
	}
}

// MaxAsyncJobTimeout is how long an async job may run. An unset max_job_timeout
// is the longest timeout cfg gives a request or a provider:
// server.default_request_timeout, any routing.model_timeouts entry, any
// providers.*.default_timeout. A job that ran on the gateway's providers before
// jobs ran on their org's (when the provider's timeout bounded it) is not cut
// shorter than it was.
func MaxAsyncJobTimeout(cfg *config.Config) time.Duration {
	if cfg.Async.MaxJobTimeout > 0 {
		return cfg.Async.MaxJobTimeout
	}
	longest := cfg.Server.DefaultRequestTimeout
	for _, d := range cfg.Routing.ModelTimeouts {
		longest = max(longest, d)
	}
	for _, p := range cfg.Providers {
		longest = max(longest, p.DefaultTimeout)
	}
	return longest
}

// asyncCallerInfo identifies who submits or reads an async job.
type asyncCallerInfo struct {
	// principal owns the job: "org:<id>" for a key with an org, so the org's
	// keys share its jobs, and "key:<id>" for a key without one, so it owns
	// only its own. Empty only when key auth is off.
	principal string
	// orgID is the authenticated key's org ("" for a key without one).
	orgID string
	// rawKey is the key the caller sent ("" without key auth).
	rawKey   string
	identity auth.ScheduledIdentity
	// keyHash is the non-bearer SHA-256 key digest persisted in shared stores
	// so another replica can bind identity against its own KeyStore.
	keyHash string
}

// asyncCaller is the caller of an async route, from the key KeyAuth
// authenticated for this request (callerIdentity), never a client org
// header. A license token authorizes synchronous requests only, so it owns
// no stored job; nor does a request with no key where only license auth is
// on. On refusal it writes 401 and returns false.
func (h *Handlers) asyncCaller(w http.ResponseWriter, r *http.Request) (asyncCallerInfo, bool) {
	unauthorized := func() (asyncCallerInfo, bool) {
		models.WriteError(w, middleware.ErrUnauthorizedKey(middleware.RequestAPIKey(r)))
		return asyncCallerInfo{}, false
	}
	if middleware.IsLicenseAuthorized(r.Context()) || (h.keyStore == nil && h.asyncKeyRequired) {
		return unauthorized()
	}
	id, ok := h.callerIdentity(r)
	if !ok {
		return unauthorized()
	}
	caller := asyncCallerInfo{orgID: id.OrgID}
	if id.KeyID == "" {
		return caller, true // key auth off: the single tenant
	}
	caller.rawKey = middleware.RequestAPIKey(r)
	if h.keyStore != nil {
		if k := h.keyStore.Get(id.KeyID); k != nil {
			caller.identity = k.ScheduledIdentity()
			caller.keyHash = k.KeyHash
		} else if caller.rawKey != "" {
			k, authErr := h.keyStore.AuthenticateContext(r.Context(), caller.rawKey)
			if errors.Is(authErr, auth.ErrAuthStoreUnavailable) {
				models.WriteError(w, middleware.ErrAuthStoreUnavailable())
				return asyncCallerInfo{}, false
			}
			if k != nil {
				caller.identity = k.ScheduledIdentity()
				caller.keyHash = k.KeyHash
			}
		}
	}
	if id.OrgID != "" {
		caller.principal = "org:" + id.OrgID
	} else {
		caller.principal = "key:" + id.KeyID
	}
	return caller, true
}

// resultNetworkAdmission applies the network rules that guard inference to a
// read or cancellation of a stored result, without calling a provider or
// charging for it. With a key, the key's own IP allowlist and its org's rules
// apply too; the org comes from the authenticated key, never from request
// metadata. Rules are read on every call so a changed org config takes
// effect at once.
func (h *Handlers) resultNetworkAdmission(r *http.Request, caller *asyncCallerInfo) *models.APIError {
	rc := models.AcquireRequestContext()
	defer rc.Release()
	// The client address as the server's one rule resolved it for this
	// request (middleware.ClientIP), as on every other route.
	rc.Metadata["client_ip"] = middleware.ClientIP(r)
	if caller != nil && caller.rawKey != "" {
		rc.Metadata["authorization"] = "Bearer " + caller.rawKey
		if result := authplugin.New(h.keyStore, true).ProcessRequest(r.Context(), rc); result.Error != nil {
			return result.Error
		}
		rc.Metadata[tenant.MetadataKeyOrgID] = caller.orgID
	}
	return ipaclplugin.New(h.resultIPACL, h.tenantStore).ProcessRequest(r.Context(), rc).Error
}

// orgNetworkAdmission applies the gateway's ip_acl, then orgID's, to r's
// client: the rules resultNetworkAdmission applies for a key's org, for a
// caller whose org the gateway verified otherwise (a delegated batch call's
// principal). Rules are read on every call.
func (h *Handlers) orgNetworkAdmission(r *http.Request, orgID string) *models.APIError {
	return ipaclplugin.New(h.resultIPACL, h.tenantStore).CheckClient(net.ParseIP(middleware.ClientIP(r)), orgID, nil, models.GetRequestID(r.Context()))
}

// jobMetadata is the copy of a request's metadata an async job keeps, and
// the copy of its run's metadata it adds when the job finishes: without the
// caller's credentials (credentials.WithoutCredentials), so the job, which
// lives for its TTL and a day after, never holds the caller's key or an
// entry whose name reads as a credential. The worker reads timeout_ms from
// it. The executor's own copy of the request (asyncExecutor) keeps the
// Authorization header until the job runs: the job's pipeline authenticates
// the key again.
func jobMetadata(m map[string]string) map[string]string {
	return credentials.WithoutCredentials(m)
}

// stripEdgeRevalidation marks m as an async job's metadata: a job always
// produces a full response, so the edge worker markers and a conditional
// request (If-None-Match) are never replayed into it.
func stripEdgeRevalidation(m map[string]string) {
	if m == nil {
		return
	}
	delete(m, "if_none_match")
	delete(m, "edge_cache_worker_version")
	delete(m, "edge_cache_region")
	m["edge_cache_async"] = "true"
}

func storedJobPrincipal(keyID, orgID string) string {
	if orgID != "" {
		return "org:" + orgID
	}
	return "key:" + keyID
}

func storeUnavailableAPIError(feature string, err error) *models.APIError {
	slog.Warn(feature+" store unavailable", "error", err)
	return &models.APIError{
		Status:  http.StatusServiceUnavailable,
		Type:    models.ErrTypeServer,
		Code:    "store_unavailable",
		Message: feature + " store unavailable, try again",
	}
}

func writeStoreUnavailable(w http.ResponseWriter, feature string, err error) {
	models.WriteError(w, storeUnavailableAPIError(feature, err))
}

func hasJobRoutingOptions(r *models.RoutingOptions) bool {
	if r == nil {
		return false
	}
	return r.Provider != nil ||
		r.Gateway != nil ||
		len(r.Models) > 0 ||
		r.Route != "" ||
		len(r.Plugins) > 0 ||
		len(r.Transforms) > 0 ||
		r.Preset != "" ||
		len(r.Caching) > 0 ||
		r.SessionID != "" ||
		r.FallbackPolicy != nil ||
		r.Effective.ZDR ||
		r.Effective.DataCollection != ""
}
