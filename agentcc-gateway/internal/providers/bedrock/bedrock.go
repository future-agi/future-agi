package bedrock

import (
	"cmp"
	"context"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/admission"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

const bedrockService = "bedrock"

// Provider implements the Provider interface for AWS Bedrock.
type Provider struct {
	id          string
	baseURL     string
	region      string
	credentials *Credentials
	httpClient  *http.Client
	slots       *admission.Limiter
	headers     map[string]string
}

// New creates a new Bedrock provider.
func New(id string, cfg config.ProviderConfig) (*Provider, error) {
	creds, err := loadCredentials(cfg)
	if err != nil {
		return nil, fmt.Errorf("bedrock: loading credentials: %w", err)
	}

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

	region := extractRegion(cfg.BaseURL, cfg.Headers, cfg.AWSRegion)

	return &Provider{
		id:          id,
		baseURL:     strings.TrimRight(cfg.BaseURL, "/"),
		region:      region,
		credentials: creds,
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

// UpstreamModelName is the id every call sends Bedrock for model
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

// LackedTool is the refusal of a request for its custom tools, which Bedrock does not have:
// a call of one in the history, or a choice that needs one.
func (p *Provider) LackedTool(req *models.ChatCompletionRequest) error {
	_, err := prepareToolPolicy(req)
	return common.LackedTool(err)
}

func prepareToolPolicy(req *models.ChatCompletionRequest) (*models.ChatCompletionRequest, error) {
	if err := cmp.Or(common.RefuseCustomCalls("bedrock", req), common.RefuseCustomChoice("bedrock", req)); err != nil {
		return nil, err
	}
	normalized, err := normalizeToolChoice(req)
	if err != nil {
		return nil, err
	}
	modelID := askedModelID(req.Model)
	converse := usesConverse(modelID)
	claudesNone := converse && takesClaudesNone(modelID, normalized)
	if claudesNone && normalized.ParallelToolCalls != nil { // no call at all is not two at once
		alone := *normalized
		alone.ParallelToolCalls = nil
		normalized = &alone
	}
	prepared, err := common.PrepareDirectToolPolicy(normalized, common.ToolPolicySupport{
		Provider: "bedrock", ParallelCalls: !converse, RequiredChoice: true, NamedChoice: true, NoneChoice: claudesNone, NoCustomTools: true,
	})
	if err != nil || !converse {
		return prepared, err
	}
	mode, name, err := classifyToolChoice(prepared.ToolChoice)
	if err != nil {
		return nil, models.ErrToolRefusal("invalid_tool_choice", "unsupported tool_choice")
	}
	if mode == "required" || mode == "function" {
		for _, tool := range prepared.Tools {
			if tool.IsFunction() && (mode == "required" || name == tool.Function.Name) {
				return prepared, nil
			}
		}
		return nil, models.ErrToolRefusal("invalid_tool_choice", "tool_choice requires a matching declared function")
	}
	return prepared, nil
}

// ChatCompletion sends a non-streaming request to Bedrock.
func (p *Provider) ChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	prepared, policyErr := prepareToolPolicy(req)
	if policyErr != nil {
		return nil, policyErr
	}
	req = prepared

	// A call that waits for its files must not hold a slot.
	modelID := askedModelID(req.Model)
	var body *invokeBody
	if !usesConverse(modelID) {
		var err error
		if body, err = newInvokeBody(ctx, req); err != nil {
			return nil, err
		}
		defer body.close()
	}

	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, err
	}
	defer p.releaseSemaphore(ctx)

	if body == nil {
		return p.chatCompletionConverse(ctx, req)
	}

	reqURL := fmt.Sprintf("%s/model/%s/invoke", p.baseURL, url.PathEscape(modelID))

	httpReq, err := body.request(ctx, reqURL)
	if err != nil {
		return nil, err
	}

	httpReq.Header.Set("Content-Type", "application/json")
	httpReq.Header.Set("Accept", "application/json")

	if err := signRequest(httpReq, p.credentials, p.region, bedrockService); err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("bedrock: signing request: %v", err))
	}

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("bedrock: request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("bedrock: request failed: %s", common.TransportCause(err)))
	}
	defer resp.Body.Close()

	respBody, err := answer.Read(ctx, resp, 10*1024*1024)
	if err != nil {
		return nil, common.ReadError(err, resp.StatusCode, "bedrock: reading response")
	}

	if resp.StatusCode != http.StatusOK {
		return nil, p.refusal(resp, respBody)
	}

	var br2 bedrockResponse
	if err := answer.Unmarshal(ctx, respBody, &br2); err != nil {
		return nil, models.ErrUpstreamProvider(resp.StatusCode, fmt.Sprintf("bedrock: parsing response: %v", err))
	}

	return translateResponse(&br2), nil
}

// StreamChatCompletion sends a streaming request to Bedrock.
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

		// A call that waits for its files must not hold a slot.
		modelID := askedModelID(req.Model)
		var body *invokeBody
		if !usesConverse(modelID) {
			var err error
			if body, err = newInvokeBody(ctx, req); err != nil {
				errs <- err
				return
			}
			defer body.close()
		}

		if err := p.acquireSemaphore(ctx); err != nil {
			errs <- err
			return
		}
		defer p.releaseSemaphore(ctx)

		if body == nil {
			ch, er := p.streamChatCompletionConverse(ctx, req)
			// All that came goes out before the error: the server ends the stream at an
			// error, with what it has by then.
			for chunk := range ch {
				select {
				case chunks <- chunk:
				case <-ctx.Done():
					return
				}
			}
			if err := <-er; err != nil {
				errs <- err
			}
			return
		}

		reqURL := fmt.Sprintf("%s/model/%s/invoke-with-response-stream", p.baseURL, url.PathEscape(modelID))

		httpReq, err := body.request(ctx, reqURL)
		if err != nil {
			errs <- err
			return
		}

		httpReq.Header.Set("Content-Type", "application/json")
		httpReq.Header.Set("Accept", "application/vnd.amazon.eventstream")

		if err := signRequest(httpReq, p.credentials, p.region, bedrockService); err != nil {
			errs <- models.ErrInternal(fmt.Sprintf("bedrock: signing request: %v", err))
			return
		}

		resp, err := common.DoStream(p.httpClient, httpReq)
		if err != nil {
			if common.TimedOut(ctx, err) {
				errs <- models.ErrGatewayTimeout("bedrock: request timed out")
				return
			}
			errs <- models.ErrUpstreamProvider(0, fmt.Sprintf("bedrock: request failed: %s", common.TransportCause(err)))
			return
		}
		defer resp.Body.Close()

		if resp.StatusCode != http.StatusOK {
			respBody, readErr := io.ReadAll(io.LimitReader(resp.Body, 1024*1024))
			if readErr != nil {
				errs <- models.ErrUpstreamProvider(resp.StatusCode,
					fmt.Sprintf("bedrock: error (HTTP %d), failed to read body: %v", resp.StatusCode, readErr))
				return
			}
			errs <- p.refusal(resp, respBody)
			return
		}
		models.MarkStreamAccepted(ctx)

		state := newBedrockStreamState(modelID, p.errorSecrets()...)
		var end common.StreamEnd

		for {
			select {
			case <-ctx.Done():
				return
			default:
			}

			msg, err := readEventStreamMessage(resp.Body)
			if err != nil {
				if end.ReadFailed(ctx, err) {
					errs <- common.ReadError(err, 0, "bedrock: stream read")
				}
				return
			}
			if msg == nil { // EOF.
				if broken := end.Err(ctx); broken != nil {
					errs <- broken
				}
				return
			}

			var chunk *models.StreamChunk
			var done bool
			answer.EventInTurn(ctx, len(msg.Payload), func() { chunk, done, err = state.parseStreamPayload(msg) })
			if state.begun {
				models.StreamStarted(ctx)
			}
			if state.active {
				models.StreamActivity(ctx)
			}
			if err != nil {
				slog.Warn("bedrock: error parsing stream event",
					"error", models.RedactForContext(ctx, err.Error(), p.logSecrets()...),
					"provider", p.id,
				)
				// Bedrock exceptions and malformed chunk events are fatal.
				if msg.Headers[":message-type"] == "exception" || msg.Headers[":event-type"] == "chunk" {
					errs <- models.ErrUpstreamProvider(0, err.Error())
					return
				}
				continue
			}

			if chunk != nil {
				end.Sees(chunk)
				select {
				case chunks <- *chunk:
				case <-ctx.Done():
					return
				}
			}

			if done {
				return
			}
			answer.Taken(ctx, chunks, len(msg.Payload))
		}
	}()

	return chunks, errs
}

// ListModels returns available models. Bedrock requires the ListFoundationModels API
// but we return empty for now — models are configured via provider config.
func (p *Provider) ListModels(ctx context.Context) ([]models.ModelObject, error) {
	return nil, nil
}

// Close releases resources.
func (p *Provider) Close() error {
	p.slots.Close()
	p.httpClient.CloseIdleConnections()
	return nil
}

func (p *Provider) errorSecrets() []string {
	if p == nil || p.credentials == nil {
		return nil
	}
	return []string{
		p.credentials.AccessKeyID,
		p.credentials.SecretAccessKey,
		p.credentials.SessionToken,
	}
}

func (p *Provider) logSecrets() []string {
	if p == nil || p.credentials == nil {
		return nil
	}
	var out []string
	if p.credentials.AccessKeyID != "" {
		out = append(out, p.credentials.AccessKeyID)
	}
	if p.credentials.SecretAccessKey != "" {
		out = append(out, p.credentials.SecretAccessKey)
	}
	if p.credentials.SessionToken != "" {
		out = append(out, p.credentials.SessionToken)
	}
	return out
}

// refusal is resp, an answer of Bedrock's with an error status, and its body as an error,
// with the time to wait that Bedrock names.
func (p *Provider) refusal(resp *http.Response, body []byte) *models.APIError {
	e := parseBedrockError(resp.StatusCode, body, p.errorSecrets()...)
	e.RetryAfter = strings.TrimSpace(resp.Header.Get("Retry-After"))
	return e
}
