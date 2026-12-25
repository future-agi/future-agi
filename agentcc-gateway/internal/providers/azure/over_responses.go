package azure

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
)

// Azure OpenAI takes function tools for the newer reasoning models on its Responses
// API only, or on chat completions only beside some reasoning efforts, as OpenAI
// does (openai.ToolRoute). A chat request with tools for such a deployment goes over
// {resource}/openai/v1/responses, and its answer comes back in chat shape.
//
// A deployment has any name that its owner gave it. One with a model's name goes by
// the table. For every other one Azure's own refusal says it: the request that it
// refused has run nothing, so it is sent once more over the Responses API, and the
// deployment is remembered.

// learnedFor is how long a deployment is remembered. Its owner can put another model
// behind the same name.
const learnedFor = time.Hour

// learnedRoutes is what the deployments of one provider entry have shown. It lives
// with the entry's instance, so it is no other organization's, and a changed entry
// starts anew.
type learnedRoutes struct {
	mu           sync.Mutex
	byDeployment map[string]learnedRoute
}

type learnedRoute struct {
	route openai.ToolRoute // the strictest rule that Azure's refusals showed
	// noResponses: the resource has no Responses API for the deployment.
	noResponses bool
	until       time.Time
}

func (l *learnedRoutes) get(deployment string) learnedRoute {
	l.mu.Lock()
	defer l.mu.Unlock()
	seen := l.byDeployment[deployment]
	if !time.Now().Before(seen.until) {
		delete(l.byDeployment, deployment)
		return learnedRoute{}
	}
	return seen
}

func (l *learnedRoutes) add(deployment string, route openai.ToolRoute, noResponses bool) {
	seen := l.get(deployment)
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.byDeployment == nil {
		l.byDeployment = map[string]learnedRoute{}
	}
	l.byDeployment[deployment] = learnedRoute{
		route: max(seen.route, route), noResponses: noResponses, until: time.Now().Add(learnedFor),
	}
}

// route is the rule for deployment: the stricter one of the table's and the learned.
func (l *learnedRoutes) route(deployment string) openai.ToolRoute {
	return max(openai.AzureToolRoute(deployment), l.get(deployment).route)
}

// goesOverResponses reports whether req goes over the Responses API at once.
func (p *Provider) goesOverResponses(req *models.ChatCompletionRequest) bool {
	deployment := resolveDeployment(req.Model)
	return p.tools.route(deployment).Refuses(req) && !p.tools.get(deployment).noResponses
}

// ChatCompletion sends a non-streaming chat completion request.
func (p *Provider) ChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	var resp *models.ChatCompletionResponse
	err := p.onEitherEndpoint(req, func(responses bool) (err error) {
		if responses {
			resp, err = p.overResponses().Chat(ctx, req)
		} else {
			resp, err = p.chatOnChat(ctx, req)
		}
		return err
	})
	if err != nil {
		return nil, err
	}
	return resp, nil
}

// StreamChatCompletion sends a streaming chat completion request.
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
		err := p.onEitherEndpoint(req, func(responses bool) error {
			if responses {
				return p.overResponses().Stream(ctx, req, chunks)
			}
			return p.streamOnChat(ctx, req, chunks)
		})
		if err != nil {
			errs <- err
		}
	}()
	return chunks, errs
}

// onEitherEndpoint sends req with send, over the Responses API or on chat
// completions. It sends it a second time, on the other one, only after an answer
// that says that the first did not run it.
func (p *Provider) onEitherEndpoint(req *models.ChatCompletionRequest, send func(responses bool) error) error {
	deployment := resolveDeployment(req.Model)
	if p.goesOverResponses(req) {
		err := send(true)
		if !notFound(err) {
			return err
		}
		// A resource without the Responses API can have an older model behind this
		// name, or there is no such deployment on either endpoint.
		onChat := send(false)
		if !notFound(onChat) {
			p.tools.add(deployment, openai.ToolsOnChat, true)
		}
		return onChat
	}
	refusal := send(false)
	if !refusesTools(refusal) || !openai.HasFunctionTool(req) || p.tools.get(deployment).noResponses {
		return refusal
	}
	err := send(true)
	missing := notFound(err)
	p.tools.add(deployment, openai.ToolRouteRefusing(req), missing)
	if missing {
		return refusal // it says what Azure has against the request
	}
	return err
}

// refusesTools reports whether err is Azure's refusal of function tools on chat
// completions, by the parts of it that every wording has.
func refusesTools(err error) bool {
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) || apiErr.ProviderStatus != http.StatusBadRequest {
		return false
	}
	msg := strings.ToLower(apiErr.Message)
	return strings.Contains(msg, "function tools") && strings.Contains(msg, "/v1/responses")
}

// notFound reports whether err is a 404 of Azure: no such path, or no such
// deployment.
func notFound(err error) bool {
	var apiErr *models.APIError
	return errors.As(err, &apiErr) && apiErr.ProviderStatus == http.StatusNotFound
}

// ChatRouteDrops names the settings that a request leaves behind when it goes over
// the Responses API at once. For the first request that Azure refuses they are in the
// gateway's log only.
func (p *Provider) ChatRouteDrops(req *models.ChatCompletionRequest) (models.ChatRoute, []string) {
	if !p.goesOverResponses(req) {
		return "", nil
	}
	return models.RouteResponses, p.overResponses().Drops(req)
}

func (p *Provider) overResponses() openai.OverResponses {
	return openai.OverResponses{
		ProviderID: p.id, Policy: "azure", Model: resolveDeployment, Route: p.tools.route,
		Create: p.createResponse, CreateStream: p.streamResponse,
		Secrets: func(context.Context) []string { return []string{p.apiKey} },
	}
}

// createResponse and streamResponse are not CreateResponse and StreamResponse: those
// would open the gateway's own /v1/responses for Azure entries.
func (p *Provider) createResponse(ctx context.Context, body []byte) ([]byte, int, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, 0, err
	}
	defer p.releaseSemaphore()
	resp, err := p.postResponse(ctx, body, func(r *http.Request) (*http.Response, error) {
		return p.httpClient.Do(r)
	})
	if err != nil {
		return nil, 0, err
	}
	defer resp.Body.Close()
	answer, err := io.ReadAll(io.LimitReader(resp.Body, 10*1024*1024))
	if err != nil {
		return nil, resp.StatusCode, common.ReadError(err, resp.StatusCode, "reading responses body")
	}
	if resp.StatusCode != http.StatusOK {
		return nil, resp.StatusCode, parseProviderError(resp.StatusCode, answer, p.apiKey)
	}
	return answer, resp.StatusCode, nil
}

func (p *Provider) streamResponse(ctx context.Context, body []byte) (io.ReadCloser, int, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, 0, err
	}
	resp, err := p.postResponse(ctx, body, func(r *http.Request) (*http.Response, error) {
		r.Header.Set("Accept", "text/event-stream")
		return common.DoStream(p.httpClient, r)
	})
	if err != nil {
		p.releaseSemaphore()
		return nil, 0, err
	}
	if resp.StatusCode != http.StatusOK {
		defer p.releaseSemaphore()
		defer resp.Body.Close()
		answer, err := io.ReadAll(io.LimitReader(resp.Body, 1024*1024))
		if err != nil {
			return nil, resp.StatusCode, common.ReadError(err, resp.StatusCode, "reading responses error")
		}
		return nil, resp.StatusCode, parseProviderError(resp.StatusCode, answer, p.apiKey)
	}
	// The slot is free when the caller closes the stream.
	return &semaphoreReadCloser{ReadCloser: resp.Body, release: p.releaseSemaphore}, resp.StatusCode, nil
}

func (p *Provider) postResponse(ctx context.Context, body []byte, do func(*http.Request) (*http.Response, error)) (*http.Response, error) {
	// The v1 path takes no api-version; the body names the deployment as the model.
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, p.baseURL+"/openai/v1/responses", bytes.NewReader(body))
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("creating responses request: %v", err))
	}
	req.Header.Set("Content-Type", "application/json")
	p.setAuth(req)
	resp, err := do(req)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, models.ErrGatewayTimeout("provider request timed out")
		}
		return nil, models.ErrUpstreamProvider(0, fmt.Sprintf("provider request failed: %s", common.TransportCause(err)))
	}
	return resp, nil
}
