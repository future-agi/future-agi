package azure

import (
	"bufio"
	"bytes"
	"context"
	"crypto/tls"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"mime/multipart"
	"net/http"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/admission"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

const (
	// defaultAPIVersion is used when the provider config sets no api-version.
	defaultAPIVersion = "2024-10-21"
	// minAPIVersionMaxCompletionTokens is the first Azure api-version that accepts
	// max_completion_tokens. Earlier ones reject it.
	minAPIVersionMaxCompletionTokens = "2024-09-01"
	// minAPIVersionSchemas is the first that takes the schema of an answer:
	// https://learn.microsoft.com/en-us/azure/ai-foundry/openai/how-to/structured-outputs
	minAPIVersionSchemas = "2024-08-01-preview"
)

// Provider implements the Provider interface for Azure OpenAI.
// Azure uses a different URL format: /openai/deployments/{deployment}/chat/completions?api-version={version}
type Provider struct {
	id         string
	baseURL    string // https://{resource}.openai.azure.com
	apiKey     string
	apiVersion string
	authType   string // "api-key" (default) or "bearer" (Azure AD)
	headers    common.HeaderDefaults
	httpClient *http.Client
	slots      *admission.Limiter
	tools      learnedRoutes

	passUnknownOptions bool // MediaOptions
}

// New creates a new Azure OpenAI provider.
func New(id string, cfg config.ProviderConfig) (*Provider, error) {
	headers, err := common.NewHeaderDefaults(cfg.Headers, "api-version", "auth-type")
	if err != nil {
		return nil, err
	}
	timeout := cfg.DefaultTimeout
	if timeout == 0 {
		timeout = 60 * time.Second
	}

	// max_concurrent, conn_pool_size and queue_timeout come resolved from the
	// registry (local or remote defaults); admission and these defaults cover
	// an instance built from a config that left them unset.
	poolSize := cfg.ConnPoolSize
	if poolSize <= 0 {
		poolSize = admission.DefaultConnPoolSize
	}

	apiVersion := cfg.Headers["api-version"]
	if apiVersion == "" {
		apiVersion = defaultAPIVersion
	}

	var tlsConfig *tls.Config
	if cfg.SkipTLS {
		tlsConfig = &tls.Config{InsecureSkipVerify: true} //nolint:gosec
		slog.Warn("TLS verification disabled for provider", "provider", id)
	}
	transport := answer.Transport(&http.Transport{
		MaxIdleConns:        poolSize,
		MaxIdleConnsPerHost: poolSize,
		IdleConnTimeout:     90 * time.Second,
		ForceAttemptHTTP2:   true,
		DialContext:         cfg.DialContext,
		TLSClientConfig:     tlsConfig,
	})

	authType := cfg.Headers["auth-type"]
	if authType == "" {
		authType = "api-key"
	}

	return &Provider{
		id:         id,
		baseURL:    strings.TrimRight(cfg.BaseURL, "/"),
		apiKey:     cfg.APIKey,
		apiVersion: apiVersion,
		authType:   authType,
		headers:    headers,
		httpClient: &http.Client{
			Transport:     transport,
			Timeout:       timeout,
			CheckRedirect: common.ProviderCheckRedirect(cfg.Headers),
		},
		slots: admission.New(id, cfg.MaxConcurrent, cfg.QueueTimeout),

		passUnknownOptions: cfg.PassUnknownOptions,
	}, nil
}

func (p *Provider) ID() string { return p.id }

// Address is where the requests go, for what is remembered of it.
func (p *Provider) Address() string { return p.baseURL }

// UpstreamModelName is the deployment every call names for model
// (providers.UpstreamModelNamer).
func (p *Provider) UpstreamModelName(model string) string { return resolveDeployment(model) }

// ClientTimeout reports the timeout on this provider's HTTP client. It bounds
// the whole exchange, a streamed body included, so it is a hard ceiling on any
// request this provider serves.
func (p *Provider) ClientTimeout() time.Duration { return p.httpClient.Timeout }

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

// deploymentURL builds the Azure-specific URL for a deployment.
func (p *Provider) deploymentURL(deployment, endpoint string) string {
	return fmt.Sprintf("%s/openai/deployments/%s/%s?api-version=%s",
		p.baseURL, deployment, endpoint, p.apiVersion)
}

// setAuth sets Azure authentication headers.
// Supports both api-key (default) and bearer token (Azure AD) auth.
func (p *Provider) setAuth(req *http.Request) {
	p.headers.Apply(req)
	if p.apiKey == "" {
		return
	}
	if p.authType == "bearer" {
		req.Header.Set("Authorization", "Bearer "+p.apiKey)
	} else {
		req.Header.Set("api-key", p.apiKey)
	}
}

// normalizeMaxTokens rewrites max_tokens to max_completion_tokens, which reasoning
// deployments require and which Azure rejects alongside max_tokens, so max_tokens
// is always cleared.
//
// Keyed on the api-version rather than the model: Azure routes by deployment name,
// which the customer chooses freely (the model field in the body is ignored), so a
// model-name predicate is unreliable here. api-versions before
// minAPIVersionMaxCompletionTokens reject max_completion_tokens outright and are
// left untouched.
//
// Operates on the caller's copy; the original request is never modified.
func (p *Provider) normalizeMaxTokens(req *models.ChatCompletionRequest) {
	if req.MaxTokens == nil || !supportsMaxCompletionTokens(p.apiVersion) {
		return
	}
	if req.MaxCompletionTokens == nil {
		req.MaxCompletionTokens = req.MaxTokens
	}
	req.MaxTokens = nil
}

// DocumentsAnswerSchemas implements providers.DocumentsAnswerSchemas, for Azure's own
// hosts and an api-version that has structured outputs.
func (p *Provider) DocumentsAnswerSchemas() bool {
	return p.apiVersion >= minAPIVersionSchemas && p.OutputLimitVendor() != ""
}

// supportsMaxCompletionTokens reports whether an Azure api-version accepts
// max_completion_tokens. Azure api-versions are date-ordered strings, so a
// lexicographic compare is sufficient; the newer non-date labels ("preview", "v1")
// sort above the cutoff, which is correct — they accept it too.
func supportsMaxCompletionTokens(apiVersion string) bool {
	return apiVersion >= minAPIVersionMaxCompletionTokens
}

// chatOnChat sends a non-streaming request to chat completions.
func (p *Provider) chatOnChat(ctx context.Context, place *place, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	prepared, policyErr := common.PrepareDirectToolPolicy(req, common.ToolPolicySupport{Provider: "azure", ParallelCalls: true, RequiredChoice: true, NamedChoice: true, NoneChoice: true})
	if policyErr != nil {
		return nil, policyErr
	}
	req = prepared

	if err := place.take(ctx); err != nil {
		return nil, err
	}

	deployment := resolveDeployment(req.Model)

	reqCopy := common.ChatRequestForUpstream(req, false)
	reqCopy.Messages = common.WithJSONWord(req, reqCopy.Messages)
	reqCopy.Stream = false
	// Azure ignores the model field in the body — routing is via URL deployment name.
	p.normalizeMaxTokens(&reqCopy)

	body, err := reqCopy.MarshalJSON()
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("marshaling request: %v", err))
	}

	url := p.deploymentURL(deployment, "chat/completions")
	httpReq, err := http.NewRequestWithContext(ctx, "POST", url, bytes.NewReader(body))
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("creating request: %v", err))
	}

	httpReq.Header.Set("Content-Type", "application/json")
	p.setAuth(httpReq)

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("provider request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("provider request failed: %v", err))
	}
	defer resp.Body.Close()

	respBody, err := answer.Read(ctx, resp, 10*1024*1024)
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "reading provider response")
	}

	if resp.StatusCode != http.StatusOK {
		return nil, p.refusal(resp, respBody)
	}

	var result models.ChatCompletionResponse
	if err := answer.Unmarshal(ctx, respBody, &result); err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("parsing provider response: %v", err))
	}

	return &result, nil
}

// streamOnChat streams a request on chat completions to chunks. An error before the
// first chunk is Azure's answer to the request itself.
func (p *Provider) streamOnChat(ctx context.Context, place *place, req *models.ChatCompletionRequest, chunks chan<- models.StreamChunk) error {
	prepared, policyErr := common.PrepareDirectToolPolicy(req, common.ToolPolicySupport{Provider: "azure", ParallelCalls: true, RequiredChoice: true, NamedChoice: true, NoneChoice: true})
	if policyErr != nil {
		return policyErr
	}
	req = prepared

	if err := place.take(ctx); err != nil {
		return err
	}

	deployment := resolveDeployment(req.Model)
	reqCopy := common.ChatRequestForUpstream(req, false)
	reqCopy.Messages = common.WithJSONWord(req, reqCopy.Messages)
	reqCopy.Stream = true
	// Azure tells the usage of a stream only when asked, and not every API of the
	// gateway asks. An api-version before the one that brought stream_options, with
	// max_completion_tokens, refuses the request for it.
	if supportsMaxCompletionTokens(p.apiVersion) {
		reqCopy.StreamOptions = &models.StreamOptions{IncludeUsage: true}
	}
	p.normalizeMaxTokens(&reqCopy)

	body, err := reqCopy.MarshalJSON()
	if err != nil {
		return models.ErrInternal(fmt.Sprintf("marshaling request: %v", err))
	}

	url := p.deploymentURL(deployment, "chat/completions")
	httpReq, err := http.NewRequestWithContext(ctx, "POST", url, bytes.NewReader(body))
	if err != nil {
		return models.ErrInternal(fmt.Sprintf("creating request: %v", err))
	}

	httpReq.Header.Set("Content-Type", "application/json")
	httpReq.Header.Set("Accept", "text/event-stream")
	p.setAuth(httpReq)

	resp, err := common.DoStream(p.httpClient, httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return models.ErrGatewayTimeout("provider request timed out")
		}
		return models.ErrUpstreamProvider(0, fmt.Sprintf("provider request failed: %v", err))
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		respBody, readErr := io.ReadAll(io.LimitReader(resp.Body, 1024*1024))
		if readErr != nil {
			return models.ErrUpstreamProvider(resp.StatusCode,
				fmt.Sprintf("provider error (HTTP %d), failed to read body: %v", resp.StatusCode, readErr))
		}
		return p.refusal(resp, respBody)
	}
	models.MarkStreamAccepted(ctx)

	scanner := bufio.NewScanner(resp.Body)
	scanner.Buffer(make([]byte, 0, common.StreamBuffer), 1024*1024)
	var sawFinishReason, sawOutput bool
	var end common.StreamEnd

	for scanner.Scan() {
		line := scanner.Text()
		if line == "" {
			continue
		}
		if !strings.HasPrefix(line, "data:") {
			continue
		}
		data := strings.TrimSpace(strings.TrimPrefix(line, "data:"))
		if data == "[DONE]" {
			return nil
		}
		if err := answer.Check(data); err != nil {
			return common.ReadError(err, 0, "stream read")
		}

		var chunk, evidence models.StreamChunk
		var failure *models.APIError
		var err error
		answer.EventInTurn(ctx, len(data), func() {
			chunk, failure, evidence, err = common.ChatEvent([]byte(data), func(data []byte) (*models.APIError, models.StreamChunk) {
				return streamErrorEnvelope(data, p.apiKey)
			})
		})
		if failure != nil {
			if evidence.Usage != nil || evidence.ID != "" || evidence.Model != "" {
				select {
				case chunks <- evidence:
				case <-ctx.Done():
					return nil
				}
			}
			return failure
		}
		if err != nil {
			slog.Warn("failed to parse stream chunk",
				models.ErrorTypeAttr(err), "provider", p.id)
			continue
		}
		end.Sees(&chunk)
		for _, c := range chunk.Choices {
			if c.FinishReason != nil && *c.FinishReason != "" {
				sawFinishReason = true
			}
			if (c.Delta.Content != nil && *c.Delta.Content != "") ||
				(c.Delta.Refusal != nil && *c.Delta.Refusal != "") ||
				(c.Delta.ReasoningContent != nil && *c.Delta.ReasoningContent != "") ||
				len(c.Delta.Images) > 0 || c.Delta.CallBytes() > 0 {
				sawOutput = true
			}
		}

		select {
		case chunks <- chunk:
		case <-ctx.Done():
			return nil
		}
		answer.Taken(ctx, chunks, len(data))
	}

	if err := scanner.Err(); err != nil {
		if end.ReadFailed(ctx, err) {
			return common.ReadError(err, 0, "stream read")
		}
		return nil
	}
	// A stream that closes in good order is complete, also without any finish reason
	// and [DONE]. One that finished some of its choices and not the others is not.
	if ctx.Err() == nil && sawFinishReason && !end.Complete() {
		return models.ErrUpstreamProvider(http.StatusBadGateway, "upstream stream ended before completing")
	}
	if ctx.Err() == nil && sawOutput && !sawFinishReason {
		slog.Info("upstream stream ended without a finish reason", "provider", p.id)
	}
	return nil
}

// ListModels returns available models from Azure OpenAI.
func (p *Provider) ListModels(ctx context.Context) ([]models.ModelObject, error) {
	url := fmt.Sprintf("%s/openai/models?api-version=%s", p.baseURL, p.apiVersion)
	httpReq, err := http.NewRequestWithContext(ctx, "GET", url, nil)
	if err != nil {
		return nil, err
	}
	p.setAuth(httpReq)

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("list models returned status %d", resp.StatusCode)
	}

	var result models.ModelListResponse
	if err := answer.Decode(resp.Body, common.MaxModelListBytes, &result); err != nil {
		return nil, err
	}

	return result.Data, nil
}

// EmbeddingModelName identifies the deployment selected by the URL, not the body.
func (p *Provider) EmbeddingModelName(model string) string { return resolveDeployment(model) }

// EmbeddingPriceTableName qualifies the deployment name for provenance only,
// even when the gateway registers this Azure adapter under another name.
func (p *Provider) EmbeddingPriceTableName() string { return "azure" }

// CreateEmbedding sends an embedding request to Azure OpenAI.
func (p *Provider) CreateEmbedding(ctx context.Context, req *models.EmbeddingRequest) (*models.EmbeddingResponse, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, err
	}
	defer p.releaseSemaphore(ctx)

	deployment := resolveDeployment(req.Model)

	body, err := json.Marshal(req)
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("marshaling embedding request: %v", err))
	}

	url := p.deploymentURL(deployment, "embeddings")
	httpReq, err := http.NewRequestWithContext(ctx, "POST", url, bytes.NewReader(body))
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("creating embedding request: %v", err))
	}

	httpReq.Header.Set("Content-Type", "application/json")
	p.setAuth(httpReq)

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("embedding request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("embedding request failed: %v", err))
	}
	defer resp.Body.Close()

	respBody, err := answer.Read(ctx, resp, 10*1024*1024)
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "reading embedding response")
	}

	if resp.StatusCode != http.StatusOK {
		return nil, p.refusal(resp, respBody)
	}

	var result models.EmbeddingResponse
	if err := answer.Unmarshal(ctx, respBody, &result); err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("parsing embedding response: %v", err))
	}

	return &result, nil
}

// CreateImage sends an image generation request to Azure OpenAI (DALL-E).
func (p *Provider) CreateImage(ctx context.Context, req *models.ImageRequest) (*models.ImageResponse, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, err
	}
	defer p.releaseSemaphore(ctx)

	deployment := resolveDeployment(req.Model)

	body, err := json.Marshal(req)
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("marshaling image request: %v", err))
	}

	url := p.deploymentURL(deployment, "images/generations")
	httpReq, err := http.NewRequestWithContext(ctx, "POST", url, bytes.NewReader(body))
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("creating image request: %v", err))
	}

	httpReq.Header.Set("Content-Type", "application/json")
	p.setAuth(httpReq)

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("image request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("image request failed: %v", err))
	}
	defer resp.Body.Close()

	respBody, err := answer.Read(ctx, resp, 10*1024*1024)
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "reading image response")
	}

	if resp.StatusCode != http.StatusOK {
		return nil, p.refusal(resp, respBody)
	}

	var result models.ImageResponse
	if err := answer.Unmarshal(ctx, respBody, &result); err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("parsing image response: %v", err))
	}

	return &result, nil
}

// CreateSpeech sends a text-to-speech request to Azure OpenAI and returns an audio stream.
func (p *Provider) CreateSpeech(ctx context.Context, req *models.SpeechRequest) (io.ReadCloser, string, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, "", err
	}
	// NOTE: semaphore is released when the caller closes the returned ReadCloser.

	deployment := resolveDeployment(req.Model)

	body, err := json.Marshal(req)
	if err != nil {
		p.releaseSemaphore(ctx)
		return nil, "", models.ErrInternal(fmt.Sprintf("marshaling speech request: %v", err))
	}

	url := p.deploymentURL(deployment, "audio/speech")
	httpReq, err := http.NewRequestWithContext(ctx, "POST", url, bytes.NewReader(body))
	if err != nil {
		p.releaseSemaphore(ctx)
		return nil, "", models.ErrInternal(fmt.Sprintf("creating speech request: %v", err))
	}

	httpReq.Header.Set("Content-Type", "application/json")
	p.setAuth(httpReq)

	resp, err := common.DoStream(p.httpClient, httpReq)
	if err != nil {
		p.releaseSemaphore(ctx)
		if common.TimedOut(ctx, err) {
			return nil, "", models.ErrGatewayTimeout("speech request timed out")
		}
		return nil, "", models.ErrUpstreamProvider(0, fmt.Sprintf("speech request failed: %v", err))
	}

	if resp.StatusCode != http.StatusOK {
		defer resp.Body.Close()
		p.releaseSemaphore(ctx)
		respBody, readErr := io.ReadAll(io.LimitReader(resp.Body, 1024*1024))
		if readErr != nil {
			return nil, "", models.ErrUpstreamProvider(resp.StatusCode,
				fmt.Sprintf("speech error (HTTP %d), failed to read body: %v", resp.StatusCode, readErr))
		}
		return nil, "", p.refusal(resp, respBody)
	}

	contentType := resp.Header.Get("Content-Type")
	if contentType == "" {
		contentType = "audio/mpeg"
	}

	// Wrap the body to release semaphore on close.
	return &semaphoreReadCloser{ReadCloser: resp.Body, release: func() { p.releaseSemaphore(ctx) }}, contentType, nil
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

// CreateTranscription sends an audio transcription request to Azure OpenAI (Whisper).
func (p *Provider) CreateTranscription(ctx context.Context, req *models.TranscriptionRequest) (*models.TranscriptionResponse, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, err
	}
	defer p.releaseSemaphore(ctx)

	deployment := resolveDeployment(req.Model)

	// Build multipart form.
	var buf bytes.Buffer
	writer := multipart.NewWriter(&buf)

	// Add file field.
	fileName := req.FileName
	if fileName == "" {
		fileName = "audio.wav"
	}
	filePart, err := writer.CreateFormFile("file", fileName)
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("creating multipart file: %v", err))
	}
	if _, err := filePart.Write(req.FileData); err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("writing file data: %v", err))
	}

	// Add model field (Azure may ignore this, but include for compatibility).
	writer.WriteField("model", deployment)

	// Add optional fields.
	if req.Language != "" {
		writer.WriteField("language", req.Language)
	}
	if req.Prompt != "" {
		writer.WriteField("prompt", req.Prompt)
	}
	if req.ResponseFormat != "" {
		writer.WriteField("response_format", req.ResponseFormat)
	}
	if req.Temperature != nil {
		writer.WriteField("temperature", fmt.Sprintf("%g", *req.Temperature))
	}
	for _, granularity := range req.TimestampGranularities {
		writer.WriteField("timestamp_granularities[]", granularity)
	}
	for _, name := range req.Options.Names() {
		for _, value := range req.Options[name] {
			writer.WriteField(name, value)
		}
	}

	if err := writer.Close(); err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("closing multipart writer: %v", err))
	}

	url := p.deploymentURL(deployment, "audio/transcriptions")
	httpReq, err := http.NewRequestWithContext(ctx, "POST", url, &buf)
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("creating transcription request: %v", err))
	}

	httpReq.Header.Set("Content-Type", writer.FormDataContentType())
	p.setAuth(httpReq)

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("transcription request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("transcription request failed: %v", err))
	}
	defer resp.Body.Close()

	respBody, err := answer.Read(ctx, resp, 10*1024*1024)
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "reading transcription response")
	}

	if resp.StatusCode != http.StatusOK {
		return nil, p.refusal(resp, respBody)
	}

	var result *models.TranscriptionResponse
	answer.InTurn(ctx, len(respBody), func() {
		result, err = models.NewTranscriptionResponse(respBody, resp.Header.Get("Content-Type"))
	})
	if err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("parsing transcription response: %v", err))
	}
	return result, nil
}

// Close releases resources.
func (p *Provider) Close() error {
	p.slots.Close()
	p.httpClient.CloseIdleConnections()
	return nil
}

// refusal is resp, an answer of Azure's with an error status, and its body as an error,
// with the time to wait that Azure names.
func (p *Provider) refusal(resp *http.Response, body []byte) *models.APIError {
	e := parseProviderError(resp.StatusCode, body, p.apiKey)
	e.RetryAfter = strings.TrimSpace(resp.Header.Get("Retry-After"))
	return e
}

func parseProviderError(status int, body []byte, secrets ...string) *models.APIError {
	var errResp models.ErrorResponse
	if err := json.Unmarshal(body, &errResp); err == nil && errResp.Error.Message != "" {
		// Status is what the client gets (an upstream 5xx is a 502);
		// UpstreamStatus keeps the provider's own for the status lists.
		e := &models.APIError{
			Status:         mapProviderStatus(status),
			Type:           common.RedactProviderText(errResp.Error.Type, secrets...),
			Code:           common.RedactProviderText(errResp.Error.Code, secrets...),
			Message:        common.RedactProviderText(errResp.Error.Message, secrets...),
			UpstreamStatus: status,
			ProviderStatus: status,
		}
		if errResp.Error.Param != nil {
			e.ProviderParam = *errResp.Error.Param
		}
		// A provider may not answer with one of the gateway's own codes.
		models.ReserveGatewayCode(e)
		return e
	}

	// Redact before the cut: a cut inside a URL or token can leave part of a
	// credential that no longer reads as one.
	msg := common.ErrorExcerpt(body, common.DefaultErrorExcerptLength, secrets...)
	e := models.ErrUpstreamProvider(status, fmt.Sprintf("provider error (HTTP %d): %s", status, msg))
	e.ProviderStatus = status // A real HTTP refusal, not a synthetic gateway failure.
	if common.IsRefusedRequest(status, body) {
		e.Status, e.Type, e.FailoverAs502 = status, models.ErrTypeInvalidRequest, true
	} else if common.IsRateLimited(status, body) {
		e.Status, e.Type, e.FailoverAs502 = status, models.ErrTypeRateLimit, true
	}
	return e
}

// resolveDeployment extracts the deployment name (strips provider prefix).
func resolveDeployment(model string) string {
	if idx := strings.Index(model, "/"); idx > 0 {
		return model[idx+1:]
	}
	return model
}

func mapProviderStatus(status int) int {
	switch {
	case status == 429:
		return http.StatusTooManyRequests
	case status >= 500:
		return http.StatusBadGateway
	case status >= 400:
		return status
	default:
		return http.StatusBadGateway
	}
}

// OutputLimitVendor implements providers.OutputLimitVendor.
func (p *Provider) OutputLimitVendor() string {
	return common.VendorAt(p.baseURL, "openai", common.AzureHosts...)
}
