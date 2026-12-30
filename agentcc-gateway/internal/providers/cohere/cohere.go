package cohere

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
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/admission"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// Provider implements the Provider interface for the Cohere v2 Chat API.
type Provider struct {
	id         string
	baseURL    string
	apiKey     string
	httpClient *http.Client
	slots      *admission.Limiter
	headers    map[string]string
}

// New creates a new Cohere provider.
func New(id string, cfg config.ProviderConfig) (*Provider, error) {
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

	transport := answer.Transport(&http.Transport{
		MaxIdleConns:        poolSize,
		MaxIdleConnsPerHost: poolSize,
		IdleConnTimeout:     90 * time.Second,
		ForceAttemptHTTP2:   true,
		DialContext:         cfg.DialContext,
	})

	return &Provider{
		id:      id,
		baseURL: strings.TrimRight(cfg.BaseURL, "/"),
		apiKey:  cfg.APIKey,
		httpClient: &http.Client{
			Transport:     transport,
			Timeout:       timeout,
			CheckRedirect: common.ProviderCheckRedirect(cfg.Headers),
		},
		slots:   admission.New(id, cfg.MaxConcurrent, cfg.QueueTimeout),
		headers: cfg.Headers,
	}, nil
}

func (p *Provider) ID() string { return p.id }

// Address is where the requests go, for what is remembered of it.
func (p *Provider) Address() string { return p.baseURL }

// UpstreamModelName is the id every call sends Cohere for model
// (providers.UpstreamModelNamer).
func (p *Provider) UpstreamModelName(model string) string { return resolveModelName(model) }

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

// ChatCompletion sends a non-streaming request to Cohere.
func (p *Provider) ChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	prepared, policyErr := prepareToolPolicy(req)
	if policyErr != nil {
		return nil, policyErr
	}
	req = prepared

	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, err
	}
	defer p.releaseSemaphore(ctx)

	cr := translateRequest(req)
	cr.Stream = false

	model := resolveModelName(req.Model)

	body, err := json.Marshal(cr)
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("cohere: marshaling request: %v", err))
	}

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.baseURL+"/v2/chat", bytes.NewReader(body))
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("cohere: creating request: %v", err))
	}

	p.setHeaders(httpReq)

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("cohere: request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("cohere: request failed: %s", common.TransportCause(err)))
	}
	defer resp.Body.Close()

	respBody, err := answer.Read(ctx, resp, 10*1024*1024)
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "cohere: reading response")
	}

	if resp.StatusCode != http.StatusOK {
		return nil, p.refusal(resp, respBody)
	}

	var cr2 cohereResponse
	if err := answer.Unmarshal(ctx, respBody, &cr2); err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("cohere: parsing response: %v", err))
	}

	if err := cohereFailure(cr2.FinishReason, ""); err != nil {
		return nil, err
	}
	return translateResponse(&cr2, model), nil
}

// StreamChatCompletion sends a streaming request to Cohere.
func (p *Provider) StreamChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	// Capture routing fields before returning, not after the goroutine waits
	// for admission. Nested payloads remain read-only for the call's lifetime.
	snapshot := *req
	req = &snapshot
	chunks := make(chan models.StreamChunk, 64)
	errs := make(chan error, 1)

	go func() {
		defer close(chunks)
		defer close(errs)

		prepared, policyErr := prepareToolPolicy(req)
		if policyErr != nil {
			errs <- policyErr
			return
		}
		req = prepared

		if err := p.acquireSemaphore(ctx); err != nil {
			errs <- err
			return
		}
		defer p.releaseSemaphore(ctx)

		cr := translateRequest(req)
		cr.Stream = true
		model := resolveModelName(req.Model)

		body, err := json.Marshal(cr)
		if err != nil {
			errs <- models.ErrInternal(fmt.Sprintf("cohere: marshaling request: %v", err))
			return
		}

		httpReq, err := http.NewRequestWithContext(ctx, "POST", p.baseURL+"/v2/chat", bytes.NewReader(body))
		if err != nil {
			errs <- models.ErrInternal(fmt.Sprintf("cohere: creating request: %v", err))
			return
		}

		p.setHeaders(httpReq)
		httpReq.Header.Set("Accept", "text/event-stream")

		resp, err := common.DoStream(p.httpClient, httpReq)
		if err != nil {
			if common.TimedOut(ctx, err) {
				errs <- models.ErrGatewayTimeout("cohere: request timed out")
				return
			}
			errs <- models.ErrUpstreamProvider(0, fmt.Sprintf("cohere: request failed: %s", common.TransportCause(err)))
			return
		}
		defer resp.Body.Close()

		if resp.StatusCode != http.StatusOK {
			respBody, readErr := io.ReadAll(io.LimitReader(resp.Body, 1024*1024))
			if readErr != nil {
				errs <- models.ErrUpstreamProvider(resp.StatusCode,
					fmt.Sprintf("cohere: error (HTTP %d), failed to read body: %v", resp.StatusCode, readErr))
				return
			}
			errs <- p.refusal(resp, respBody)
			return
		}
		models.MarkStreamAccepted(ctx)

		scanner := bufio.NewScanner(resp.Body)
		scanner.Buffer(make([]byte, 0, common.StreamBuffer), 1024*1024)

		state := newStreamState(model)
		sent := false

		for scanner.Scan() {
			line := scanner.Text()

			if line == "" {
				continue
			}

			if !strings.HasPrefix(line, "data: ") {
				continue
			}

			data := strings.TrimPrefix(line, "data: ")
			if err := answer.Check(data); err != nil {
				errs <- common.ReadError(err, 0, "cohere: stream read")
				return
			}

			var chunk *models.StreamChunk
			var done bool
			var err error
			answer.EventInTurn(ctx, len(data), func() { chunk, done, err = state.parseStreamData(data) })
			if state.begun {
				models.StreamStarted(ctx)
			}
			if err != nil {
				var apiErr *models.APIError
				if errors.As(err, &apiErr) {
					if chunk != nil { // its usage
						select {
						case chunks <- *chunk:
						case <-ctx.Done():
							return
						}
					}
					apiErr.Message = common.RedactProviderText(apiErr.Message, p.apiKey)
					errs <- apiErr
					return
				}
				slog.Warn("cohere: error parsing stream event",
					models.ErrorTypeAttr(err),
					"provider", p.id,
				)
				continue
			}

			if chunk != nil {
				select {
				case chunks <- *chunk:
					sent = true
				case <-ctx.Done():
					return
				}
			}

			if done {
				return
			}
			answer.Taken(ctx, chunks, len(data))
		}

		if err := scanner.Err(); err != nil {
			if ctx.Err() == nil {
				errs <- common.ReadError(err, 0, "cohere: stream read")
			}
			return
		}
		// A stream that closes in good order is complete, also without a message-end.
		if ctx.Err() == nil && sent {
			slog.Info("cohere: upstream stream ended without a finish reason", "provider", p.id)
		}
	}()

	return chunks, errs
}

// ListModels returns available models. Cohere has a list models endpoint
// but we return empty for now — models are configured via provider config.
func (p *Provider) ListModels(ctx context.Context) ([]models.ModelObject, error) {
	return nil, nil
}

// EmbeddingModelName is the model CreateEmbedding sends upstream for model:
// translateEmbeddingRequest drops everything up to the first "/".
func (p *Provider) EmbeddingModelName(model string) string { return resolveModelName(model) }

// EmbeddingPriceTableName qualifies the wire model for provenance, even when
// the gateway registers this adapter under another name.
func (p *Provider) EmbeddingPriceTableName() string { return "cohere" }

// CreateEmbedding sends an embedding request to Cohere.
func (p *Provider) CreateEmbedding(ctx context.Context, req *models.EmbeddingRequest) (*models.EmbeddingResponse, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, err
	}
	defer p.releaseSemaphore(ctx)

	cr := translateEmbeddingRequest(req, p.headers)
	model := cr.Model

	body, err := json.Marshal(cr)
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("cohere: marshaling embed request: %v", err))
	}

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.baseURL+"/v2/embed", bytes.NewReader(body))
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("cohere: creating embed request: %v", err))
	}

	p.setHeaders(httpReq)

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("cohere: embed request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("cohere: embed request failed: %s", common.TransportCause(err)))
	}
	defer resp.Body.Close()

	respBody, err := answer.Read(ctx, resp, 10*1024*1024)
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "cohere: reading embed response")
	}

	if resp.StatusCode != http.StatusOK {
		return nil, p.refusal(resp, respBody)
	}

	var cr2 cohereEmbedResponse
	if err := answer.Unmarshal(ctx, respBody, &cr2); err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("cohere: parsing embed response: %v", err))
	}

	return translateEmbeddingResponse(&cr2, model), nil
}

// AcceptsEmbeddingInputType reports that an embed request's input_type is
// sent per request (Cohere's input_type).
func (p *Provider) AcceptsEmbeddingInputType() bool { return true }

// Rerank sends a rerank request to Cohere.
func (p *Provider) Rerank(ctx context.Context, req *models.RerankRequest) (*models.RerankResponse, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, err
	}
	defer p.releaseSemaphore(ctx)

	cr := translateRerankRequest(req)

	body, err := json.Marshal(cr)
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("cohere: marshaling rerank request: %v", err))
	}

	httpReq, err := http.NewRequestWithContext(ctx, "POST", p.baseURL+"/v2/rerank", bytes.NewReader(body))
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("cohere: creating rerank request: %v", err))
	}

	p.setHeaders(httpReq)

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("cohere: rerank request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("cohere: rerank request failed: %s", common.TransportCause(err)))
	}
	defer resp.Body.Close()

	respBody, err := answer.Read(ctx, resp, 10*1024*1024)
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "cohere: reading rerank response")
	}

	if resp.StatusCode != http.StatusOK {
		return nil, p.refusal(resp, respBody)
	}

	var cr2 cohereRerankResponse
	if err := answer.Unmarshal(ctx, respBody, &cr2); err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("cohere: parsing rerank response: %v", err))
	}

	return translateRerankResponse(&cr2), nil
}

// Close releases resources.
func (p *Provider) Close() error {
	p.slots.Close()
	p.httpClient.CloseIdleConnections()
	return nil
}

func (p *Provider) setHeaders(req *http.Request) {
	req.Header.Set("Content-Type", "application/json")
	if p.apiKey != "" {
		req.Header.Set("Authorization", "Bearer "+p.apiKey)
	}
	for k, v := range p.headers {
		req.Header.Set(k, v)
	}
}

// refusal is resp, an answer of Cohere's with an error status, and its body as an error,
// with the time to wait that Cohere names.
func (p *Provider) refusal(resp *http.Response, body []byte) *models.APIError {
	e := parseCohereError(resp.StatusCode, body, p.apiKey)
	e.RetryAfter = strings.TrimSpace(resp.Header.Get("Retry-After"))
	return e
}
