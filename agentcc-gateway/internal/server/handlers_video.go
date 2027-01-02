package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"mime"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/otel"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	ipaclplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ipacl"
	videoprov "github.com/futureagi/agentcc-gateway/internal/providers/video"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
	"github.com/futureagi/agentcc-gateway/internal/routing/eligibility"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/futureagi/agentcc-gateway/internal/video"
	"github.com/futureagi/agentcc-gateway/internal/video/capability"
	"github.com/futureagi/agentcc-gateway/internal/video/lifecycle"
)

// errEndpointNotConfigured is the 501 endpoint_not_configured of an endpoint
// this gateway has nothing behind (the scheduled routes,
// handlers_scheduled.go).
func errEndpointNotConfigured(message string) *models.APIError {
	return &models.APIError{
		Status:  http.StatusNotImplemented,
		Type:    models.ErrTypeServer,
		Code:    "endpoint_not_configured",
		Message: message,
	}
}

func videoJSON(w http.ResponseWriter, status int, value any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(value)
}
func videoError(w http.ResponseWriter, err error) {
	e := lifecycle.APIError(err)
	switch {
	case e.Status == 429 && e.Type == models.ErrTypeInsufficientQuota:
		// A budget block is not retryable by waiting a second.
		w.Header().Del("Retry-After")
	case e.Status == 429 && w.Header().Get("Retry-After") == "":
		w.Header().Set("Retry-After", "1")
	}
	models.WriteError(w, e)
}
func (h *Handlers) videoReady(w http.ResponseWriter) bool {
	if h.videoStore == nil {
		models.WriteError(w, &models.APIError{Status: 501, Type: models.ErrTypeServer, Code: "not_configured", Message: "Video generation is not configured"})
		return false
	}
	if h.videoService == nil {
		videoError(w, video.ErrStoreUnavailable)
		return false
	}
	return true
}

// videoIdentity authenticates even when the general gateway permits anonymous
// chat. Video ownership is always derived from the live API key KeyAuth
// authenticated for this request, never headers or body metadata supplied
// by the caller: a request KeyAuth authenticated no key for is refused, the
// key is read with KeyAuth's header precedence (middleware.RequestAPIKey),
// and the org is the one KeyAuth recorded.
func (h *Handlers) videoIdentity(r *http.Request, rc *models.RequestContext) error {
	rc.RequestID = models.GetRequestID(r.Context())
	rc.TraceID = otel.NewSpan("video.request", "agentcc-gateway").TraceID
	rc.EndpointType = "video"
	rc.Metadata["cache_control"] = "no-store"
	delete(rc.Metadata, "authorization")
	if key := middleware.RequestAPIKey(r); key != "" {
		rc.Metadata["authorization"] = "Bearer " + key
	}
	// Behind a load balancer the TCP peer is the proxy. The client is the
	// address the KeyAuth gate judged (middleware.ClientIP): the one
	// server.trusted_proxies or server.trusted_hops reports, as on every other
	// route, or with neither the entry ip_acl.trusted_proxies hops from the
	// right of X-Forwarded-For, never its first (caller-supplied) entry.
	rc.Metadata["client_ip"] = middleware.ClientIP(r)
	if h.keyStore == nil {
		return &models.APIError{Status: 403, Type: models.ErrTypeInvalidRequest, Code: "missing_org", Message: "Video generation requires an organization API key"}
	}
	id, ok := middleware.KeyIdentity(r.Context())
	if !ok {
		return middleware.ErrUnauthorizedKey(middleware.RequestAPIKey(r))
	}
	result := authplugin.New(h.keyStore, true).ProcessRequest(r.Context(), rc)
	if result.Error != nil {
		return result.Error
	}
	org := id.OrgID
	rc.Metadata[tenant.MetadataKeyOrgID] = org
	if org == "" {
		return &models.APIError{Status: 403, Type: models.ErrTypeInvalidRequest, Code: "missing_org", Message: "Video generation requires an organization API key"}
	}
	rc.Metadata["org_id"] = org
	// Enforce network access on every video route, including reads and mutations.
	// Build from current org configuration so a revoked network is not cached.
	// This is independent of whether generation's global ACL plugin is enabled.
	if result := ipaclplugin.New(h.videoIPACL, h.tenantStore).ProcessRequest(r.Context(), rc); result.Error != nil {
		return result.Error
	}
	return nil
}
func (h *Handlers) SubmitVideo(w http.ResponseWriter, r *http.Request) {
	if !h.videoReady(w) {
		return
	}
	rc := models.AcquireRequestContext()
	defer rc.Release()
	if e := h.videoIdentity(r, rc); e != nil {
		videoError(w, e)
		return
	}
	if apiErr := h.admitBundleNonChatEndpoint(r, rc, "video"); apiErr != nil {
		videoError(w, apiErr)
		return
	}
	body, e := io.ReadAll(io.LimitReader(r.Body, h.maxBodySize+1))
	if e != nil {
		models.WriteError(w, bodyReadRefusal(e, "invalid_request", "Could not read video request"))
		return
	}
	if int64(len(body)) > h.maxBodySize {
		models.WriteError(w, &models.APIError{Status: 413, Type: models.ErrTypeInvalidRequest, Code: "request_too_large", Message: "Request body exceeds maximum size"})
		return
	}
	req, wire, e := decodeVideoCreate(r.Header.Get("Content-Type"), body)
	if e != nil {
		videoError(w, e)
		return
	}
	openAI, ok := videoDialect(w, r, wire == capability.WireOpenAI)
	if !ok {
		return
	}
	if wire != "" {
		rc.Metadata[models.MetadataVideoWire] = wire
	}
	var org *tenant.OrgConfig
	if h.tenantStore != nil {
		org = h.tenantStore.Get(rc.Metadata["org_id"])
		h.applyOrgRateLimitOverrides(org, rc)
		h.applyOrgBudgetOverrides(org, rc)
		h.applyOrgIPACLOverrides(org, rc)
	}
	rc.Model = req.Model
	rc.Provider, _, _ = strings.Cut(req.Model, "/")
	// Platform video adapters execute exclusively with platform credentials
	// (org BYOK keys are never supplied to video adapters), so org-key requests
	// on configured video models always route to managed credits when the org
	// ledger is wired (100% inert when h.orgLedger == nil). Unconfigured/invalid
	// models fall through to normal video validation/config errors.
	if h.orgLedger != nil && h.orgProvidersOnly(r.Context(), rc) && !onOrgKeyOnly(rc) && h.videoService.ModelConfigured(req) {
		if org.ManagedModelsEnabled() {
			if apiErr := checkManagedVideoPolicy(org, req.Model, rc.Provider, h.videoService, req); apiErr != nil {
				videoError(w, apiErr)
				return
			}
			rc.Metadata["billing_mode"] = billingManaged
		} else {
			videoError(w, &models.APIError{
				Status:  http.StatusForbidden,
				Type:    models.ErrTypePermission,
				Code:    codeFutureAGICreditsOff,
				Message: fmt.Sprintf("model %q requires Future AGI credits or your own provider key, and Future AGI credits are off for your organization.", req.Model),
			})
			return
		}
	}
	if apiErr := h.enforceKeyModelACL(r.Context(), rc); apiErr != nil {
		videoError(w, apiErr)
		return
	}
	if refusal := h.stoppedRunRefusal(r.Context(), r, rc, body, org); refusal != nil {
		videoError(w, refusal)
		return
	}
	// The org's rules hold at submit: the job's provider is fixed here, and the
	// worker calls no other. A provider the key may not use keeps its own
	// refusal, from the pipeline. Video providers are not chat provider
	// instances, so there is none to pass.
	if rc.Metadata["billing_mode"] != billingManaged && h.keyProviderACL(rc) == nil {
		if apiErr := h.orgPolicyRefusal(rc, org, rc.Provider, rc.Model, nil); apiErr != nil {
			videoError(w, apiErr)
			return
		}
	}
	// The checks on the request read its prompt (rc.PassThrough), as on every
	// other API, and a check's rewrite of it goes into the job the provider
	// gets.
	rc.PassThrough = requestview.VideoPrompt(&req.Model, &req.Prompt)
	// A submit has no answer: the job is stored and the provider runs it
	// later, so no check on the answer runs here (the request's checks do).
	rc.Flags.NoAnswerToCheck = true
	// X-Guardrail-Policy applies here as on chat and every other route a check
	// on the request reads, under the key's allow_policy_override.
	readGuardrailPolicyHeader(rc, r)
	// No request body, client metadata or raw headers are attached to the logging
	// context; the canonical request belongs only in the retained job record.
	var accepted video.AcceptResult
	call := func(ctx context.Context, rc *models.RequestContext) error {
		var scopes []video.BudgetReservation
		if h.tenantStore != nil {
			if org := h.tenantStore.Get(rc.Metadata["org_id"]); org != nil {
				scopes = budgetplugin.HierarchyScopes(org.Budgets, rc)
			}
		}
		var err error
		accepted, err = h.videoService.Accept(ctx, rc, req, r.Header.Get("Idempotency-Key"), scopes)
		if err != nil {
			return lifecycle.APIError(err)
		}
		return nil
	}
	if h.engine == nil {
		videoError(w, video.ErrStoreUnavailable)
		return
	}
	if e = h.engine.Process(r.Context(), rc, call); e != nil {
		apiErr := lifecycle.APIError(e)
		if apiErr.Status == http.StatusForbidden {
			switch {
			case apiErr.Code == "permission_denied" && strings.HasPrefix(apiErr.Message, "API key does not have access to provider: "):
				apiErr = &models.APIError{Status: 403, Type: models.ErrTypeInvalidRequest, Code: "provider_not_allowed", Message: "provider not allowed"}
			case strings.Contains(apiErr.Message, "model"):
				apiErr = &models.APIError{Status: 403, Type: models.ErrTypeInvalidRequest, Code: "model_forbidden", Message: "API key cannot access this model"}
			}
		}
		if retry := rc.Metadata["ratelimit_reset"]; retry != "" {
			w.Header().Set("Retry-After", retry)
		}
		videoError(w, apiErr)
		return
	}
	if accepted.Job == nil {
		videoError(w, video.ErrStoreUnavailable)
		return
	}
	job := accepted.Job
	if h.videoSyncWait > 0 && job.Status == video.StatusSubmitting && job.Phase == video.PhasePrepared {
		timer := time.NewTimer(h.videoSyncWait)
		ticker := time.NewTicker(250 * time.Millisecond)
		defer timer.Stop()
		defer ticker.Stop()
	wait:
		for {
			select {
			case <-r.Context().Done():
				return
			case <-timer.C:
				break wait
			case <-ticker.C:
				j, err := h.videoService.Get(r.Context(), job.ID, job.OrgID)
				if err != nil {
					videoError(w, err)
					return
				}
				job = j
				if job.Phase != video.PhasePrepared || job.Status != video.StatusSubmitting {
					break wait
				}
			}
		}
	}
	h.setAgentccHeaders(w, rc)
	status := 202
	if accepted.Replay && job.IsTerminal() {
		status = 200
	}
	videoJSON(w, status, videoResponse(job, openAI))
}

// VideoDialectHeader selects the response dialect: "openai" or "native".
const VideoDialectHeader = "X-AgentCC-Video-Dialect"

// videoDialect picks one response dialect for the whole request. An explicit
// header wins; the official OpenAI SDKs (Stainless-generated, they send
// X-Stainless-Lang on every call) get the OpenAI dialect; otherwise the caller's
// default applies: the create request's shape, a job's creation shape for
// single-job reads, and native for lists. Dialect never affects which job an
// Idempotency-Key replays to.
func videoDialect(w http.ResponseWriter, r *http.Request, def bool) (bool, bool) {
	switch strings.ToLower(strings.TrimSpace(r.Header.Get(VideoDialectHeader))) {
	case "":
	case "openai":
		return true, true
	case "native":
		return false, true
	default:
		models.WriteError(w, models.ErrBadRequest("invalid_video_dialect", "X-AgentCC-Video-Dialect must be openai or native"))
		return false, false
	}
	if r.Header.Get("X-Stainless-Lang") != "" {
		return true, true
	}
	return def, true
}
func videoResponse(j *video.VideoJob, openAI bool) map[string]any {
	if openAI {
		return j.ToOpenAIResponse()
	}
	return j.ToStatusResponse()
}

// decodeVideoCreate keeps the native JSON contract unchanged and adds the
// OpenAI Videos API shape: multipart/form-data (what the official SDKs send)
// or JSON carrying seconds, size or input_reference.
func decodeVideoCreate(contentType string, body []byte) (capability.Request, string, error) {
	mt, _, _ := mime.ParseMediaType(contentType)
	switch {
	case mt == "multipart/form-data":
		c, err := capability.DecodeOpenAIMultipart(body, contentType)
		if err != nil {
			return capability.Request{}, "", err
		}
		req, err := c.Request()
		return req, capability.WireOpenAI, err
	case capability.IsOpenAIJSON(body):
		c, err := capability.DecodeOpenAIJSON(body)
		if err != nil {
			return capability.Request{}, "", err
		}
		req, err := c.Request()
		return req, capability.WireOpenAI, err
	}
	req, err := capability.Decode(body)
	return req, "", err
}
func (h *Handlers) videoReadContext(w http.ResponseWriter, r *http.Request) *models.RequestContext {
	if !h.videoReady(w) {
		return nil
	}
	rc := models.AcquireRequestContext()
	if err := h.videoIdentity(r, rc); err != nil {
		rc.Release()
		videoError(w, err)
		return nil
	}
	return rc
}
func (h *Handlers) GetVideoStatus(w http.ResponseWriter, r *http.Request) {
	rc := h.videoReadContext(w, r)
	if rc == nil {
		return
	}
	defer rc.Release()
	if _, ok := videoDialect(w, r, false); !ok {
		return // reject a bad header before any lifecycle work
	}
	j, e := h.videoService.Get(r.Context(), r.URL.Query().Get("video_id"), rc.Metadata["org_id"])
	if e != nil {
		videoError(w, e)
		return
	}
	openAI, ok := videoDialect(w, r, j.Wire == capability.WireOpenAI)
	if !ok {
		return
	}
	videoJSON(w, 200, videoResponse(j, openAI))
}
func (h *Handlers) ListVideos(w http.ResponseWriter, r *http.Request) {
	rc := h.videoReadContext(w, r)
	if rc == nil {
		return
	}
	defer rc.Release()
	q := r.URL.Query()
	f := video.VideoListFilters{Limit: 20, Order: "desc", Status: q.Get("status"), Model: q.Get("model"), After: q.Get("after")}
	var err error
	for _, field := range []string{"limit", "offset"} {
		if q.Has(field) {
			n, e := strconv.Atoi(q.Get(field))
			if e != nil {
				err = e
				break
			}
			if field == "limit" {
				f.Limit = n
			} else {
				f.Offset = n
			}
		}
	}
	if q.Has("order") {
		f.Order = q.Get("order")
	}
	if err != nil || q.Has("order") && f.Order == "" || f.After != "" && f.Offset != 0 {
		models.WriteError(w, models.ErrBadRequest("invalid_filter", "Invalid video list filter"))
		return
	}
	openAI, ok := videoDialect(w, r, false)
	if !ok {
		return
	}
	jobs, total, e := h.videoService.List(rc.Metadata["org_id"], f)
	if e != nil {
		videoError(w, e)
		return
	}
	// Every row uses the one dialect chosen for this request.
	rows := make([]map[string]any, 0, len(jobs))
	for _, j := range jobs {
		rows = append(rows, videoResponse(j, openAI))
	}
	// first_id/last_id make the list usable as an OpenAI cursor page.
	var first, last any
	if len(jobs) > 0 {
		first, last = jobs[0].ID, jobs[len(jobs)-1].ID
	}
	videoJSON(w, 200, map[string]any{"object": "list", "data": rows, "total": total, "limit": f.Limit, "offset": f.Offset, "has_more": f.Offset+len(rows) < total, "first_id": first, "last_id": last})
}
func (h *Handlers) CancelVideo(w http.ResponseWriter, r *http.Request) {
	rc := h.videoReadContext(w, r)
	if rc == nil {
		return
	}
	defer rc.Release()
	if _, ok := videoDialect(w, r, false); !ok {
		return // reject a bad header before any side effect
	}
	j, e := h.videoService.Cancel(r.Context(), r.URL.Query().Get("video_id"), rc.Metadata["org_id"])
	if e != nil {
		videoError(w, e)
		return
	}
	status := 200
	if j.CancelState == "requested" {
		status = 202
	}
	openAI, ok := videoDialect(w, r, j.Wire == capability.WireOpenAI)
	if !ok {
		return
	}
	videoJSON(w, status, videoResponse(j, openAI))
}
func (h *Handlers) DeleteVideo(w http.ResponseWriter, r *http.Request) {
	rc := h.videoReadContext(w, r)
	if rc == nil {
		return
	}
	defer rc.Release()
	if _, ok := videoDialect(w, r, false); !ok {
		return // reject a bad header before any side effect
	}
	j, e := h.videoService.Delete(r.Context(), r.URL.Query().Get("video_id"), rc.Metadata["org_id"])
	if e != nil {
		videoError(w, e)
		return
	}
	openAI, ok := videoDialect(w, r, j.Wire == capability.WireOpenAI)
	if !ok {
		return
	}
	object := "video"
	if openAI {
		object = "video.deleted"
	}
	videoJSON(w, 200, map[string]any{"id": j.ID, "object": object, "deleted": true, "deletion_scope": "local_only", "upstream_may_continue": j.UpstreamMayContinue, "accounting_retained": true})
}
func (h *Handlers) GetVideoContent(w http.ResponseWriter, r *http.Request) {
	rc := h.videoReadContext(w, r)
	if rc == nil {
		return
	}
	defer rc.Release()
	if _, ok := videoDialect(w, r, false); !ok {
		return
	}
	index := 0
	var e error
	if r.URL.Query().Has("artifact_index") {
		index, e = strconv.Atoi(r.URL.Query().Get("artifact_index"))
	}
	if e != nil || index < 0 {
		models.WriteError(w, models.ErrBadRequest("invalid_artifact_index", "Invalid artifact index"))
		return
	}
	// OpenAI clients send variant=video; thumbnails and spritesheets are not
	// produced by any supported provider.
	if v := r.URL.Query().Get("variant"); r.URL.Query().Has("variant") && v != "video" {
		models.WriteError(w, models.ErrBadRequest("unsupported_variant", "Only the video variant is available"))
		return
	}
	id := r.URL.Query().Get("video_id")
	obj, e := h.videoService.Content(r.Context(), id, rc.Metadata["org_id"], index, r.Header.Get("Range"))
	if e != nil {
		if lifecycle.APIError(e).Status == 416 {
			w.Header().Set("Content-Range", fmt.Sprintf("bytes */%d", obj.Meta.Bytes))
		}
		videoError(w, e)
		return
	}
	defer obj.Body.Close()
	w.Header().Set("Content-Type", obj.Meta.ContentType)
	w.Header().Set("Content-Length", strconv.FormatInt(obj.Length, 10))
	w.Header().Set("Accept-Ranges", "bytes")
	w.Header().Set("Content-Disposition", fmt.Sprintf("attachment; filename=%q", fmt.Sprintf("%s_%d.mp4", id, index)))
	w.Header().Set("X-Content-Type-Options", "nosniff")
	status := 200
	if obj.ContentRange != "" {
		status = 206
		w.Header().Set("Content-Range", obj.ContentRange)
	}
	w.WriteHeader(status)
	_, _ = io.Copy(w, obj.Body)
}

func checkManagedVideoPolicy(org *tenant.OrgConfig, model, vendor string, svc *lifecycle.Service, req videoprov.Request) *models.APIError {
	if org == nil {
		return nil
	}
	m := org.ManagedPolicy()
	_, suffix, _ := strings.Cut(model, "/")
	denied := (len(m.DenyModels) > 0 && (auth.MatchesPatternList(m.DenyModels, model) ||
		(suffix != "" && auth.MatchesPatternList(m.DenyModels, suffix)))) ||
		(len(m.DenyVendors) > 0 && vendor != "" && auth.MatchesPatternList(m.DenyVendors, vendor))
	restricted := len(m.AllowModels) > 0 || len(m.AllowVendors) > 0
	allowed := (len(m.AllowModels) > 0 && (auth.MatchesPatternList(m.AllowModels, model) ||
		(suffix != "" && auth.MatchesPatternList(m.AllowModels, suffix)))) ||
		(len(m.AllowVendors) > 0 && vendor != "" && auth.MatchesPatternList(m.AllowVendors, vendor))
	if denied || (restricted && !allowed) {
		return &models.APIError{
			Status:  http.StatusForbidden,
			Type:    models.ErrTypePermission,
			Code:    eligibility.CodeManagedModelNotAllowed,
			Message: "your organization's managed_models policy does not allow " + model,
		}
	}
	if m.MaxCallCostUSD != nil {
		estUSD, ok := svc.EstimateManagedCostUSD(req)
		if !ok || estUSD > *m.MaxCallCostUSD {
			return &models.APIError{
				Status:  http.StatusForbidden,
				Type:    models.ErrTypePermission,
				Code:    "call_cap_exceeded",
				Message: fmt.Sprintf("estimated video call cost exceeds your organization's managed_models.max_call_cost_usd limit ($%.4f)", *m.MaxCallCostUSD),
			}
		}
	}
	return nil
}
