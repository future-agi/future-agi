package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/admission"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Two organizations share a provider entry. One holds every slot and has more calls in
// line; the first slot that comes free goes to the other, though it asked last. It is
// so on each surface, and with a stream too, which gives its slot back when it ends.
func TestAFreeProviderSlotGoesToTheOrganizationWithTheFewest(t *testing.T) {
	const chat = `"messages":[{"role":"user","content":"hi"}]`
	for _, c := range []struct{ name, path, body string }{
		{"chat", "/v1/chat/completions", chat},
		{"chat stream", "/v1/chat/completions", chat + `,"stream":true`},
		{"messages", "/v1/messages", `"max_tokens":9,` + chat},
		{"embeddings", "/v1/embeddings", `"input":"hi"`},
	} {
		t.Run(c.name, func(t *testing.T) {
			reached := make(chan string, 16) // the user of each call the provider got
			answer := make(chan struct{})    // lets the provider answer one call
			endAll := sync.OnceFunc(func() { close(answer) })
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				body, _ := io.ReadAll(r.Body)
				var call struct {
					Model  string
					Stream bool
				}
				_ = json.Unmarshal(body, &call)
				if r.Method == http.MethodPost {
					reached <- call.Model
					<-answer
				}
				writeSlotAnswer(w, r.URL.Path, call.Model, call.Stream)
			}))
			t.Cleanup(upstream.Close)
			t.Cleanup(endAll)

			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			for _, org := range []string{"busy", "other"} {
				cfg.Auth.Keys = append(cfg.Auth.Keys, config.AuthKeyConfig{Name: org, Key: "sk-" + org, Owner: "t", KeyType: "internal",
					Metadata: map[string]string{"org_id": "org-" + org}})
			}
			off := false
			entry := "line-" + strings.ReplaceAll(c.name, " ", "-")
			pc := config.ProviderConfig{BaseURL: upstream.URL, APIKey: "operator-key", APIFormat: "openai", Models: []string{"m-busy", "m-other"}, AutoDiscover: &off}
			yamlInto(t, &pc, "local: false\nmax_concurrent: 2\nqueue_timeout: 20s\n")
			cfg.Providers[entry] = pc
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatal(err)
			}
			keys := auth.NewKeyStore(cfg.Auth)
			srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keys, true)), keys, nil, nil, nil, testModelDBPtr(), tenant.NewStore(), nil)
			releaseTestServer(t, srv)
			srv.ready.Store(true)

			state := func() admission.EntryState {
				for _, st := range admission.Snapshot() {
					if st.Entry == entry {
						return st
					}
				}
				t.Fatal("no state of the entry")
				return admission.EntryState{}
			}
			waitUntil := func(done func() bool) {
				t.Helper()
				for end := time.Now().Add(10 * time.Second); !done(); time.Sleep(time.Millisecond) {
					if time.Now().After(end) {
						t.Fatalf("not within 10s: %+v", state())
					}
				}
			}
			var calls sync.WaitGroup
			send := func(org string) {
				calls.Go(func() {
					r := httptest.NewRequest(http.MethodPost, c.path, strings.NewReader(`{"model":"m-`+org+`",`+c.body+`}`))
					r.Header.Set("Content-Type", "application/json")
					r.Header.Set("Authorization", "Bearer sk-"+org)
					w := httptest.NewRecorder()
					srv.httpServer.Handler.ServeHTTP(w, r)
					if w.Code != http.StatusOK {
						t.Errorf("%s: status %d: %s", org, w.Code, w.Body)
					}
				})
			}
			for i := range 4 {
				send("busy")
				waitUntil(func() bool { st := state(); return st.InFlight+int(st.Queued) == i+1 })
			}
			for range 2 {
				<-reached
			}
			send("other")
			waitUntil(func() bool { return state().Queued == 3 })

			answer <- struct{}{}
			select {
			case got := <-reached:
				if got != "m-other" {
					t.Errorf("the free slot went to a call of %q", got)
				}
			case <-time.After(10 * time.Second):
				t.Fatal("no waiting call got the slot")
			}
			endAll()
			calls.Wait()
			if st := state(); st.InFlight != 0 || st.Queued != 0 {
				t.Errorf("at the end %d slots taken and %d calls in line", st.InFlight, st.Queued)
			}
		})
	}
}
