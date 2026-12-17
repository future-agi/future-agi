package server

// Review fixes on the cd292323 /v1/messages port: a translator error is
// recorded as the failure it was; with x-agentcc-include-metadata the native
// message_stop waits for the post-plugins, not for the upstream to close; a
// translated stream a deadline on its call cut ends at message_stop even when
// the provider leaves its error channel open.

import (
	"bufio"
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/anthropicfmt"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/translation"
)

// b3AnthFailingTranslator starts a message, then fails: it reports the error
// on errs first and queues its own error event after it, as the translator
// does.
type b3AnthFailingTranslator struct {
	translation.InboundTranslator
}

func (b3AnthFailingTranslator) StreamEventsFromCanonical(context.Context, *models.RequestContext, <-chan models.StreamChunk) (<-chan []byte, <-chan error) {
	events := make(chan []byte, 2)
	errs := make(chan error, 1)
	go func() {
		defer close(errs)
		defer close(events)
		events <- []byte("event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_t\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"fixture\",\"content\":[],\"usage\":{\"input_tokens\":1,\"output_tokens\":0}}}\n\n")
		errs <- errors.New("translator boom")
		events <- anthropicfmt.StreamErrorEvent(models.ErrUpstreamProvider(0, "translator boom"))
	}()
	return events, errs
}

func b3AnthCanonicalHandlers(t *testing.T) *Handlers {
	t.Helper()
	registry, err := providers.NewRegistry(config.DefaultConfig())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = registry.Close() })
	return &Handlers{engine: pipeline.NewEngine(), registry: registry}
}

// The client gets the translator's error event; the request log must record
// the failure too, not a success.
func TestB3AnthropicTranslatorErrorIsRecorded(t *testing.T) {
	translator, ok := translation.InboundFor("anthropic")
	if !ok {
		t.Fatal("anthropic translator not registered")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.IsStream = true
	rc.Model = "fixture"
	rc.Provider = "fixture"
	h := b3AnthCanonicalHandlers(t)
	w := httptest.NewRecorder()
	h.handleAnthropicStreamViaCanonical(ctx, w, rc, cacheUsageProvider{}, b3AnthFailingTranslator{translator}, &models.ChatCompletionRequest{Model: "fixture", Stream: true}, nil)
	if ctx.Err() != nil {
		t.Fatalf("stream did not end promptly: %v", ctx.Err())
	}
	body := w.Body.String()
	if _, message := b3AnthStreamError(t, body); !strings.Contains(message, "translator boom") {
		t.Errorf("stream ended with %q, want the translator's error event:\n%s", message, body)
	}
	b3AnthAssertNotFinished(t, body)
	var recorded *models.APIError
	for _, err := range rc.Errors {
		var apiErr *models.APIError
		if errors.As(err, &apiErr) && strings.Contains(apiErr.Message, "translator boom") {
			recorded = apiErr
		}
	}
	if recorded == nil || recorded.Status != http.StatusBadGateway {
		t.Fatalf("translator failure not recorded as a 502: rc.Errors=%v", rc.Errors)
	}
}

// b3AnthOpenErrsProvider streams one chunk, then, once a deadline on its call
// cut it, closes its chunks without an error, as providers do, and leaves its
// error channel open, which our line allows.
type b3AnthOpenErrsProvider struct {
	cacheUsageProvider
}

func (b3AnthOpenErrsProvider) StreamChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	text := "partial"
	chunks := make(chan models.StreamChunk, 1)
	chunks <- models.StreamChunk{ID: "msg_o", Model: req.Model, Choices: []models.StreamChoice{{Delta: models.Delta{Role: "assistant", Content: &text}}}}
	go func() {
		<-ctx.Done()
		close(chunks)
	}()
	return chunks, make(chan error)
}

func TestB3AnthropicCallDeadlineCutEndsWithAnOpenErrorChannel(t *testing.T) {
	translator, ok := translation.InboundFor("anthropic")
	if !ok {
		t.Fatal("anthropic translator not registered")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.IsStream = true
	rc.Model = "fixture"
	rc.Provider = "fixture"
	rc.StartTime = time.Now()
	rc.Agent.DeadlineMs = 200
	h := b3AnthCanonicalHandlers(t)
	w := httptest.NewRecorder()
	start := time.Now()
	h.handleAnthropicStreamViaCanonical(ctx, w, rc, b3AnthOpenErrsProvider{}, translator, &models.ChatCompletionRequest{Model: "fixture", Stream: true}, nil)
	if elapsed := time.Since(start); ctx.Err() != nil || elapsed > 2*time.Second {
		t.Fatalf("stream held for %v after its call's deadline (request ctx err %v), want it ended at message_stop", elapsed, ctx.Err())
	}
	body := w.Body.String()
	if code, _ := b3AnthStreamError(t, body); code != models.ErrTypeGatewayTimeout {
		t.Errorf("stream ended with %q, want %s:\n%s", code, models.ErrTypeGatewayTimeout, body)
	}
	b3AnthAssertNotFinished(t, body)
	var recorded bool
	for _, err := range rc.Errors {
		var apiErr *models.APIError
		if errors.As(err, &apiErr) && apiErr.Status == http.StatusGatewayTimeout {
			recorded = true
		}
	}
	if !recorded {
		t.Errorf("the cut was not recorded as a 504: rc.Errors=%v", rc.Errors)
	}
}

// b3AnthLingeringUpstream sends a whole native stream, then keeps its body
// open for linger before closing it. It records the connection each stream
// arrived on.
func b3AnthLingeringUpstream(t *testing.T, linger time.Duration) (*httptest.Server, *sync.Map) {
	t.Helper()
	conns := &sync.Map{}
	stream := b3AnthUpstreamStreams["/messages"]
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/messages") {
			io.WriteString(w, `{"data":[]}`)
			return
		}
		conns.Store(r.RemoteAddr, true)
		io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		io.WriteString(w, stream.head+stream.tail)
		w.(http.Flusher).Flush()
		select {
		case <-r.Context().Done():
		case <-time.After(linger):
		}
	}))
	t.Cleanup(ts.Close)
	return ts, conns
}

// b3AnthTimeToMessageStop is how long the client waits for message_stop's
// data, and that data.
func b3AnthTimeToMessageStop(t *testing.T, gateway string, headers map[string]string) (time.Duration, string) {
	t.Helper()
	start := time.Now()
	resp, err := http.DefaultClient.Do(b3AnthStreamRequest(t, gateway, b3AnthNativeRoute, headers))
	if err != nil {
		t.Fatalf("request: %v", err)
	}
	defer resp.Body.Close()
	reader := bufio.NewReader(resp.Body)
	inStop := false
	for {
		line, err := reader.ReadString('\n')
		if err != nil {
			t.Fatalf("stream ended before message_stop: %v", err)
		}
		if strings.HasPrefix(line, "event: message_stop") {
			inStop = true
			continue
		}
		if inStop && strings.HasPrefix(line, "data:") {
			elapsed := time.Since(start)
			io.Copy(io.Discard, reader)
			return elapsed, line
		}
	}
}

// With the header, message_stop waits for the post-plugins, which set the
// cost, but not for the upstream to close its body after the event.
func TestB3AnthropicStreamMetadataNotHeldByAnOpenUpstream(t *testing.T) {
	const linger = 1500 * time.Millisecond
	upstream, _ := b3AnthLingeringUpstream(t, linger)
	gateway := b3AnthStreamingGateway(t, upstream.URL, &metadataPostPlugin{})

	elapsed, data := b3AnthTimeToMessageStop(t, gateway, map[string]string{"x-agentcc-include-metadata": "true"})
	if !strings.Contains(data, `"agentcc_metadata"`) {
		t.Fatalf("message_stop carries no agentcc_metadata: %s", data)
	}
	if elapsed >= linger*2/3 {
		t.Errorf("message_stop with metadata took %v: it waited for the upstream to close (%v after the event)", elapsed, linger)
	}
}

// The upstream is still read to its end on the metadata path, so its
// connection is reused.
func TestB3AnthropicStreamMetadataKeepsTheUpstreamConnection(t *testing.T) {
	upstream, conns := b3AnthLingeringUpstream(t, 20*time.Millisecond)
	gateway := b3AnthStreamingGateway(t, upstream.URL, &metadataPostPlugin{})

	for range 4 {
		_, body := b3AnthPostStream(t, gateway, b3AnthNativeRoute, map[string]string{"x-agentcc-include-metadata": "true"})
		if !strings.Contains(body, `"agentcc_metadata"`) {
			t.Fatalf("message_stop carries no agentcc_metadata:\n%s", body)
		}
	}
	count := 0
	conns.Range(func(any, any) bool { count++; return true })
	if count != 1 {
		t.Errorf("four streamed calls with metadata used %d upstream connections, want 1", count)
	}
}
