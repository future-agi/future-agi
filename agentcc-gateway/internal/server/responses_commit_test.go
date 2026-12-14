package server

import (
	"bytes"
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/responses"
	"github.com/futureagi/agentcc-gateway/internal/toolview"
)

const (
	commitResponseID  = "resp_commit_1"
	commitResponseOrg = "org-commit"
)

// committedResponseBody is a synthetic, complete text Responses reply.
func committedResponseBody(store string) []byte {
	return []byte(`{"id":"` + commitResponseID + `","object":"response","model":"gpt-5.5",` +
		`"status":"completed","store":` + store + `,"output":[{"type":"message","id":"msg_1",` +
		`"role":"assistant","status":"completed","content":[{"type":"output_text",` +
		`"text":"synthetic answer"}]}],"usage":{"input_tokens":3,"output_tokens":2,"total_tokens":5}}`)
}

// responsesCommitProvider answers every Responses request with one body.
type responsesCommitProvider struct {
	body  []byte
	calls int
}

func (p *responsesCommitProvider) CreateResponse(context.Context, []byte) ([]byte, int, error) {
	p.calls++
	return p.body, http.StatusOK, nil
}

func (p *responsesCommitProvider) StreamResponse(context.Context, []byte) (io.ReadCloser, int, error) {
	return nil, 0, models.ErrInternal("not streamed in this test")
}

// storedResponseObserver runs where the request log and trace exporters run,
// in the parallel post-plugin phase, and records whether the response could
// already be retrieved when they export the request.
type storedResponseObserver struct {
	store *responses.Store
	seen  chan bool
}

func (o *storedResponseObserver) Name() string         { return "stored-response-observer" }
func (o *storedResponseObserver) Priority() int        { return 900 }
func (o *storedResponseObserver) IsPostParallel() bool { return true }
func (o *storedResponseObserver) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (o *storedResponseObserver) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	o.seen <- o.store.Get(commitResponseID, commitResponseOrg) != nil
	return pipeline.ResultContinue()
}

// responsesOutputRefusal refuses every response, as a blocking output check.
type responsesOutputRefusal struct{}

func (responsesOutputRefusal) Name() string  { return "output-refusal" }
func (responsesOutputRefusal) Priority() int { return 50 }
func (responsesOutputRefusal) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (responsesOutputRefusal) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultError(models.ErrGuardrailBlocked("content_blocked", "Response blocked by policy"))
}

func createCommittedResponse(t *testing.T, h *Handlers, provider *responsesCommitProvider) *httptest.ResponseRecorder {
	t.Helper()
	return createCommittedResponseFor(t, h, provider, `{"model":"gpt-5.5","input":"synthetic question"}`)
}

// createCommittedResponseFor is createCommittedResponse for the client's own
// request body.
func createCommittedResponseFor(t *testing.T, h *Handlers, provider *responsesCommitProvider, request string) *httptest.ResponseRecorder {
	t.Helper()
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.EndpointType = "responses"
	w := httptest.NewRecorder()
	h.handleResponseNonStream(context.Background(), w, rc, provider,
		toolview.Responses([]byte(request)), commitResponseOrg, false, nil, false)
	return w
}

// An accepted response is stored before the observers export the request,
// and a later retrieval returns exactly what the caller was given.
func TestResponsesStoredBeforeObserversExport(t *testing.T) {
	store := responses.NewStore(time.Minute)
	observer := &storedResponseObserver{store: store, seen: make(chan bool, 1)}
	provider := &responsesCommitProvider{body: committedResponseBody("true")}
	h := &Handlers{engine: pipeline.NewEngine(observer), responsesStore: store}

	w := createCommittedResponse(t, h, provider)
	if w.Code != http.StatusOK || provider.calls != 1 {
		t.Fatalf("status = %d, provider calls = %d; want 200 and 1: %s", w.Code, provider.calls, w.Body.String())
	}
	select {
	case seen := <-observer.seen:
		if !seen {
			t.Error("observers exported the request before its response was stored")
		}
	default:
		t.Fatal("observer did not run")
	}
	stored := store.Get(commitResponseID, commitResponseOrg)
	if stored == nil {
		t.Fatal("accepted response was not stored")
	}
	if !bytes.Equal(stored.Body, w.Body.Bytes()) {
		t.Errorf("retrieved body differs from the delivered one:\nretrieved %s\ndelivered %s", stored.Body, w.Body.Bytes())
	}
}

// A response the client asked not to store (store: false) is delivered and
// not kept. Whether a response is kept follows the client's request, never the
// upstream's echo of store: some upstreams (OpenRouter) echo store: false on
// every response, so the echo alone cannot opt a response out.
func TestResponsesStoreFalseIsDeliveredNotKept(t *testing.T) {
	store := responses.NewStore(time.Minute)
	provider := &responsesCommitProvider{body: committedResponseBody("false")}
	h := &Handlers{engine: pipeline.NewEngine(), responsesStore: store}

	w := createCommittedResponseFor(t, h, provider, `{"model":"gpt-5.5","input":"synthetic question","store":false}`)
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "synthetic answer") {
		t.Fatalf("status = %d: %s", w.Code, w.Body.String())
	}
	if store.Get(commitResponseID, commitResponseOrg) != nil {
		t.Error("a response with store false was kept")
	}
}

// A client that did not opt out keeps its response even when the upstream
// echoes store: false.
func TestResponsesUpstreamStoreFalseEchoAloneIsKept(t *testing.T) {
	store := responses.NewStore(time.Minute)
	provider := &responsesCommitProvider{body: committedResponseBody("false")}
	h := &Handlers{engine: pipeline.NewEngine(), responsesStore: store}

	w := createCommittedResponse(t, h, provider)
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "synthetic answer") {
		t.Fatalf("status = %d: %s", w.Code, w.Body.String())
	}
	if store.Get(commitResponseID, commitResponseOrg) == nil {
		t.Error("a response the client asked to keep was dropped on the upstream's store false echo")
	}
}

// A response an output check refuses is neither delivered nor stored, and the
// provider is called once.
func TestRefusedResponsesAreNeitherDeliveredNorStored(t *testing.T) {
	store := responses.NewStore(time.Minute)
	provider := &responsesCommitProvider{body: committedResponseBody("true")}
	h := &Handlers{engine: pipeline.NewEngine(responsesOutputRefusal{}), responsesStore: store}

	w := createCommittedResponse(t, h, provider)
	if w.Code != http.StatusForbidden || provider.calls != 1 {
		t.Fatalf("status = %d, provider calls = %d; want 403 and 1", w.Code, provider.calls)
	}
	if strings.Contains(w.Body.String(), "synthetic answer") {
		t.Errorf("refused response was delivered: %s", w.Body.String())
	}
	if store.Get(commitResponseID, commitResponseOrg) != nil {
		t.Error("refused response was stored")
	}
}
