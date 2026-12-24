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

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The gateway's own shutdown cuts a stream before its first chunk: the
// customer pays what a client's cancel at that point costs, nothing. A stream
// that already gave output is still charged.

// chargeCut calls cut once the client has the stream's first text.
type chargeCut struct {
	*httptest.ResponseRecorder
	cut func()
}

func (c chargeCut) Write(b []byte) (int, error) {
	if bytes.Contains(b, []byte("partial")) {
		c.cut()
	}
	return c.ResponseRecorder.Write(b)
}

// When a request on Future AGI credits is cut.
const (
	cutUnansweredCall   = "a call with no answer"
	cutBeforeFirstChunk = "a stream before its first chunk"
	cutAfterText        = "a stream after its first text"
)

// managedCutCharge is what the org pays from its Future AGI credits for a
// request on surface that cause cuts at when.
func managedCutCharge(t *testing.T, surface, when string, cause error) int64 {
	t.Helper()
	g := newManagedTestGateway(t, managedOptIn())
	g.ledger.SetMicros("org-m", auth.USDToMicros(1))
	ctx, cancel := context.WithCancelCause(context.Background())
	defer cancel(nil)
	cut := func() { cancel(cause) }
	body := atHoldStreamBody(surface)
	switch when {
	case cutAfterText:
		atHoldHangingUpstream(g, g.managed, true)
	case cutBeforeFirstChunk:
		_, dispatched := atHoldSilentStreamUpstream(g, g.managed)
		go cancelOnDispatch(dispatched, cut)
	case cutUnansweredCall:
		_, dispatched := atHoldHangingUpstream(g, g.managed, false)
		go cancelOnDispatch(dispatched, cut)
		body = strings.Replace(body, `"stream":true`, `"stream":false`, 1)
	}
	req := httptest.NewRequest(http.MethodPost, surface, strings.NewReader(body)).WithContext(ctx)
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	g.srv.httpServer.Handler.ServeHTTP(chargeCut{httptest.NewRecorder(), cut}, req)
	if g.managed.calls() != 1 {
		t.Fatalf("upstream calls = %d, want 1", g.managed.calls())
	}
	spent, held := settledAccount(t, g)
	if held != 0 {
		t.Fatalf("held = %d micros after the stream ended, want 0", held)
	}
	return spent
}

func TestManagedStreamCutByShutdownBeforeItsFirstChunkCostsNothing(t *testing.T) {
	for _, surface := range managedSurfaces {
		t.Run(surface, func(t *testing.T) {
			if got := managedCutCharge(t, surface, cutBeforeFirstChunk, context.Canceled); got != 0 {
				t.Errorf("a client's cancel before the first chunk cost %d micros, want 0", got)
			}
			if got := managedCutCharge(t, surface, cutBeforeFirstChunk, errServerShutdown); got != 0 {
				t.Errorf("the shutdown before the first chunk cost %d micros, want 0", got)
			}
			if got := managedCutCharge(t, surface, cutAfterText, errServerShutdown); got <= 0 {
				t.Errorf("the shutdown after the first text cost %d micros, want a charge", got)
			}
		})
	}
}

// A call that is not a stream keeps its rule: whoever cuts it, it is charged,
// because the provider may finish it and bill it.
func TestManagedCallCutByShutdownCostsWhatAClientCancelCosts(t *testing.T) {
	for _, surface := range managedSurfaces {
		t.Run(surface, func(t *testing.T) {
			want := managedCutCharge(t, surface, cutUnansweredCall, context.Canceled)
			if got := managedCutCharge(t, surface, cutUnansweredCall, errServerShutdown); got != want || got <= 0 {
				t.Errorf("the shutdown cost %d micros; a client's cancel costs %d", got, want)
			}
		})
	}
}

// prepaidCutCharge is managedCutCharge for the routes that Future AGI credits
// do not reach: what a managed key pays from its prepaid balance.
func prepaidCutCharge(t *testing.T, path, body string, started bool, cause error) int64 {
	t.Helper()
	dispatched := make(chan struct{}, 4)
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			return
		}
		_, _ = io.Copy(io.Discard, r.Body)
		if started {
			w.Header().Set("Content-Type", "text/event-stream")
			event := `data: {"id":"c1","object":"chat.completion.chunk","model":"gpt-4o","choices":[{"index":0,"delta":{"content":"partial answer"}}]}`
			if strings.HasSuffix(r.URL.Path, "/responses") {
				event = "event: response.output_text.delta\n" + `data: {"type":"response.output_text.delta","item_id":"m1","output_index":0,"content_index":0,"delta":"partial answer"}`
			}
			_, _ = io.WriteString(w, event+"\n\n")
			w.(http.Flusher).Flush()
		}
		dispatched <- struct{}{}
		select {
		case <-r.Context().Done():
		case <-time.After(10 * time.Second):
		}
	}))
	t.Cleanup(up.Close)

	const key = "sk-shutdown-prepaid-key-0123456789"
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "managed", Key: key, Owner: "o", KeyType: "managed", CreditBalance: 1,
		Metadata: map[string]string{"org_id": "org-cut"}}}
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: up.URL, APIFormat: "openai", Models: []string{"gpt-4o"}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	tenants := tenant.NewStore()
	tenants.Set("org-cut", &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"openai": {Enabled: true, APIKey: "org-key", Models: []string{"gpt-4o"}},
	}})
	keys := auth.NewKeyStore(cfg.Auth)
	mdb := testModelDBPtr()
	engine := pipeline.NewEngine(authplugin.New(keys, true), costplugin.New(true, mdb.Load, tenants, nil), creditsplugin.New(true, keys))
	srv := New(cfg, "", registry, engine, keys, nil, nil, nil, mdb, tenants, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	ctx, cancel := context.WithCancelCause(context.Background())
	defer cancel(nil)
	cut := func() { cancel(cause) }
	if !started {
		go cancelOnDispatch(dispatched, cut)
	}
	before := keys.List()[0].BalanceMicros()
	req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body)).WithContext(ctx)
	req.Header.Set("Authorization", "Bearer "+key)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(chargeCut{w, cut}, req)
	if ctx.Err() == nil {
		t.Fatalf("the stream ended before the cut: %d %s", w.Code, w.Body)
	}
	return before - keys.List()[0].BalanceMicros()
}

func TestPrepaidStreamCutByShutdownCostsWhatAClientCancelCosts(t *testing.T) {
	for _, tc := range []struct{ name, path, body string }{
		{"responses", "/v1/responses", `{"model":"gpt-4o","stream":true,"input":"hi"}`},
		{"genai", "/v1beta/models/gpt-4o:streamGenerateContent?alt=sse", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := prepaidCutCharge(t, tc.path, tc.body, false, errServerShutdown); got != 0 {
				t.Errorf("the shutdown before the first chunk cost %d micros, want 0", got)
			}
			want := prepaidCutCharge(t, tc.path, tc.body, true, context.Canceled)
			if got := prepaidCutCharge(t, tc.path, tc.body, true, errServerShutdown); got != want || got <= 0 {
				t.Errorf("the shutdown after the first text cost %d micros; a client's cancel costs %d", got, want)
			}
		})
	}
}
