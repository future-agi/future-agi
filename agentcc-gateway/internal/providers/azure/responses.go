package azure

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// An Azure entry serves the gateway's /v1/responses (providers.ResponsesProvider,
// ResponsesRetriever and ResponsesBindingProvider): Azure takes the body as OpenAI
// does, with the deployment as the model.

// maxResponseBytes is the longest answer that is read, as at OpenAI.
const maxResponseBytes = 10 * 1024 * 1024

// CreateResponse sends a request of the Responses API as the client wrote it.
func (p *Provider) CreateResponse(ctx context.Context, body []byte) ([]byte, int, error) {
	place := &place{slots: p.slots}
	defer place.giveBack()
	return p.createResponse(ctx, place, body)
}

// StreamResponse is CreateResponse for a stream. The call's place goes back when the
// stream is closed.
func (p *Provider) StreamResponse(ctx context.Context, body []byte) (io.ReadCloser, int, error) {
	place := &place{slots: p.slots}
	stream, status, err := p.streamResponse(ctx, place, body)
	if err != nil {
		place.giveBack()
		return nil, status, err
	}
	return &semaphoreReadCloser{ReadCloser: stream, release: place.giveBack}, status, nil
}

// GetResponse reads a background response from the resource that made it.
func (p *Provider) GetResponse(ctx context.Context, id string) ([]byte, int, error) {
	if err := p.acquireSemaphore(ctx); err != nil {
		return nil, 0, err
	}
	defer p.releaseSemaphore()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, p.responsesURL()+"/"+url.PathEscape(id), nil)
	if err != nil {
		return nil, 0, models.ErrInternal(fmt.Sprintf("creating response retrieval request: %v", err))
	}
	p.setAuth(req)
	resp, err := p.httpClient.Do(req)
	if err != nil {
		if common.TimedOut(ctx, err) {
			return nil, 0, models.ErrGatewayTimeout("response retrieval timed out")
		}
		return nil, 0, models.ErrUpstreamProvider(0, fmt.Sprintf("response retrieval failed: %s", common.TransportCause(err)))
	}
	defer resp.Body.Close()
	return p.readResponse(resp)
}

// ResponsesBinding names, one way, the resource and the credential that a response is
// made with. It leaves neither.
func (p *Provider) ResponsesBinding(context.Context) string {
	req := &http.Request{Header: make(http.Header)}
	p.headers.Apply(req)
	identity, _ := json.Marshal(struct {
		Provider, Endpoint, Credential string
		Headers                        http.Header
	}{p.id, p.responsesURL(), p.apiKey, req.Header})
	return models.CredentialFingerprint(string(identity))
}

// responsesURL is the resource's Responses API. The v1 path takes no api-version.
func (p *Provider) responsesURL() string { return p.baseURL + "/openai/v1/responses" }

// readResponse reads an answer of the Responses API that is not streamed.
func (p *Provider) readResponse(resp *http.Response) ([]byte, int, error) {
	answer, err := io.ReadAll(io.LimitReader(resp.Body, maxResponseBytes+1))
	if err != nil {
		return nil, resp.StatusCode, common.ReadError(err, resp.StatusCode, "reading responses body")
	}
	if len(answer) > maxResponseBytes {
		return nil, resp.StatusCode, models.ErrUpstreamProvider(http.StatusBadGateway, "the provider's response is longer than the gateway reads")
	}
	if resp.StatusCode != http.StatusOK {
		return nil, resp.StatusCode, p.refusedResponse(resp, answer)
	}
	return answer, resp.StatusCode, nil
}

// refusedResponse is a refusal of the Responses API, with the time to wait that Azure
// names.
func (p *Provider) refusedResponse(resp *http.Response, answer []byte) *models.APIError {
	refusal := parseProviderError(resp.StatusCode, answer, p.apiKey)
	refusal.RetryAfter = resp.Header.Get("Retry-After")
	return refusal
}
