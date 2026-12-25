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
	"github.com/futureagi/agentcc-gateway/internal/providers/admission"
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
// deployment is remembered. The same goes for every request to a model that chat
// completions do not serve (openai.NotOnChat).

const (
	// learnedFor is how long a deployment is remembered. Its owner can put another
	// model behind the same name.
	learnedFor = time.Hour
	// missingFor is how long a deployment counts as one without the Responses API. It
	// is short: a deployment that was just made is not known everywhere at once.
	missingFor = 5 * time.Minute
)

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
	life := learnedFor
	if noResponses {
		life = missingFor
	}
	l.byDeployment[deployment] = learnedRoute{
		route: max(seen.route, route), noResponses: noResponses, until: time.Now().Add(life),
	}
}

// route is the rule for deployment: the stricter one of the table's and the learned.
func (l *learnedRoutes) route(deployment string) openai.ToolRoute {
	return max(openai.AzureToolRoute(deployment), l.get(deployment).route)
}

// goesOverResponses reports whether req goes over the Responses API at once.
func (p *Provider) goesOverResponses(req *models.ChatCompletionRequest) bool {
	deployment := resolveDeployment(req.Model)
	seen := p.tools.get(deployment)
	if seen.noResponses || !p.tools.route(deployment).Refuses(req) {
		return false
	}
	// A deployment with the name of such a model can have another one behind it, which
	// chat completions do serve. Until a refusal has shown the model, a request that would lose something
	// on the way is tried there first.
	onlyTheName := openai.AzureToolRoute(deployment) == openai.NotOnChat && seen.route != openai.NotOnChat
	return !onlyTheName || p.overResponses(nil).TakesAll(req)
}

// ChatCompletion sends a non-streaming chat completion request.
func (p *Provider) ChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	var resp *models.ChatCompletionResponse
	place := &place{slots: p.slots}
	defer place.giveBack()
	err := p.onEitherEndpoint(ctx, req, func(ctx context.Context, responses bool) (err error) {
		if responses {
			resp, err = p.overResponses(place).Chat(ctx, req)
		} else {
			resp, err = p.chatOnChat(ctx, place, req)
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
		place := &place{slots: p.slots}
		defer place.giveBack()
		err := p.onEitherEndpoint(ctx, req, func(ctx context.Context, responses bool) error {
			if responses {
				return p.overResponses(place).Stream(ctx, req, chunks)
			}
			return p.streamOnChat(ctx, place, req, chunks)
		})
		if err != nil {
			errs <- err
		}
	}()
	return chunks, errs
}

// place is a call's place among the provider's upstream calls. The call keeps it when it
// is sent a second time: it has waited already.
type place struct {
	slots *admission.Limiter
	taken bool
}

func (s *place) take(ctx context.Context) error {
	if s.taken {
		return nil
	}
	if err := s.slots.Acquire(ctx); err != nil {
		return err
	}
	s.taken = true
	return nil
}

func (s *place) giveBack() {
	if s.taken {
		s.taken = false
		s.slots.Release()
	}
}

// onEitherEndpoint sends req with send, over the Responses API or on chat
// completions. It sends it a second time, on the other one, only after an answer
// that says that the first did not run it.
func (p *Provider) onEitherEndpoint(ctx context.Context, req *models.ChatCompletionRequest, send func(ctx context.Context, responses bool) error) error {
	deployment := resolveDeployment(req.Model)
	if p.goesOverResponses(req) {
		err := send(ctx, true)
		if !lacksResponses(err) && !noDeployment(err) {
			return err
		}
		// A resource without the Responses API can have an older model behind this
		// name, or there is no such deployment on either endpoint.
		onChat := send(models.NextRequest(ctx), false)
		if lacksResponses(err) && (onChat == nil || refusesTools(onChat) || refusesModel(onChat)) {
			p.tools.add(deployment, openai.ToolsOnChat, true)
		}
		return onChat
	}
	refusal := send(ctx, false)
	shown := openai.ToolRouteRefusing(req)
	switch {
	case p.tools.get(deployment).noResponses:
		return refusal
	case refusesModel(refusal):
		shown = openai.NotOnChat
	case !refusesTools(refusal) || !openai.HasFunctionTool(req):
		return refusal
	}
	err := send(models.NextRequest(ctx), true)
	switch {
	case err == nil:
		p.tools.add(deployment, shown, false)
	case lacksResponses(err):
		p.tools.add(deployment, shown, true)
		return refusal // it says what Azure has against the request
	case noDeployment(err):
		return refusal
	}
	return err
}

// answered returns Azure's own answer in err, or nil when err is none.
func answered(err error) *models.APIError {
	var apiErr *models.APIError
	if errors.As(err, &apiErr) && apiErr.ProviderStatus != 0 {
		return apiErr
	}
	return nil
}

// refusesTools reports whether err is Azure's refusal of function tools on chat
// completions, by the parts of it that every wording has.
func refusesTools(err error) bool {
	e := answered(err)
	if e == nil || e.ProviderStatus != http.StatusBadRequest {
		return false
	}
	msg := strings.ToLower(e.Message)
	return strings.Contains(msg, "function tools") && strings.Contains(msg, "not supported") && strings.Contains(msg, "/v1/responses")
}

// refusesModel reports whether err is a refusal of the deployment's model on chat
// completions: Azure's own words for any operation that a model does not have, or
// OpenAI's, which name the Responses API.
func refusesModel(err error) bool {
	e := answered(err)
	if e == nil || e.ProviderStatus != http.StatusBadRequest && e.ProviderStatus != http.StatusNotFound {
		return false
	}
	msg := strings.ToLower(e.Message)
	return strings.Contains(msg, "does not work with the specified model") ||
		strings.Contains(msg, "only supported in v1/responses")
}

// noDeployment reports whether err says that there is no such deployment. For some
// minutes Azure says it of one that was just made, too.
func noDeployment(err error) bool {
	e := answered(err)
	return e != nil && e.ProviderStatus == http.StatusNotFound &&
		(strings.EqualFold(e.Code, "DeploymentNotFound") || strings.Contains(strings.ToLower(e.Message), "deployment for this resource does not exist"))
}

// lacksResponses reports whether err, an answer of the Responses API, says that the
// resource does not have it, or that the deployment's model does not work with it. The
// second is a 400: "Model not supported", or the code OperationNotSupported.
func lacksResponses(err error) bool {
	e := answered(err)
	if e == nil {
		return false
	}
	switch e.ProviderStatus {
	case http.StatusNotFound:
		return !noDeployment(err)
	case http.StatusBadRequest:
		msg := strings.ToLower(e.Message)
		return strings.EqualFold(e.Code, "OperationNotSupported") || strings.Contains(msg, "model not supported") ||
			strings.Contains(msg, "does not work with the specified model")
	}
	return false
}

// ChatRouteDrops names the settings that a request leaves behind when it goes over
// the Responses API at once.
func (p *Provider) ChatRouteDrops(req *models.ChatCompletionRequest) (models.ChatRoute, []string) {
	if !p.goesOverResponses(req) {
		return "", nil
	}
	return models.RouteResponses, p.overResponses(nil).Drops(req)
}

// overResponses sends with a call's place; a caller that sends nothing has none.
func (p *Provider) overResponses(place *place) openai.OverResponses {
	return openai.OverResponses{
		ProviderID: p.id, Policy: "azure", Model: resolveDeployment, Route: p.tools.route,
		Create: func(ctx context.Context, body []byte) ([]byte, int, error) {
			return p.createResponse(ctx, place, body)
		},
		CreateStream: func(ctx context.Context, body []byte) (io.ReadCloser, int, error) {
			return p.streamResponse(ctx, place, body)
		},
		Secrets: func(context.Context) []string { return []string{p.apiKey} },
	}
}

// createResponse and streamResponse are not CreateResponse and StreamResponse: those
// would open the gateway's own /v1/responses for Azure entries.
func (p *Provider) createResponse(ctx context.Context, place *place, body []byte) ([]byte, int, error) {
	if err := place.take(ctx); err != nil {
		return nil, 0, err
	}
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

func (p *Provider) streamResponse(ctx context.Context, place *place, body []byte) (io.ReadCloser, int, error) {
	if err := place.take(ctx); err != nil {
		return nil, 0, err
	}
	resp, err := p.postResponse(ctx, body, func(r *http.Request) (*http.Response, error) {
		r.Header.Set("Accept", "text/event-stream")
		return common.DoStream(p.httpClient, r)
	})
	if err != nil {
		return nil, 0, err
	}
	if resp.StatusCode != http.StatusOK {
		defer resp.Body.Close()
		answer, err := io.ReadAll(io.LimitReader(resp.Body, 1024*1024))
		if err != nil {
			return nil, resp.StatusCode, common.ReadError(err, resp.StatusCode, "reading responses error")
		}
		return nil, resp.StatusCode, parseProviderError(resp.StatusCode, answer, p.apiKey)
	}
	return resp.Body, resp.StatusCode, nil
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
