package gemini

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/admission"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// A Vertex AI project serves more than Gemini, each kind of model at an address
// and in a form of its own (Google's pages on partner and open models, and
// Anthropic's on Claude on Google Cloud, read on 25 December 2026):
//
//   - Claude: publishers/anthropic/models/<model>:rawPredict, and
//     :streamRawPredict for a stream. The body is the Messages API's, with
//     anthropic_version in it and without the model;
//   - Mistral: publishers/mistralai/models/<model>:rawPredict, the same for a
//     stream. The body is a chat completions request, whose model is named
//     without its "@<version>";
//   - open models and Grok: endpoints/openapi/chat/completions, for every one of
//     them. The body names the model as "<publisher>/<model>".
//
// The gateway already translates to these APIs. So the adapters of those APIs
// write the body and read the answer here too, over vertexCall, which gives each
// request the address, the body and the credential that Vertex AI wants.

// vertexAPI is the API that Vertex AI serves a model on.
type vertexAPI int

const (
	vertexGemini vertexAPI = iota
	vertexClaude
	vertexMistral
	vertexOpenModel
)

// vertexAnthropicVersion is the version of the Messages API that the adapter
// writes, by the name it has on Vertex AI.
const vertexAnthropicVersion = "vertex-2023-10-16"

// vertexPublishers are the publishers that Vertex AI names before a model. Any
// other first segment of a name is a gateway provider's id ("vertex_ai/...").
var vertexPublishers = map[string]vertexAPI{
	"google":      vertexGemini,
	"anthropic":   vertexClaude,
	"mistralai":   vertexMistral,
	"meta":        vertexOpenModel,
	"deepseek-ai": vertexOpenModel,
	"qwen":        vertexOpenModel,
	"openai":      vertexOpenModel,
	"zai-org":     vertexOpenModel,
	"minimaxai":   vertexOpenModel,
	"moonshotai":  vertexOpenModel,
	"xai":         vertexOpenModel,
}

// vertexModelNames are the beginnings of the names of the models that are not
// Gemini and that Vertex AI's pages write without a publisher.
var vertexModelNames = []struct {
	begins string
	api    vertexAPI
}{
	{"claude-", vertexClaude},
	{"mistral-", vertexMistral},
	{"codestral", vertexMistral},
	{"ministral", vertexMistral},
	{"magistral", vertexMistral},
	{"pixtral", vertexMistral},
}

// openModelSuffix ends the name of an open model that Google serves
// ("google/gemma-4-26b-a4b-it-maas").
const openModelSuffix = "-maas"

// vertexModel is the API that serves model on Vertex AI, and the name it has
// there. The name is its own Vertex name: asked again, it stays.
func vertexModel(model string) (vertexAPI, string) {
	name := model
	for {
		publisher, rest, ok := strings.Cut(name, "/")
		if !ok {
			break
		}
		api, known := vertexPublishers[strings.ToLower(publisher)]
		if strings.HasSuffix(rest, openModelSuffix) && !strings.Contains(rest, "/") || known && api == vertexOpenModel {
			return vertexOpenModel, name
		}
		if known && api == vertexGemini {
			return vertexGemini, resolveModelName(name)
		}
		name = rest
		if known {
			return api, name
		}
	}
	lower := strings.ToLower(name)
	for _, m := range vertexModelNames {
		if strings.HasPrefix(lower, m.begins) {
			return m.api, name
		}
	}
	return vertexGemini, resolveModelName(model)
}

// modelTarget is vertexModel for this provider: the Gemini API serves Gemini only.
func (p *Provider) modelTarget(model string) (vertexAPI, string) {
	if !p.vertexAI {
		return vertexGemini, resolveModelName(model)
	}
	return vertexModel(model)
}

// ServesNativeGenAI reports whether model answers Google's own GenAI requests
// here. Claude, Mistral and the open models do not: a request in that form has
// to be translated for them.
func (p *Provider) ServesNativeGenAI(model string) bool {
	api, _ := p.modelTarget(model)
	return api == vertexGemini
}

// PartnerAdapter is an adapter that speaks a partner model's API.
type PartnerAdapter interface {
	ChatCompletion(context.Context, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error)
	StreamChatCompletion(context.Context, *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error)
	// Through sends the adapter's calls over rt and counts them against slots.
	Through(rt http.RoundTripper, slots *admission.Limiter)
}

// PartnerMaker makes an adapter from a provider's config.
type PartnerMaker func(id string, cfg config.ProviderConfig) (PartnerAdapter, error)

// ServePartners gives a Vertex AI provider the adapters for its models that are
// not Gemini: one for the Messages API and one for chat completions. cfg is the
// config p was made from. The adapters share p's connections, slots and login. On
// the Gemini API there is nothing to do.
func (p *Provider) ServePartners(cfg config.ProviderConfig, messages, chat PartnerMaker) error {
	if !p.vertexAI {
		return nil
	}
	cfg.DefaultTimeout = p.httpClient.Timeout
	cfg.OAuthBearer = false // vertexCall sets the credential
	cfg.APIPathPrefix = nil
	partners := make(map[vertexAPI]PartnerAdapter, 3)
	for _, kind := range []struct {
		api          vertexAPI
		providerType string
		newAdapter   PartnerMaker
	}{{vertexClaude, "", messages}, {vertexMistral, "mistral", chat}, {vertexOpenModel, "", chat}} {
		cfg.Type = kind.providerType
		adapter, err := kind.newAdapter(p.id, cfg)
		if err != nil {
			return err
		}
		adapter.Through(vertexCall{p: p, api: kind.api}, p.slots)
		partners[kind.api] = adapter
	}
	p.partners = partners
	return nil
}

// partnerRequest is the adapter for api and the copy of req that it gets.
func (p *Provider) partnerRequest(req *models.ChatCompletionRequest, api vertexAPI, model string) (PartnerAdapter, *models.ChatCompletionRequest, error) {
	if !strings.Contains(p.baseURL, "/projects/") {
		missing := models.ErrBadRequest("vertex_project_missing", fmt.Sprintf(
			"Vertex AI serves model %q only under a project. Set the project and the location of provider %q.", model, p.id))
		// Vertex AI's own answer without a project: it sends the request on to
		// another provider of the model, if there is one.
		missing.UpstreamStatus = http.StatusNotFound
		return nil, nil, missing
	}
	adapter, ok := p.partners[api]
	if !ok {
		return nil, nil, models.ErrInternal(fmt.Sprintf("gemini: provider %q has no adapter for the partner models of Vertex AI", p.id))
	}
	out := *req
	out.Model = model
	return adapter, &out, nil
}

// chatPartner sends a chat request for a partner model.
func (p *Provider) chatPartner(ctx context.Context, req *models.ChatCompletionRequest, api vertexAPI, model string) (*models.ChatCompletionResponse, error) {
	adapter, partnerReq, err := p.partnerRequest(req, api, model)
	if err != nil {
		return nil, err
	}
	refusal := &vertexRefusal{}
	resp, err := adapter.ChatCompletion(context.WithValue(ctx, vertexRefusalKey{}, refusal), partnerReq)
	return resp, p.partnerError(refusal, err)
}

// streamPartner is chatPartner for a streamed answer. Like every adapter, it
// has the error ready before it closes the chunks: the server looks for it then
// and does not wait.
func (p *Provider) streamPartner(ctx context.Context, req *models.ChatCompletionRequest, api vertexAPI, model string) (<-chan models.StreamChunk, <-chan error) {
	chunks := make(chan models.StreamChunk, 64)
	errs := make(chan error, 1)
	adapter, partnerReq, err := p.partnerRequest(req, api, model)
	if err != nil {
		close(chunks)
		errs <- err
		close(errs)
		return chunks, errs
	}
	refusal := &vertexRefusal{}
	adapterChunks, adapterErrs := adapter.StreamChatCompletion(context.WithValue(ctx, vertexRefusalKey{}, refusal), partnerReq)
	go func() {
		defer close(chunks)
		defer close(errs)
		for chunk := range adapterChunks {
			select {
			case chunks <- chunk:
			case <-ctx.Done(): // nobody reads on; the adapter ends too
			}
			size := 0
			for _, c := range chunk.Choices {
				if size += c.Delta.CallBytes(); c.Delta.Content != nil {
					size += len(*c.Delta.Content)
				}
			}
			answer.Taken(ctx, chunks, size)
		}
		for err := range adapterErrs {
			errs <- p.partnerError(refusal, err)
		}
	}()
	return chunks, errs
}

// vertexRefusal holds the error that vertexCall read from an answer in Google's
// form, or from one whose text may not be shown, and the token that it sent. The
// adapters know only the errors of their own API, and no token.
type vertexRefusal struct {
	err        *models.APIError
	sentSecret string
}

type vertexRefusalKey struct{}

// partnerError is the error of a call that an adapter ended with err.
func (p *Provider) partnerError(refusal *vertexRefusal, err error) error {
	if err == nil {
		return nil
	}
	if refusal.err != nil {
		return refusal.err
	}
	status := http.StatusBadGateway
	var apiErr *models.APIError
	if errors.As(err, &apiErr) {
		p.dropRefusedToken(apiErr, refusal.sentSecret)
		status = apiErr.Status
	}
	if errorBodyEchoesSecret([]byte(err.Error()), refusal.sentSecret) {
		return models.UpstreamRejection(status)
	}
	return err
}

// vertexCall sends an adapter's request to the address of its model on Vertex AI.
type vertexCall struct {
	p   *Provider
	api vertexAPI
}

func (v vertexCall) RoundTrip(req *http.Request) (*http.Response, error) {
	out := req.Clone(req.Context())
	// The adapter's own API takes these. A redirected request goes on without them.
	for _, name := range []string{"x-api-key", "anthropic-version", "Authorization"} {
		out.Header.Del(name)
	}
	if req.Response != nil {
		return v.p.httpClient.Transport.RoundTrip(out)
	}
	if err := v.address(out); err != nil {
		return nil, err
	}
	v.p.setAPIKey(out)
	for name, value := range v.p.headers {
		if strings.EqualFold(name, "Authorization") {
			out.Header.Set(name, value) // as on the calls to Gemini
		}
	}
	refusal, _ := req.Context().Value(vertexRefusalKey{}).(*vertexRefusal)
	if refusal == nil {
		refusal = &vertexRefusal{}
	}
	*refusal = vertexRefusal{sentSecret: sentToken(out)}
	resp, err := v.p.httpClient.Transport.RoundTrip(out)
	if err != nil {
		return nil, err
	}
	if resp.StatusCode < http.StatusBadRequest {
		v.inspect(resp, refusal, req.Header.Get("Accept") == "text/event-stream")
		return resp, nil
	}
	if err := v.readRefusal(resp, refusal); err != nil {
		return nil, err
	}
	return resp, nil
}

// CloseIdleConnections lets an adapter retry on a new connection.
func (v vertexCall) CloseIdleConnections() { v.p.httpClient.CloseIdleConnections() }

// address gives req the URL and the body of its model on Vertex AI.
func (v vertexCall) address(req *http.Request) error {
	if req.Body == nil {
		return errors.New("a request without a body")
	}
	body, err := io.ReadAll(req.Body)
	_ = req.Body.Close()
	if err != nil {
		return err
	}
	base := strings.Replace(v.p.baseURL, "/v1beta1/projects/", "/v1/projects/", 1)
	address := base + "/endpoints/openapi/chat/completions"
	if v.api != vertexOpenModel {
		var fields map[string]json.RawMessage
		var model string
		var stream bool
		if err := json.Unmarshal(body, &fields); err != nil {
			return err
		}
		if err := json.Unmarshal(fields["model"], &model); err != nil {
			return err
		}
		if raw := fields["stream"]; len(raw) > 0 {
			if err := json.Unmarshal(raw, &stream); err != nil {
				return err
			}
		}
		publisher := "mistralai"
		if v.api == vertexClaude {
			publisher = "anthropic"
			delete(fields, "model")
			fields["anthropic_version"] = json.RawMessage(`"` + vertexAnthropicVersion + `"`)
		} else {
			name, _, _ := strings.Cut(model, "@")
			fields["model"], _ = json.Marshal(name)
		}
		if body, err = json.Marshal(fields); err != nil {
			return err
		}
		action := "rawPredict"
		if stream {
			action = "streamRawPredict"
		}
		address = fmt.Sprintf("%s/publishers/%s/models/%s:%s", base, publisher, url.PathEscape(model), action)
	}
	if req.URL, err = url.Parse(address); err != nil {
		return err
	}
	req.Host = ""
	req.ContentLength = int64(len(body))
	req.Body = io.NopCloser(bytes.NewReader(body))
	req.GetBody = func() (io.ReadCloser, error) { return io.NopCloser(bytes.NewReader(body)), nil }
	return nil
}

// readRefusal reads the body of a refusal and puts it back. It keeps the
// gateway's error for one in Google's form, for a refused credential, and for one
// that repeats the token: those are read as on the calls to Gemini.
func (v vertexCall) readRefusal(resp *http.Response, refusal *vertexRefusal) error {
	sentSecret := refusal.sentSecret
	if resp.StatusCode == http.StatusUnauthorized && v.p.tokenProvider != nil {
		v.p.tokenProvider.Invalidate(sentSecret)
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, 1024*1024))
	_ = resp.Body.Close()
	if err != nil {
		return err
	}
	resp.Body = io.NopCloser(bytes.NewReader(body))
	if !inGoogleForm(body) && !vertexRefusalStatus(resp.StatusCode) && len(body) <= maxVertexErrorInspectionBytes && !errorBodyEchoesSecret(body, sentSecret) {
		return nil
	}
	refusal.err = v.p.parseError(resp.StatusCode, body, sentSecret)
	if refusal.err != nil && (resp.StatusCode == http.StatusTooManyRequests || resp.StatusCode == http.StatusServiceUnavailable) {
		refusal.err.RetryAfter = strings.TrimSpace(resp.Header.Get("Retry-After"))
	}
	return nil
}

// inGoogleForm reports whether body is an error with a status of Google's.
func inGoogleForm(body []byte) bool {
	const none = 0
	return effectiveGeminiErrorStatus(none, body) != none
}

// errPartnerRefused ends an answer whose error vertexRefusal holds.
var errPartnerRefused = errors.New("the answer holds an error")

// inspect puts a body on resp from which the adapter gets no error that it may not
// or cannot read: refusal holds that one. A stream is looked at event by event, a
// whole answer at its start, where an error fits.
func (v vertexCall) inspect(resp *http.Response, refusal *vertexRefusal, stream bool) {
	body := resp.Body
	refused := func(data []byte) bool {
		refusal.err = v.answerError(data, refusal.sentSecret)
		return refusal.err != nil
	}
	read := struct {
		io.Reader
		io.Closer
	}{nil, body}
	if stream {
		read.Reader = &partnerEvents{events: streaming.NewEventReader(body), refused: refused}
	} else {
		start, err := io.ReadAll(io.LimitReader(body, maxVertexErrorInspectionBytes))
		read.Reader = io.MultiReader(bytes.NewReader(start), body)
		if err == nil && refused(start) {
			read.Reader = &partnerEvents{err: errPartnerRefused}
		}
	}
	resp.Body = read
}

// answerError is the error in data, an event or a whole answer, when it is in
// Google's form, repeats the token, or has no type in a Claude answer. nil leaves it
// to the adapter.
func (v vertexCall) answerError(data []byte, sentSecret string) *models.APIError {
	if !bytes.Contains(data, []byte(`"error"`)) || !isStreamErrorEvent(string(data)) {
		return nil
	}
	var event struct {
		Type string `json:"type"`
	}
	_ = json.Unmarshal(data, &event)
	known := v.api != vertexClaude || event.Type == "error"
	if known && !inGoogleForm(data) && !errorBodyEchoesSecret(data, sentSecret) {
		return nil
	}
	return v.p.errorEvent(string(data), sentSecret)
}

// partnerEvents reads a stream event by event, and ends it at a refused one.
type partnerEvents struct {
	events  *streaming.EventReader
	refused func(data []byte) bool
	pending []byte
	err     error
}

func (a *partnerEvents) Read(b []byte) (int, error) {
	for len(a.pending) == 0 {
		if a.err != nil {
			return 0, a.err
		}
		var event streaming.Event
		event, a.err = a.events.Next()
		if errors.Is(a.err, answer.ErrTooManyEntries) {
			continue
		}
		data := event.Data()
		if len(data) == 0 {
			data = event.Raw // an error that came as a whole answer
		}
		if a.refused(data) {
			a.err = errPartnerRefused
			continue
		}
		a.pending = event.Raw
	}
	n := copy(b, a.pending)
	a.pending = a.pending[n:]
	return n, nil
}
