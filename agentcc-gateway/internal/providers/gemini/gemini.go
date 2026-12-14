package gemini

import (
	"bufio"
	"bytes"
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
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/genaifmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	"github.com/futureagi/agentcc-gateway/internal/providers/gauth"
)

type Provider struct {
	id            string
	baseURL       string
	apiKey        string
	vertexAI      bool
	tokenProvider *gauth.TokenProvider
	httpClient    *http.Client
	nativeClient  *http.Client
	semaphore     chan struct{}
	headers       map[string]string
}

func New(id string, cfg config.ProviderConfig) (*Provider, error) {
	timeout := cfg.DefaultTimeout
	if timeout == 0 {
		timeout = 120 * time.Second
	}

	maxConcurrent := cfg.MaxConcurrent
	if maxConcurrent == 0 {
		maxConcurrent = 100
	}

	poolSize := cfg.ConnPoolSize
	if poolSize == 0 {
		poolSize = 100
	}

	transport := &http.Transport{
		MaxIdleConns:        poolSize,
		MaxIdleConnsPerHost: poolSize,
		IdleConnTimeout:     90 * time.Second,
		ForceAttemptHTTP2:   true,
		DialContext:         cfg.DialContext,
	}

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
		id:       id,
		baseURL:  baseURL,
		apiKey:   cfg.APIKey,
		vertexAI: vertexAI,
		httpClient: &http.Client{
			Transport:     transport,
			Timeout:       timeout,
			CheckRedirect: keepCredentialInOrigin,
		},
		nativeClient: common.NewNativeRelayClient(transport, timeout),
		semaphore:    make(chan struct{}, maxConcurrent),
		headers:      cfg.Headers,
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
			if cfg.CredentialsFile == "" && cfg.ServiceAccountJSON == "" {
				slog.Warn("Vertex ambient credentials unavailable; provider starting without a bearer token", "provider", id)
				return p, nil
			}
			return nil, fmt.Errorf("gemini: vertex ai credentials: %w", err)
		}
		p.tokenProvider = tp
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

// PriceTableName is "vertex_ai" on Vertex AI and "gemini" on the Gemini API,
// the names the price table keys each one's models under.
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
	if p.vertexAI {
		if tok := p.bearerToken(); tok != "" {
			req.Header.Set("Authorization", "Bearer "+tok)
		}
		return
	}
	if p.apiKey != "" {
		req.Header.Set("x-goog-api-key", p.apiKey)
	}
}

func (p *Provider) acquireSemaphore(ctx context.Context) error {
	select {
	case p.semaphore <- struct{}{}:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

func (p *Provider) releaseSemaphore() {
	<-p.semaphore
}

// ChatRouteDrops reports drops only for an otherwise valid Gemini attempt.
func (p *Provider) ChatRouteDrops(req *models.ChatCompletionRequest) (models.ChatRoute, []string) {
	if req == nil || rejectUnsupportedTools(req.Tools, false) != nil {
		return models.RouteGemini, nil
	}
	prepared, err := prepareToolRequest(req)
	if err != nil {
		return models.RouteGemini, nil
	}
	return models.RouteGemini, models.GeminiOmittedParams(prepared)
}

func logToolPolicyDrops(req *models.ChatCompletionRequest) {
	if drops, names := models.GeminiToolPolicyWarning(req); len(drops) != 0 {
		slog.Warn("gemini drops unenforceable tool settings", "parameters", drops, "tool_names", names)
	}
}

// prepareToolRequest selects the callable declarations before checking their
// schemas. Translation receives that same set; retries keep the caller's tools.
func prepareToolRequest(req *models.ChatCompletionRequest) (*models.ChatCompletionRequest, error) {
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
		// Any other tool_choice must map to a Gemini function-calling config or be
		// refused. The message is constant so the 400 does not reflect the request.
		choice, err := parseToolChoice(req.ToolChoice)
		if err != nil {
			return nil, models.ErrToolRefusal("invalid_tool_choice", err.Error())
		}
		// A named choice declares only the function it names.
		if choice != nil && len(choice.AllowedFunctionNames) != 0 {
			allowed = &models.AllowedToolsChoice{Names: choice.AllowedFunctionNames}
		}
	}
	if allowed != nil {
		prepared.Tools, err = allowed.Filter(req.Tools)
		if err != nil {
			return nil, models.ErrToolRefusal("invalid_tool_choice", err.Error())
		}
	} else {
		prepared.Tools = slices.Clone(req.Tools)
	}
	if !enforcesSchemas(&prepared) {
		// The schemas go out unenforced, so a strict one has nothing to
		// preserve here. Translation skips normalizing strict functions, so
		// drop the keywords Gemini does not accept here, as for any other
		// function.
		for i := range prepared.Tools {
			tool := &prepared.Tools[i]
			fn := &tool.Function
			if tool.IsFunction() && fn.Strict != nil && *fn.Strict && len(fn.Parameters) != 0 {
				fn.Parameters = normalizeToolSchema(fn.Parameters)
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
			// A tool refusal with a constant message, like the others above: it
			// stays out of provider health and does not echo the caller's names.
			return nil, models.ErrToolRefusal("unsupported_tool_schema", "gemini cannot preserve a strict tool schema in this request")
		}
		fn.Parameters = params
	}
	return &prepared, nil
}

// enforcesSchemas reports whether translateRequest sends a mode in which
// Gemini holds a call to its function's schema: ANY whenever the choice asks
// for it, or VALIDATED in place of an omitted or AUTO choice when every
// function is strict. NONE allows no call, and a mixed set under AUTO goes out
// without schema enforcement.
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
	if err := RejectUnsupportedTools(req.Tools); err != nil {
		return nil, err
	}

	req, err := prepareToolRequest(req)
	if err != nil {
		return nil, err
	}
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, models.ErrGatewayTimeout("gemini: concurrency limit reached")
	}
	defer p.releaseSemaphore()

	gr, model := translateRequest(req)

	body, err := json.Marshal(gr)
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("gemini: marshaling request: %v", err))
	}

	url := buildURL(p.baseURL, model, false)

	httpReq, err := http.NewRequestWithContext(ctx, "POST", url, bytes.NewReader(body))
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("gemini: creating request: %v", err))
	}

	httpReq.Header.Set("Content-Type", "application/json")
	p.setAPIKey(httpReq)
	for k, v := range p.headers {
		httpReq.Header.Set(k, v)
	}
	sentSecret := sentToken(httpReq)

	logToolPolicyDrops(req)
	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("gemini: request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("gemini: request failed: %s", common.TransportCause(err)))
	}
	defer resp.Body.Close()

	respBody, err := io.ReadAll(io.LimitReader(resp.Body, 10*1024*1024))
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "gemini: reading response")
	}

	if resp.StatusCode != http.StatusOK {
		if resp.StatusCode == http.StatusUnauthorized && p.tokenProvider != nil {
			p.tokenProvider.Invalidate(sentToken(httpReq))
		}
		return nil, p.parseError(resp.StatusCode, respBody, sentSecret)
	}

	var gr2 geminiResponse
	if err := json.Unmarshal(respBody, &gr2); err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("gemini: parsing response: %v", err))
	}

	return translateResponse(&gr2, model), nil
}

const maxStreamData = 1 << 20

// errStreamDataTooLarge is a fixed local message with no URL or credential in
// it, so the stream loop reports it as is rather than as a transport failure.
var errStreamDataTooLarge = errors.New("SSE event data exceeds 1 MiB")

// nextStreamData joins the data fields of one SSE event, ending at a blank
// line or a clean EOF. Keep Gemini's 1 MiB bound across the whole payload
// without buffering comments and other fields.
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
	return strings.TrimSuffix(data.String(), "\n"), nil
}

// StreamChatCompletion sends a streaming request to Gemini.
func (p *Provider) StreamChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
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
			errs <- models.ErrGatewayTimeout("gemini: concurrency limit reached")
			return
		}
		defer p.releaseSemaphore()

		gr, model := translateRequest(req)

		body, err := json.Marshal(gr)
		if err != nil {
			errs <- models.ErrInternal(fmt.Sprintf("gemini: marshaling request: %v", err))
			return
		}

		url := buildURL(p.baseURL, model, true)

		upstreamCtx, cancelUpstream := context.WithCancel(ctx)
		defer cancelUpstream()
		httpReq, err := http.NewRequestWithContext(upstreamCtx, "POST", url, bytes.NewReader(body))
		if err != nil {
			errs <- models.ErrInternal(fmt.Sprintf("gemini: creating request: %v", err))
			return
		}

		httpReq.Header.Set("Content-Type", "application/json")
		httpReq.Header.Set("Accept", "text/event-stream")
		p.setAPIKey(httpReq)
		for k, v := range p.headers {
			httpReq.Header.Set(k, v)
		}
		sentSecret := sentToken(httpReq)

		logToolPolicyDrops(req)
		resp, err := p.httpClient.Do(httpReq)
		if err != nil {
			if common.TimedOut(ctx, err) {
				errs <- models.ErrGatewayTimeout("gemini: request timed out")
				return
			}
			errs <- models.ErrUpstreamProvider(0, fmt.Sprintf("gemini: request failed: %s", common.TransportCause(err)))
			return
		}
		defer resp.Body.Close()

		if resp.StatusCode != http.StatusOK {
			if resp.StatusCode == http.StatusUnauthorized && p.tokenProvider != nil {
				p.tokenProvider.Invalidate(sentToken(httpReq))
			}
			respBody, readErr := io.ReadAll(io.LimitReader(resp.Body, 1024*1024))
			if readErr != nil {
				errs <- models.ErrUpstreamProvider(resp.StatusCode,
					fmt.Sprintf("gemini: error (HTTP %d), failed to read body: %v", resp.StatusCode, readErr))
				return
			}
			errs <- p.parseError(resp.StatusCode, respBody, sentSecret)
			return
		}

		scanner := bufio.NewScanner(resp.Body)
		scanner.Buffer(make([]byte, 0, 64*1024), maxStreamData+len("data: \r\n"))

		state := newStreamState(model)

		for {
			data, err := nextStreamData(scanner)
			if err != nil {
				switch {
				case err == io.EOF || ctx.Err() != nil:
				case errors.Is(err, errStreamDataTooLarge):
					errs <- models.ErrUpstreamProvider(0, "gemini: stream read: "+err.Error())
				default:
					errs <- common.ReadError(err, 0, "gemini: stream read")
				}
				return
			}
			if data == "" {
				continue
			}

			// A failing upstream sends an error object in place of a chunk. Read it
			// through parseError so Vertex bodies that echo the bearer token are
			// withheld, and drop a token the upstream rejected.
			if isStreamErrorEvent(data) {
				apiErr := p.parseError(http.StatusBadGateway, []byte(data), sentSecret)
				if apiErr.Status == http.StatusUnauthorized && p.tokenProvider != nil {
					p.tokenProvider.Invalidate(sentToken(httpReq))
				}
				errs <- apiErr
				return
			}

			chunk, err := state.parseStreamData(data)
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
				case <-ctx.Done():
					return
				}
				// Gemini may keep the HTTP stream open after its terminal candidate.
				// Close our stream as soon as the finish reason arrives so callers
				// receive their final message event without waiting for EOF.
				if finished {
					cancelUpstream()
					return
				}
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
func (p *Provider) GenerateContent(ctx context.Context, model string, reqBody []byte, headers map[string]string) ([]byte, int, error) {
	return p.doGenAIRequest(ctx, model, "generateContent", reqBody, headers)
}

// GenAICountTokens sends a raw Google GenAI countTokens request.
func (p *Provider) GenAICountTokens(ctx context.Context, model string, reqBody []byte, headers map[string]string) ([]byte, int, error) {
	return p.doGenAIRequest(ctx, model, "countTokens", reqBody, headers)
}

// EmbedContent sends a raw Google GenAI embedContent request.
func (p *Provider) EmbedContent(ctx context.Context, model string, reqBody []byte, headers map[string]string) ([]byte, int, error) {
	return p.doGenAIRequest(ctx, model, "embedContent", reqBody, headers)
}

// StreamGenerateContent sends a streaming Google GenAI request.
func (p *Provider) StreamGenerateContent(ctx context.Context, model string, reqBody []byte, headers map[string]string) (io.ReadCloser, int, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, 0, models.ErrGatewayTimeout("gemini: concurrency limit reached")
	}
	// Semaphore released when caller closes the stream.

	url := p.buildNativeURL(model, "streamGenerateContent") + "?alt=sse"

	httpReq, err := http.NewRequestWithContext(ctx, "POST", url, bytes.NewReader(reqBody))
	if err != nil {
		p.releaseSemaphore()
		return nil, 0, models.ErrInternal(fmt.Sprintf("gemini: creating native stream request: %v", err))
	}

	p.setNativeGenAIHeaders(httpReq, headers)

	resp, err := p.nativeClient.Do(httpReq)
	if err != nil {
		p.releaseSemaphore()
		if common.TimedOut(ctx, err) {
			return nil, 0, models.ErrGatewayTimeout("gemini: streaming request timed out")
		}
		return nil, 502, models.ErrUpstreamProvider(0, fmt.Sprintf("gemini: streaming request failed: %s", common.TransportCause(err)))
	}

	if resp.StatusCode >= 400 {
		resp.Body.Close()
		p.releaseSemaphore()
		return nil, resp.StatusCode, models.UpstreamRejection(resp.StatusCode)
	}

	return &semaphoreReadCloser{ReadCloser: resp.Body, release: p.releaseSemaphore}, resp.StatusCode, nil
}

// doGenAIRequest is a shared helper for non-streaming native GenAI requests.
func (p *Provider) doGenAIRequest(ctx context.Context, model string, action string, reqBody []byte, headers map[string]string) ([]byte, int, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, 0, models.ErrGatewayTimeout("gemini: concurrency limit reached")
	}
	defer p.releaseSemaphore()

	url := p.buildNativeURL(model, action)

	httpReq, err := http.NewRequestWithContext(ctx, "POST", url, bytes.NewReader(reqBody))
	if err != nil {
		return nil, 0, models.ErrInternal(fmt.Sprintf("gemini: creating native request: %v", err))
	}

	p.setNativeGenAIHeaders(httpReq, headers)

	resp, err := p.nativeClient.Do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, 0, models.ErrGatewayTimeout("gemini: native request timed out")
		}
		return nil, 502, models.ErrUpstreamProvider(0, fmt.Sprintf("gemini: native request failed: %s", common.TransportCause(err)))
	}
	return common.ReadNativeRelayResponse(resp, "gemini: reading native response")
}

// buildNativeURL constructs the upstream URL for native GenAI requests.
func (p *Provider) buildNativeURL(model string, action string) string {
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
	p.httpClient.CloseIdleConnections()
	return nil
}
