package gemini

import (
	"bufio"
	"bytes"
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/genaifmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/admission"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	"github.com/futureagi/agentcc-gateway/internal/providers/gauth"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

type Provider struct {
	id            string
	baseURL       string
	apiKey        string
	vertexAI      bool
	oauthBearer   bool
	tokenProvider *gauth.TokenProvider
	httpClient    *http.Client
	slots         *admission.Limiter
	headers       map[string]string
	// refusedModelTurn names the models that do not take a chat that ends with a
	// turn of the assistant (model_turn.go).
	refusedModelTurn sync.Map
	// partners serve the models of Vertex AI that are not Gemini
	// (vertex_partner.go).
	partners map[vertexAPI]PartnerAdapter
}

func New(id string, cfg config.ProviderConfig) (*Provider, error) {
	timeout := cfg.DefaultTimeout
	if timeout == 0 {
		timeout = 120 * time.Second
	}

	// max_concurrent, conn_pool_size and queue_timeout come resolved from the
	// registry (local or remote defaults); admission and these defaults cover
	// an instance built from a config that left them unset.
	poolSize := cfg.ConnPoolSize
	if poolSize <= 0 {
		poolSize = admission.DefaultConnPoolSize
	}

	transport := answer.Transport(&http.Transport{
		MaxIdleConns:        poolSize,
		MaxIdleConnsPerHost: poolSize,
		IdleConnTimeout:     90 * time.Second,
		ForceAttemptHTTP2:   true,
		DialContext:         cfg.DialContext,
	})

	baseURL := strings.TrimRight(cfg.BaseURL, "/")

	vertexAI := isVertexAI(baseURL)
	if vertexAI {
		project := cfg.Headers["x-gcp-project"]
		location := cfg.Headers["x-gcp-location"]
		if project != "" && location != "" && !strings.Contains(baseURL, "/projects/") {
			baseURL = fmt.Sprintf("%s/v1beta1/projects/%s/locations/%s", baseURL, project, location)
		}
	}

	p := &Provider{
		id:          id,
		baseURL:     baseURL,
		apiKey:      cfg.APIKey,
		vertexAI:    vertexAI,
		oauthBearer: cfg.OAuthBearer,
		httpClient: &http.Client{
			Transport:     transport,
			Timeout:       timeout,
			CheckRedirect: common.ProviderCheckRedirect(cfg.Headers),
		},
		slots:   admission.New(id, cfg.MaxConcurrent, cfg.QueueTimeout),
		headers: cfg.Headers,
	}

	// Operator-configured Vertex AI without a bearer key uses ambient
	// Workload Identity when no service-account file/JSON is supplied.
	ambient := cfg.AllowAmbientGoogleAuth && cfg.APIKey == "" && googleVertexEndpoint(baseURL)
	if vertexAI && (ambient || cfg.CredentialsFile != "" || cfg.ServiceAccountJSON != "") {
		var tp *gauth.TokenProvider
		var err error
		if cfg.ServiceAccountJSON != "" {
			tp, err = gauth.NewTokenProviderJSON([]byte(cfg.ServiceAccountJSON), gauth.ScopeCloudPlatform)
		} else {
			tp, err = gauth.NewTokenProvider(cfg.CredentialsFile, gauth.ScopeCloudPlatform)
		}
		if err != nil {
			if ambient && cfg.CredentialsFile == "" && cfg.ServiceAccountJSON == "" {
				slog.Warn("gemini: ambient vertex ai credentials unavailable; continuing without token provider", "provider", id, "error", err)
			} else {
				p.slots.Close()
				return nil, fmt.Errorf("gemini: vertex ai credentials: %w", err)
			}
		} else {
			p.tokenProvider = tp
		}
	}

	return p, nil
}

// Only official HTTPS Vertex endpoints may receive ambient operator credentials.
func googleVertexEndpoint(base string) bool {
	u, err := url.Parse(base)
	if err != nil || u.Scheme != "https" || u.User != nil || (u.Port() != "" && u.Port() != "443") {
		return false
	}
	host := strings.ToLower(u.Hostname())
	return host == "aiplatform.googleapis.com" || strings.HasSuffix(host, "-aiplatform.googleapis.com") || vertexMultiRegionHost(host)
}

// vertexMultiRegionHost reports whether host is a Vertex AI rep endpoint,
// "aiplatform.<location>.rep.googleapis.com" (the eu and us multi-regions use
// this form): exactly one [a-z0-9-] label between the fixed prefix and suffix,
// so a look-alike host such as
// "aiplatform.eu.rep.googleapis.com.example.invalid" does not match.
func vertexMultiRegionHost(host string) bool {
	loc, ok := strings.CutPrefix(host, "aiplatform.")
	if !ok {
		return false
	}
	loc, ok = strings.CutSuffix(loc, ".rep.googleapis.com")
	if !ok || loc == "" {
		return false
	}
	for _, r := range loc {
		if (r < 'a' || r > 'z') && (r < '0' || r > '9') && r != '-' {
			return false
		}
	}
	return true
}

// vertexMultiRegionURL reports whether base names a multi-region Vertex AI host.
func vertexMultiRegionURL(base string) bool {
	u, err := url.Parse(base)
	if err != nil {
		return false
	}
	return vertexMultiRegionHost(strings.ToLower(u.Hostname()))
}
func (p *Provider) ID() string { return p.id }

// Address is where the requests go, for what is remembered of it.
func (p *Provider) Address() string { return p.baseURL }

// PriceTableName is "vertex_ai" on Vertex AI and "gemini" on the Gemini API,
// the names the price table keys each one's models under
// (providers.PriceTableNamer).
func (p *Provider) PriceTableName() string {
	return priceTableName(p.vertexAI)
}

// PriceTableNameFor is the PriceTableName a provider built on baseURL states,
// without building one.
func PriceTableNameFor(baseURL string) string {
	return priceTableName(isVertexAI(baseURL))
}

func priceTableName(vertexAI bool) string {
	if vertexAI {
		return "vertex_ai"
	}
	return "gemini"
}

// UpstreamModelName is the id every translated call sends the host for
// model (providers.UpstreamModelNamer). The native GenAI pass-through sends
// the model it is given as it is.
func (p *Provider) UpstreamModelName(model string) string {
	_, name := p.modelTarget(model)
	return name
}

// ClientTimeout reports the timeout on this provider's HTTP client. It bounds
// the whole exchange, a streamed body included, so it is a hard ceiling on any
// request this provider serves.
func (p *Provider) ClientTimeout() time.Duration { return p.httpClient.Timeout }

func (p *Provider) bearerToken() string {
	if p.tokenProvider != nil {
		return p.tokenProvider.Token()
	}
	return p.apiKey
}

// sentToken is the access token a request carried after all headers are set, so
// token invalidation and Vertex error withholding inspect the exact credential
// sent on the wire.
func sentToken(req *http.Request) string {
	auth := strings.TrimSpace(req.Header.Get("Authorization"))
	if len(auth) >= 7 && strings.EqualFold(auth[:7], "Bearer ") {
		return strings.TrimSpace(auth[7:])
	}
	return auth
}

// maxRedirects is what net/http's own default policy allows.
const maxRedirects = 10

// keepCredentialInOrigin decides what happens to this provider's credential
// when the upstream redirects.
//
// Go carries a custom header through every redirect and only strips the ones
// it knows, Authorization and Cookie among them. Putting the key in
// x-goog-api-key therefore made it follow a redirect anywhere the upstream
// pointed, including to plaintext. A downgrade is refused outright; a move
// away from the configured origin keeps going without the credential, so the
// request fails on authentication rather than handing the key to whoever
// answered.
//
// Every hop is judged against via[0], the origin the operator configured and
// trusted with the key — not against the hop before it. Go rebuilds each
// redirected request from the original, so a header dropped on one hop comes
// back on the next: comparing neighbours let A -> B -> B restore the
// credential at B, because the second hop looked like it stayed put.
func keepCredentialInOrigin(req *http.Request, via []*http.Request) error {
	if len(via) >= maxRedirects {
		return fmt.Errorf("stopped after %d redirects", maxRedirects)
	}
	origin := via[0].URL
	if origin.Scheme == "https" && req.URL.Scheme != "https" {
		return fmt.Errorf("refusing a redirect from https to %s: it would send the provider credential in plaintext", req.URL.Scheme)
	}
	if req.URL.Scheme != origin.Scheme || req.URL.Host != origin.Host {
		req.Header.Del("x-goog-api-key")
		req.Header.Del("Authorization")
	}
	return nil
}

// setAPIKey puts this provider's credential on the request.
//
// The key goes in a header, never in the URL. A failed call surfaces as a
// *url.Error carrying the whole URL, and that error reaches the client's 502
// body and the request log — so a key in the query string is a key published
// to anyone who can read either. The native pass-through path has always used
// this header; everything else used to append ?key= and leak it.
func (p *Provider) setAPIKey(req *http.Request) {
	if p.vertexAI || p.oauthBearer {
		if p.oauthBearer {
			req.Header.Del("x-goog-api-key")
		}
		if tok := p.bearerToken(); tok != "" {
			req.Header.Set("Authorization", "Bearer "+tok)
		}
		return
	}
	if p.apiKey != "" {
		req.Header.Set("x-goog-api-key", p.apiKey)
	}
}

// acquireSemaphore takes one of the entry's upstream slots. Its error, a
// provider_busy 503 once the queue wait ends or a gateway timeout when ctx
// ends first, is the call's answer: nothing was sent upstream.
func (p *Provider) acquireSemaphore(ctx context.Context) error {
	return p.slots.Acquire(ctx)
}

func (p *Provider) releaseSemaphore(ctx context.Context) {
	p.slots.Release(ctx)
}

// Admission is the instance's upstream slots (providers.SlotHolder).
func (p *Provider) Admission() *admission.Limiter { return p.slots }

// SupportsThoughtSignatureFallback reports that the native Gemini/Vertex
// adapter injects Google's documented skip_thought_signature_validator sentinel
// when an earlier assistant tool call carries no thought signature.
func (p *Provider) SupportsThoughtSignatureFallback() bool { return true }

// AddsSchema reports whether the schema of the answer goes out in another field than
// before, AddsToolSchemas whether that of a function does with more than before, and
// AddsParts whether a tool result does (server/added_parts.go).
func (p *Provider) AddsSchema(req *models.ChatCompletionRequest) bool {
	schema := models.AnswerSchema(req.ResponseFormat)
	return schema != nil && p.ServesNativeGenAI(req.Model) && !genaifmt.FitsResponseSchema(schema)
}

func (p *Provider) AddsToolSchemas(req *models.ChatCompletionRequest) bool {
	return p.ServesNativeGenAI(req.Model) && slices.ContainsFunc(req.Tools, func(t models.Tool) bool {
		return t.IsFunction() && len(t.Function.Parameters) > 0 && req.SaysMoreToGemini(t.Function.Parameters)
	})
}

// SentTools is req with the schemas of its functions as model is sent them here, for what
// they cost.
func (p *Provider) SentTools(model string, req *models.ChatCompletionRequest) *models.ChatCompletionRequest {
	if !p.ServesNativeGenAI(model) {
		return req
	}
	return models.WithGeminiToolSchemas(req)
}

func (p *Provider) AddsParts(req *models.ChatCompletionRequest) models.Added {
	api, model := p.modelTarget(req.Model)
	if api == vertexGemini {
		return models.AddsParts(models.RouteGemini, req)
	}
	partner, ok := p.partners[api].(interface {
		AddsParts(*models.ChatCompletionRequest) models.Added
	})
	if !ok {
		return models.AddsNothing
	}
	asked := *req
	asked.Model = model
	return partner.AddsParts(&asked)
}

// ChatRouteDrops reports drops only for an otherwise valid Gemini attempt.
func (p *Provider) ChatRouteDrops(req *models.ChatCompletionRequest) (models.ChatRoute, []string) {
	if req != nil && !p.ServesNativeGenAI(req.Model) {
		return "", nil
	}
	if req == nil || rejectUnsupportedTools(req.Tools, false) != nil {
		return models.RouteGemini, nil
	}
	prepared, err := prepareToolRequest(req)
	if err != nil {
		return models.RouteGemini, nil
	}
	drops := models.GeminiOmittedParams(prepared)
	// The choice of a function leaves the custom tools out of prepared already.
	if models.HasCustomTool(req.Tools) && !slices.Contains(drops, "custom_tools") {
		drops = append(drops, "custom_tools")
	}
	if fitLevel(buildThinkingConfig(prepared.Extra, false), resolveModelName(prepared.Model), p.vertexAI) {
		name := "reasoning_effort"
		if prepared.TranslatedFrom == "anthropic" {
			name = "thinking" // the field of a Messages client
		}
		drops = append(drops, name)
	}
	return models.RouteGemini, drops
}

func logToolPolicyDrops(req *models.ChatCompletionRequest) {
	if drops, names := models.GeminiToolPolicyWarning(req); len(drops) != 0 {
		slog.Warn("gemini drops unenforceable tool settings", "parameters", drops, "tool_names", names)
	}
}

// LackedTool is the refusal of a request for its custom tools, which Gemini does not have:
// one with no other tool, a call of one in the history, or a choice that allows only them.
func (p *Provider) LackedTool(req *models.ChatCompletionRequest) error {
	if !p.ServesNativeGenAI(req.Model) {
		return nil
	}
	if err := rejectUnsupportedTools(req.Tools, false); err != nil {
		return common.LackedTool(err)
	}
	_, err := prepareToolRequest(req)
	return common.LackedTool(err)
}

// prepareToolRequest selects the callable declarations before checking their
// schemas. Translation receives that same set; retries keep the caller's tools.
func prepareToolRequest(req *models.ChatCompletionRequest) (*models.ChatCompletionRequest, error) {
	if err := cmp.Or(common.RefuseCustomCalls("gemini", req), common.RefuseCustomChoice("gemini", req)); err != nil {
		return nil, err
	}
	for _, tool := range req.Tools {
		if !tool.IsFunction() && tool.HasNonDirectCallerPolicy() {
			return nil, models.ErrToolRefusal("unsupported_tool_policy", "gemini cannot enforce allowed_callers")
		}
	}
	allowed, err := models.ParseAllowedToolsChoice(req.ToolChoice)
	if err != nil {
		return nil, models.ErrToolRefusal("invalid_tool_choice", err.Error())
	}
	prepared := *req
	if allowed != nil {
		prepared.ToolChoice, _ = json.Marshal(allowed.Mode)
	} else {
		choice, err := parseToolChoice(req.ToolChoice)
		if err != nil {
			return nil, models.ErrToolRefusal("invalid_tool_choice", err.Error())
		}
		if choice != nil && len(choice.AllowedFunctionNames) != 0 {
			allowed = &models.AllowedToolsChoice{Names: choice.AllowedFunctionNames}
		}
	}
	if allowed != nil {
		prepared.Tools, err = allowed.Filter(req.Tools)
		if err != nil {
			return nil, models.ErrToolRefusal("invalid_tool_choice", err.Error())
		}
		if common.OnlyCustomTools(prepared.Tools) {
			return nil, common.ErrNoCustomTools("gemini")
		}
	} else {
		prepared.Tools = slices.Clone(req.Tools)
	}
	// Refuse unenforceable parallel_tool_calls=false (or native
	// disable_parallel_tool_use) on Gemini whenever tools are callable.
	if len(prepared.Tools) > 0 && !geminiToolChoiceIsNone(prepared.ToolChoice) && geminiDisablesParallelTools(req) {
		return nil, models.ErrToolRefusal("unsupported_tool_policy", "gemini cannot enforce parallel_tool_calls=false")
	}
	// Mixed strict and non-strict function tool sets under AUTO degrade to AUTO
	// with normalizeToolSchema and strict_unsupported/strict drop observability
	// (models.GeminiToolPolicyWarning) rather than upgrading to request-wide
	// VALIDATED (which can fail Vertex grammar compilation on unconstrained
	// non-strict schemas such as dict[str, Any] = {"type":"object"}) or refusing
	// mixed-strict frameworks like PydanticAI.
	if !enforcesSchemas(&prepared) {
		for i := range prepared.Tools {
			tool := &prepared.Tools[i]
			fn := &tool.Function
			if tool.IsFunction() && fn.Strict != nil && *fn.Strict && len(fn.Parameters) != 0 {
				fn.Parameters, _ = req.GeminiTool(fn.Parameters)
			}
		}
		return &prepared, nil
	}
	for i := range prepared.Tools {
		tool := &prepared.Tools[i]
		fn := &tool.Function
		if !tool.IsFunction() || fn.Strict == nil || !*fn.Strict || len(fn.Parameters) == 0 {
			continue
		}
		params, ok := strictToolSchema(fn.Parameters)
		if !ok {
			return nil, models.ErrToolRefusal("unsupported_tool_schema", "gemini cannot preserve a strict tool schema in this request")
		}
		fn.Parameters = params
	}
	return &prepared, nil
}

func geminiToolChoiceIsNone(raw json.RawMessage) bool {
	choice, _ := parseToolChoice(raw)
	return choice != nil && choice.Mode == "NONE"
}

func geminiDisablesParallelTools(req *models.ChatCompletionRequest) bool {
	if req == nil {
		return false
	}
	if req.ParallelToolCalls != nil && !*req.ParallelToolCalls {
		return true
	}
	if len(req.ToolChoice) == 0 {
		return false
	}
	var obj struct {
		DisableParallelToolUse *bool `json:"disable_parallel_tool_use"`
	}
	if json.Unmarshal(req.ToolChoice, &obj) == nil && obj.DisableParallelToolUse != nil && *obj.DisableParallelToolUse {
		return true
	}
	return false
}

func enforcesSchemas(req *models.ChatCompletionRequest) bool {
	choice, _ := parseToolChoice(req.ToolChoice)
	if choice != nil && choice.Mode != "AUTO" {
		return choice.Mode == "ANY"
	}
	functions := 0
	for _, tool := range req.Tools {
		if !tool.IsFunction() {
			continue
		}
		if tool.Function.Strict == nil || !*tool.Function.Strict {
			return false
		}
		functions++
	}
	return functions > 0
}

// ChatCompletion sends a non-streaming request to Gemini.
func (p *Provider) ChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	if api, model := p.modelTarget(req.Model); api != vertexGemini {
		return p.chatPartner(ctx, req, api, model)
	}
	if err := RejectUnsupportedTools(req.Tools); err != nil {
		return nil, err
	}

	req, err := prepareToolRequest(req)
	if err != nil {
		return nil, err
	}
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, err
	}
	defer p.releaseSemaphore(ctx)

	gr, model, err := translateRequest(req)
	if err != nil {
		return nil, err
	}
	fitThinking(gr, model, p.vertexAI)
	logToolPolicyDrops(req)

	var resp *models.ChatCompletionResponse
	err = p.withUserTurn(ctx, gr, model, func(ctx context.Context) (err error) {
		resp, err = p.generate(ctx, gr, model)
		return err
	})
	return resp, err
}

// generate sends one request that is not streamed.
func (p *Provider) generate(ctx context.Context, gr *geminiRequest, model string) (*models.ChatCompletionResponse, error) {
	body, err := json.Marshal(gr)
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("gemini: marshaling request: %v", err))
	}

	url := buildURL(p.baseURL, model, false)

	httpReq, err := http.NewRequestWithContext(ctx, "POST", url, bytes.NewReader(body))
	if err != nil {
		return nil, models.ErrInternal("gemini: creating request: " + withoutURL(err))
	}

	httpReq.Header.Set("Content-Type", "application/json")
	p.setAPIKey(httpReq)
	for k, v := range p.headers {
		if p.oauthBearer && strings.EqualFold(k, "x-goog-api-key") {
			continue
		}
		httpReq.Header.Set(k, v)
	}
	sentSecret := sentToken(httpReq)

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("gemini: request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, "gemini: request failed: "+transportFailure(err))
	}
	defer resp.Body.Close()

	respBody, err := answer.Read(ctx, resp, 10*1024*1024)
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "gemini: reading response")
	}

	if resp.StatusCode != http.StatusOK {
		if resp.StatusCode == http.StatusUnauthorized && p.tokenProvider != nil {
			p.tokenProvider.Invalidate(sentToken(httpReq))
		}
		apiErr := p.parseError(resp.StatusCode, respBody, sentSecret)
		if apiErr != nil && (resp.StatusCode == http.StatusTooManyRequests || resp.StatusCode == http.StatusServiceUnavailable) {
			if ra := strings.TrimSpace(resp.Header.Get("Retry-After")); ra != "" {
				apiErr.RetryAfter = ra
			}
		}
		return nil, apiErr
	}

	var gr2 geminiResponse
	if err := answer.Unmarshal(ctx, respBody, &gr2); err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("gemini: parsing response: %v", err))
	}

	return translateResponse(&gr2, model), nil
}

// maxStreamData bounds the data of one SSE event. An image arrives whole, as base64
// in a single event, so the bound is the one that the native GenAI relay has. The
// scanner starts small and grows only for an event that needs more.
const maxStreamData = streaming.MaxEventBytes

var errStreamDataTooLarge = fmt.Errorf("SSE event data exceeds %d MiB", maxStreamData>>20)

// nextStreamData joins the data fields of one SSE event, ending at a blank
// line or a clean EOF. maxStreamData bounds the whole payload, and comments and
// other fields are not kept.
func nextStreamData(scanner *bufio.Scanner) (string, error) {
	var data strings.Builder
	for scanner.Scan() {
		line := scanner.Bytes()
		if len(line) == 0 {
			if data.Len() > 0 {
				break
			}
			continue
		}
		field, value, _ := bytes.Cut(line, []byte(":"))
		if string(field) != "data" {
			continue
		}
		value = bytes.TrimPrefix(value, []byte(" "))
		// The previous field's newline counts only if another field follows.
		if data.Len()+len(value) > maxStreamData {
			return "", errStreamDataTooLarge
		}
		data.Write(value)
		data.WriteByte('\n')
	}
	if err := scanner.Err(); err != nil {
		return "", err
	}
	if data.Len() == 0 {
		return "", io.EOF
	}
	event := strings.TrimSuffix(data.String(), "\n")
	return event, answer.Check(event)
}

// openStream sends one streamed request. It returns the answer, whose body the caller
// closes, and the token that the request was sent with.
func (p *Provider) openStream(ctx context.Context, gr *geminiRequest, model string) (*http.Response, string, error) {
	body, err := json.Marshal(gr)
	if err != nil {
		return nil, "", models.ErrInternal(fmt.Sprintf("gemini: marshaling request: %v", err))
	}

	httpReq, err := http.NewRequestWithContext(ctx, "POST", buildURL(p.baseURL, model, true), bytes.NewReader(body))
	if err != nil {
		return nil, "", models.ErrInternal("gemini: creating request: " + withoutURL(err))
	}

	httpReq.Header.Set("Content-Type", "application/json")
	httpReq.Header.Set("Accept", "text/event-stream")
	p.setAPIKey(httpReq)
	for k, v := range p.headers {
		if p.oauthBearer && strings.EqualFold(k, "x-goog-api-key") {
			continue
		}
		httpReq.Header.Set(k, v)
	}
	sentSecret := sentToken(httpReq)

	resp, err := common.DoStream(p.httpClient, httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, "", models.ErrGatewayTimeout("gemini: request timed out")
		}
		return nil, "", models.ErrUpstreamProvider(0, "gemini: request failed: "+transportFailure(err))
	}
	if resp.StatusCode == http.StatusOK {
		return resp, sentSecret, nil
	}
	defer resp.Body.Close()

	if resp.StatusCode == http.StatusUnauthorized && p.tokenProvider != nil {
		p.tokenProvider.Invalidate(sentToken(httpReq))
	}
	respBody, readErr := io.ReadAll(io.LimitReader(resp.Body, 1024*1024))
	if readErr != nil {
		return nil, "", models.ErrUpstreamProvider(resp.StatusCode,
			fmt.Sprintf("gemini: error (HTTP %d), failed to read body: %v", resp.StatusCode, readErr))
	}
	apiErr := p.parseError(resp.StatusCode, respBody, sentSecret)
	if apiErr != nil && (resp.StatusCode == http.StatusTooManyRequests || resp.StatusCode == http.StatusServiceUnavailable) {
		if ra := strings.TrimSpace(resp.Header.Get("Retry-After")); ra != "" {
			apiErr.RetryAfter = ra
		}
	}
	return nil, "", apiErr
}

// StreamChatCompletion sends a streaming request to Gemini.
func (p *Provider) StreamChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	if api, model := p.modelTarget(req.Model); api != vertexGemini {
		return p.streamPartner(ctx, req, api, model)
	}
	// Capture routing fields before returning, not after the goroutine waits
	// for admission. Nested payloads remain read-only for the call's lifetime.
	snapshot := *req
	req = &snapshot
	chunks := make(chan models.StreamChunk, 64)
	errs := make(chan error, 1)

	go func() {
		defer close(chunks)
		defer close(errs)

		if err := RejectUnsupportedTools(req.Tools); err != nil {
			errs <- err
			return
		}

		req, err := prepareToolRequest(req)
		if err != nil {
			errs <- err
			return
		}

		if err := p.acquireSemaphore(ctx); err != nil {
			errs <- err
			return
		}
		defer p.releaseSemaphore(ctx)

		gr, model, err := translateRequest(req)
		if err != nil {
			errs <- err
			return
		}
		fitThinking(gr, model, p.vertexAI)
		logToolPolicyDrops(req)

		upstreamCtx, cancelUpstream := context.WithCancel(ctx)
		defer cancelUpstream()
		var resp *http.Response
		var sentSecret string
		err = p.withUserTurn(upstreamCtx, gr, model, func(ctx context.Context) (err error) {
			resp, sentSecret, err = p.openStream(ctx, gr, model)
			return err
		})
		if err != nil {
			errs <- err
			return
		}
		defer resp.Body.Close()

		models.MarkStreamAccepted(ctx)
		scanner := bufio.NewScanner(resp.Body)
		scanner.Buffer(make([]byte, 0, common.StreamBuffer), maxStreamData+len("data: \r\n"))

		state := newStreamState(model)
		sent := false

		for {
			data, err := nextStreamData(scanner)
			if err != nil {
				// Its finish reason ends the stream below, so none has come. A stream
				// that ends before any chunk is the server's to judge.
				if err == io.EOF && ctx.Err() == nil && sent {
					errs <- models.ErrStreamEnded("upstream stream ended before completing")
				}
				if err != io.EOF && ctx.Err() == nil {
					if errors.Is(err, errStreamDataTooLarge) || errors.Is(err, bufio.ErrTooLong) {
						errs <- models.ErrUpstreamProvider(0, fmt.Sprintf("gemini: stream read: %v", err))
					} else {
						errs <- common.ReadError(err, 0, "gemini: stream read")
					}
				}
				return
			}
			if data == "" {
				continue
			}

			// A failing upstream sends an error object in place of a chunk.
			if apiErr := p.errorEvent(data, sentSecret); apiErr != nil {
				errs <- apiErr
				return
			}

			var chunk *models.StreamChunk
			answer.EventInTurn(ctx, len(data), func() { chunk, err = state.parseStreamData(data) })
			if state.begun {
				models.StreamStarted(ctx)
			}
			if err != nil {
				var apiErr *models.APIError
				if errors.As(err, &apiErr) {
					errs <- apiErr
					return
				}
				slog.Warn("gemini: error parsing stream data",
					models.ErrorTypeAttr(err),
					"provider", p.id,
				)
				continue
			}

			if chunk != nil && len(chunk.Choices) > 0 {
				finished := false
				for _, choice := range chunk.Choices {
					if choice.FinishReason != nil && *choice.FinishReason != "" {
						finished = true
						break
					}
				}
				select {
				case chunks <- *chunk:
					sent = true
				case <-ctx.Done():
					return
				}
				// Gemini may keep the HTTP stream open after its terminal candidate.
				// Close our stream as soon as the finish reason arrives so callers
				// receive their final message event without waiting for EOF.
				if finished {
					if !chunk.Usage.HasCompletionTokens() {
						sendLateUsage(ctx, cancelUpstream, scanner, state, chunks)
					}
					cancelUpstream()
					return
				}
				answer.Taken(ctx, chunks, len(data))
			}
		}
	}()

	return chunks, errs
}

// ListModels returns available models. Gemini has a list models endpoint but
// we return empty for now — models are configured via provider config.
func (p *Provider) ListModels(ctx context.Context) ([]models.ModelObject, error) {
	return nil, nil
}

// --- GenAINativeProvider implementation (native Google GenAI pass-through) ---

// GenerateContent sends a raw Google GenAI generateContent request.
func (p *Provider) GenerateContent(ctx context.Context, model string, reqBody []byte, headers map[string]string) ([]byte, int, http.Header, error) {
	return p.doGenAIRequest(ctx, model, "generateContent", reqBody, headers)
}

// GenAICountTokens sends a raw Google GenAI countTokens request.
func (p *Provider) GenAICountTokens(ctx context.Context, model string, reqBody []byte, headers map[string]string) ([]byte, int, http.Header, error) {
	return p.doGenAIRequest(ctx, model, "countTokens", reqBody, headers)
}

// EmbedContent sends a raw Google GenAI embedContent request.
func (p *Provider) EmbedContent(ctx context.Context, model string, reqBody []byte, headers map[string]string) ([]byte, int, http.Header, error) {
	return p.doGenAIRequest(ctx, model, "embedContent", reqBody, headers)
}

// StreamGenerateContent sends a streaming Google GenAI request.
func (p *Provider) StreamGenerateContent(ctx context.Context, model string, reqBody []byte, headers map[string]string) (io.ReadCloser, int, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, 0, err
	}
	// Semaphore released when caller closes the stream.

	url := p.buildNativeURL(model, "streamGenerateContent") + "?alt=sse"

	httpReq, err := http.NewRequestWithContext(ctx, "POST", url, bytes.NewReader(reqBody))
	if err != nil {
		p.releaseSemaphore(ctx)
		return nil, 0, models.ErrInternal("gemini: streaming request could not be built")
	}

	p.setNativeGenAIHeaders(httpReq, headers)
	sentSecret := sentToken(httpReq)

	resp, err := common.DoStream(p.httpClient, httpReq)
	if err != nil {
		p.releaseSemaphore(ctx)
		if common.TimedOut(ctx, err) {
			return nil, 0, models.ErrGatewayTimeout("gemini: streaming request timed out")
		}
		return nil, 502, models.ErrUpstreamProvider(0, "gemini: streaming request failed: "+common.NativeRelayFailure(err))
	}

	if resp.StatusCode >= 400 {
		defer resp.Body.Close()
		p.releaseSemaphore(ctx)
		if resp.StatusCode == http.StatusUnauthorized && p.tokenProvider != nil {
			p.tokenProvider.Invalidate(sentSecret)
		}
		respBody, _ := io.ReadAll(io.LimitReader(resp.Body, 1024*1024))
		if strings.TrimSpace(sentSecret) != "" {
			if withheld := p.parseError(resp.StatusCode, respBody, sentSecret); withheld != nil && withheld.InspectedUpstreamRejection() != nil {
				return nil, resp.StatusCode, withheld
			}
		}
		refusal := common.NativeHTTPError(resp.StatusCode, respBody, p.apiKey, sentSecret)
		refusal.RetryAfter = strings.TrimSpace(resp.Header.Get("Retry-After"))
		return nil, resp.StatusCode, refusal
	}

	body := resp.Body
	if strings.TrimSpace(sentSecret) != "" {
		body = newVertexSSEFilter(body, p, sentSecret)
	}

	return &semaphoreReadCloser{ReadCloser: body, release: func() { p.releaseSemaphore(ctx) }}, resp.StatusCode, nil
}

// doGenAIRequest is a shared helper for non-streaming native GenAI requests. The
// headers are the answer's: Retry-After goes back to the caller of a refused call.
func (p *Provider) doGenAIRequest(ctx context.Context, model string, action string, reqBody []byte, headers map[string]string) ([]byte, int, http.Header, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, 0, nil, err
	}
	defer p.releaseSemaphore(ctx)

	url := p.buildNativeURL(model, action)

	httpReq, err := http.NewRequestWithContext(ctx, "POST", url, bytes.NewReader(reqBody))
	if err != nil {
		return nil, 0, nil, models.ErrInternal("gemini: native request could not be built")
	}

	p.setNativeGenAIHeaders(httpReq, headers)
	sentSecret := sentToken(httpReq)

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, 0, nil, models.ErrGatewayTimeout("gemini: native request timed out")
		}
		return nil, 502, nil, models.ErrUpstreamProvider(0, "gemini: native request failed: "+common.NativeRelayFailure(err))
	}
	defer resp.Body.Close()

	respBody, err := answer.Read(ctx, resp, 10*1024*1024)
	if err != nil {
		return nil, resp.StatusCode, nil, common.RelayReadError(err, resp.StatusCode, "gemini native response")
	}
	if resp.StatusCode >= 400 {
		if resp.StatusCode == http.StatusUnauthorized && p.tokenProvider != nil {
			p.tokenProvider.Invalidate(sentSecret)
		}
		if strings.TrimSpace(sentSecret) != "" {
			if withheld := p.parseError(resp.StatusCode, respBody, sentSecret); withheld != nil && withheld.InspectedUpstreamRejection() != nil {
				return nil, resp.StatusCode, resp.Header, nil
			}
		}
		// The adapter's own keys go first, exactly: the shared patterns do not
		// know every key's shape, and may rewrite only part of one.
		models.SetRemovedErrorSecrets(ctx, string(respBody), p.apiKey, sentSecret)
		respBody = []byte(models.RemoveNamedSecrets(string(respBody), p.apiKey, sentSecret))
		respBody = streaming.RedactErrorEvent(streaming.Event{Raw: respBody}).Raw
	}

	return respBody, resp.StatusCode, resp.Header, nil
}

// buildNativeURL constructs the upstream URL for native GenAI requests. The
// model is the caller's, taken from the request path, and goes in as one
// escaped path segment: a '%', '?', '#' or '/' in it can neither break the URL
// nor change which path or query the upstream gets.
func (p *Provider) buildNativeURL(model string, action string) string {
	model = url.PathEscape(model)
	if p.vertexAI {
		if strings.Contains(p.baseURL, "/projects/") {
			return fmt.Sprintf("%s/publishers/google/models/%s:%s", p.baseURL, model, action)
		}
		return fmt.Sprintf("%s/v1beta1/models/%s:%s", p.baseURL, model, action)
	}
	return fmt.Sprintf("%s/v1beta/models/%s:%s", p.baseURL, model, action)
}

// setNativeGenAIHeaders sets headers for native GenAI pass-through requests.
//
// Upstream authenticates with this provider's configured credential, on the
// Gemini API and on Vertex AI alike. Caller headers are limited to the ones
// genaifmt allows, and the credential is set after every other header, so no
// caller header can replace it or travel next to it.
func (p *Provider) setNativeGenAIHeaders(req *http.Request, headers map[string]string) {
	req.Header.Set("Content-Type", "application/json")

	// Forward allowed caller-provided headers (e.g., x-goog-api-client).
	for k, v := range headers {
		if genaifmt.IsForwardedHeader(k) {
			req.Header.Set(k, v)
		}
	}

	// Apply provider config headers (lower priority — don't overwrite).
	for k, v := range p.headers {
		if req.Header.Get(k) == "" {
			req.Header.Set(k, v)
		}
	}

	p.setAPIKey(req)
}

// vertexSSEFilter inspects SSE events on a Vertex-authenticated native GenAI
// stream so mid-stream upstream error frames that carry a 401/403 status, echo
// the request bearer token, or exceed the error inspection bound are replaced
// with a gateway-owned error frame before the handler relays or logs them.
type vertexSSEFilter struct {
	body       io.ReadCloser
	events     *streaming.EventReader
	provider   *Provider
	sentSecret string
	pending    []byte
	eof        bool
}

func newVertexSSEFilter(body io.ReadCloser, provider *Provider, sentSecret string) *vertexSSEFilter {
	return &vertexSSEFilter{
		body:       body,
		events:     streaming.NewEventReader(body),
		provider:   provider,
		sentSecret: sentSecret,
	}
}

func (f *vertexSSEFilter) Read(p []byte) (int, error) {
	if len(p) == 0 {
		return 0, nil
	}
	for len(f.pending) == 0 {
		if f.eof {
			return 0, io.EOF
		}
		ev, err := f.events.Next()
		if err != nil && err != io.EOF {
			return 0, err
		}
		if err == io.EOF {
			f.eof = true
		}
		if len(ev.Raw) > 0 {
			f.pending = f.filterEvent(ev)
		}
	}
	n := copy(p, f.pending)
	f.pending = f.pending[n:]
	return n, nil
}

func (f *vertexSSEFilter) filterEvent(ev streaming.Event) []byte {
	data := bytes.TrimSpace(ev.Data())
	if len(data) == 0 {
		if errorBodyEchoesSecret(ev.Raw, f.sentSecret) {
			slog.Warn("gemini: upstream error body withheld",
				"provider", f.provider.id,
				"upstream_status", http.StatusBadGateway,
			)
			return genaifmt.StreamErrorEvent(&models.APIError{
				Status:  http.StatusBadGateway,
				Code:    fmt.Sprintf("provider_%d", http.StatusBadGateway),
				Message: "upstream reported an error in the stream",
			})
		}
		return ev.Raw
	}
	isErr := parseStreamError(string(data)) != nil ||
		bytes.HasPrefix(data, []byte(`{"error"`)) ||
		(len(data) > 0 && data[0] == '[' && bytes.Contains(data, []byte(`"error"`)))
	if !isErr {
		return ev.Raw
	}
	if withheld := f.provider.parseError(http.StatusBadGateway, data, f.sentSecret); withheld != nil && withheld.InspectedUpstreamRejection() != nil {
		if withheld.Status == http.StatusUnauthorized && f.provider.tokenProvider != nil {
			f.provider.tokenProvider.Invalidate(f.sentSecret)
		}
		return genaifmt.StreamErrorEvent(&models.APIError{
			Status:  withheld.Status,
			Code:    withheld.Code,
			Message: "upstream reported an error in the stream",
		})
	}
	return ev.Raw
}

func (f *vertexSSEFilter) Close() error {
	return f.body.Close()
}

// semaphoreReadCloser wraps an io.ReadCloser to release a semaphore on Close.
type semaphoreReadCloser struct {
	io.ReadCloser
	release func()
}

func (s *semaphoreReadCloser) Close() error {
	err := s.ReadCloser.Close()
	s.release()
	return err
}

// Close releases resources.
func (p *Provider) Close() error {
	p.slots.Close()
	p.httpClient.CloseIdleConnections()
	return nil
}

// OutputLimitVendor implements providers.OutputLimitVendor.
func (p *Provider) OutputLimitVendor() string {
	if googleVertexEndpoint(p.baseURL) {
		return "google"
	}
	return common.VendorAt(p.baseURL, "google", "generativelanguage.googleapis.com")
}

// DocumentsAnswerSchemas implements providers.DocumentsAnswerSchemas:
// https://ai.google.dev/gemini-api/docs/structured-output
// https://docs.cloud.google.com/vertex-ai/generative-ai/docs/multimodal/control-generated-output
func (p *Provider) DocumentsAnswerSchemas() bool { return p.OutputLimitVendor() != "" }
