package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
)

// While one refresh of the managed catalog rebuilds the model database, the
// catalog or the config changes and a second rebuild starts. Whatever the
// order in which they end, the newest prices are published last.
func TestTheNewestPricesArePublishedLast(t *testing.T) {
	const id, key = "acme/priced", "openrouter/acme/priced"
	const oldPrice, newPrice = 1e-6, 3e-6
	put := func(store *catalog.Store, price float64) {
		store.Put(&catalog.Snapshot{ProviderID: "openrouter", Source: catalog.OriginBundled, CatalogSource: catalog.SourceOpenRouter,
			Models: map[string]*catalog.Model{id: {ID: id, ContextLength: 1000, InputPerToken: price, OutputPerToken: price}}})
	}
	for name, withPriceList := range map[string]bool{"with the live price list": true, "without it": false} {
		for _, second := range []string{"catalog refresh", "config reload"} {
			t.Run(name+"/"+second, func(t *testing.T) {
				srv, ptr, _ := newCatalogueTestServer(t)
				h := srv.handlers
				if !withPriceList {
					srv.SetCatalogue(nil)
				}
				h.catalog = catalog.NewStore()
				put(h.catalog, oldPrice)

				rebuild := func() {
					if second == "catalog refresh" {
						srv.RefreshModelDB()
						return
					}
					cfg := *srv.cfg
					price := newPrice
					cfg.ModelDatabase.Overrides = map[string]config.ModelOverrideConfig{key: {Pricing: &config.PricingOverrideConfig{InputPerToken: &price}}}
					if err := h.ReloadRouting(&cfg, srv.registry); err != nil {
						t.Error(err)
					}
				}
				done := make(chan struct{})
				h.refreshModelDB(func() *catalog.Catalog {
					read := h.catalog.Load()
					if second == "catalog refresh" {
						put(h.catalog, newPrice)
					}
					// The first refresh has read the old price. When it does not
					// hold the lock here, the second rebuild ends before it.
					if h.modelDBMu.TryLock() {
						h.modelDBMu.Unlock()
						rebuild()
						close(done)
					} else {
						go func() { defer close(done); rebuild() }()
					}
					return read
				})
				<-done
				if m, ok := ptr.Load().Get(key); !ok || m.Pricing.InputPerToken != newPrice {
					t.Errorf("the published entry is %+v, want the price %v", m, newPrice)
				}
			})
		}
	}
}

// A request reads the published model database and does not wait for a rebuild.
func TestARebuildDoesNotHoldUpTheModelDatabase(t *testing.T) {
	srv, _, _ := newCatalogueTestServer(t)
	h := srv.handlers
	h.catalog = catalog.NewStore()
	h.refreshModelDB(func() *catalog.Catalog {
		read := make(chan *modeldb.ModelDB, 1)
		go func() { read <- h.ModelDB() }()
		select {
		case db := <-read:
			if db == nil {
				t.Error("no model database while a rebuild runs")
			}
		case <-time.After(10 * time.Second):
			t.Error("the model database waits for the rebuild")
		}
		return h.catalog.Load()
	})
}

// While a refresh waits for the upstream's answer, requests are served and
// every other way to rebuild the prices comes to its end. A lock taken in
// another order, or held for the fetch by one of them, would hang here.
func TestNothingWaitsForARunningPriceFetch(t *testing.T) {
	g := newCatalogAdminGateway(t, "")
	t.Cleanup(modeldb.ResetRuntimeModels)
	var hold atomic.Bool
	fetching, answer := make(chan struct{}, 1), make(chan struct{})
	letGo := sync.OnceFunc(func() { close(answer) })
	defer letGo()
	catalogRoutes := g.upstream.Config.Handler
	g.upstream.Config.Handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case strings.HasSuffix(r.URL.Path, "/chat/completions"):
			w.Header().Set("Content-Type", "application/json")
			io.WriteString(w, `{"id":"1","object":"chat.completion","model":"`+catalogTestModel+`","choices":[{"index":0,`+
				`"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`)
			return
		case r.URL.Path == "/api/v1/models" && hold.CompareAndSwap(true, false):
			fetching <- struct{}{}
			<-answer
		}
		catalogRoutes.ServeHTTP(w, r)
	})
	g.refreshAndWait(t, 1)

	want := func(code int, method, path, body string) func() {
		return func() {
			if w := g.admin(method, path, body); w.Code != code {
				t.Errorf("%s %s = %d %s, want %d", method, path, w.Code, w.Body, code)
			}
		}
	}
	hold.Store(true)
	g.upstream.prompt.Store("0.0000031")
	g.clock.Advance(time.Minute)
	want(http.StatusAccepted, "POST", "/-/catalog/refresh", "")()
	<-fetching
	g.clock.Advance(time.Minute)
	for _, step := range []struct {
		name string
		do   func()
	}{
		{"a chat request", func() {
			req := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"`+catalogTestModel+`","messages":[{"role":"user","content":"hi"}]}`))
			w := httptest.NewRecorder()
			g.srv.httpServer.Handler.ServeHTTP(w, req)
			if w.Code != http.StatusOK {
				t.Errorf("chat = %d %s", w.Code, w.Body)
			}
		}},
		{"a model list request", want(http.StatusOK, "GET", "/v1/models", "")},
		{"a rebuild of the model database", g.srv.RefreshModelDB},
		{"a config reload", func() {
			if err := g.srv.handlers.ReloadRouting(g.srv.cfg, g.srv.registry); err != nil {
				t.Error(err)
			}
		}},
		{"an admin refresh of the price list", want(http.StatusOK, "POST", "/-/modeldb/refresh",
			`{"acme-listed":{"litellm_provider":"openai","mode":"chat","input_cost_per_token":0.000001,"output_cost_per_token":0.000002}}`)},
		{"another admin refresh of the catalog", want(http.StatusAccepted, "POST", "/-/catalog/refresh", "")},
	} {
		done := make(chan struct{})
		go func() { defer close(done); step.do() }()
		select {
		case <-done:
		case <-time.After(10 * time.Second):
			t.Fatalf("%s waits for the running fetch", step.name)
		}
	}

	letGo()
	for deadline := time.Now().Add(10 * time.Second); ; time.Sleep(5 * time.Millisecond) {
		if m, ok := g.srv.handlers.ModelDB().Get("openrouter/" + catalogTestModel); ok && m.Pricing.InputPerToken == 3.1e-6 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("the prices of the held refresh never arrived")
		}
	}
}
