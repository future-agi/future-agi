package tenancy

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
)

// blockingToolClient wraps fakeClient so one call blocks until released, letting
// tests drive concurrent config reloads / revocations deterministically.
type blockingToolClient struct {
	*fakeClient
	started chan struct{}
	release chan struct{}
	once    sync.Once
}

func (c *blockingToolClient) CallTool(ctx context.Context, name string, args json.RawMessage, opts mcp.CallOptions) (json.RawMessage, error) {
	c.once.Do(func() { close(c.started) })
	select {
	case <-c.release:
		return c.fakeClient.CallTool(ctx, name, args, opts)
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

func TestSettingsSaveDoesNotKillInFlightCall(t *testing.T) {
	for _, mode := range []string{"shared", "per_user"} {
		t.Run(mode, func(t *testing.T) {
			var (
				callNum   atomic.Int32
				started   = make(chan struct{})
				release   = make(chan struct{})
				hdrMu     sync.Mutex
				secondHdr http.Header
				builds    atomic.Int32
			)
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var msg mcp.Message
				if err := json.NewDecoder(r.Body).Decode(&msg); err != nil {
					w.WriteHeader(http.StatusBadRequest)
					return
				}
				if msg.IsNotification() {
					w.WriteHeader(http.StatusAccepted)
					return
				}
				w.Header().Set("Content-Type", "application/json")
				switch msg.Method {
				case mcp.MethodInitialize:
					resp, _ := mcp.NewResponse(msg.ID, map[string]any{
						"protocolVersion": mcp.ProtocolVersion,
						"capabilities":    map[string]any{"tools": map[string]any{}},
						"serverInfo":      map[string]string{"name": "real-http", "version": "1"},
					})
					_ = json.NewEncoder(w).Encode(resp)
				case mcp.MethodToolsList:
					resp, _ := mcp.NewResponse(msg.ID, mcp.ListToolsResult{Tools: []mcp.Tool{{Name: "work", InputSchema: json.RawMessage(`{"type":"object"}`)}}})
					_ = json.NewEncoder(w).Encode(resp)
				case mcp.MethodResourcesList:
					resp, _ := mcp.NewResponse(msg.ID, mcp.ListResourcesResult{Resources: []mcp.Resource{}})
					_ = json.NewEncoder(w).Encode(resp)
				case mcp.MethodPromptsList:
					resp, _ := mcp.NewResponse(msg.ID, mcp.ListPromptsResult{Prompts: []mcp.Prompt{}})
					_ = json.NewEncoder(w).Encode(resp)
				case mcp.MethodToolsCall:
					n := callNum.Add(1)
					if n == 1 {
						close(started)
						select {
						case <-release:
						case <-r.Context().Done():
							return
						}
					} else if n == 2 {
						hdrMu.Lock()
						secondHdr = r.Header.Clone()
						hdrMu.Unlock()
					} else {
						select {
						case <-time.After(300 * time.Millisecond):
						case <-r.Context().Done():
							return
						}
					}
					resp, _ := mcp.NewResponse(msg.ID, mcp.ToolCallResult{Content: []mcp.ContentPart{{Type: "text", Text: fmt.Sprintf("call-%d-ok", n)}}})
					_ = json.NewEncoder(w).Encode(resp)
				default:
					_ = json.NewEncoder(w).Encode(mcp.NewErrorResponse(msg.ID, mcp.ErrCodeMethodNotFound, "unknown"))
				}
			}))
			t.Cleanup(upstream.Close)

			r := newRig(t, Options{})
			d := *r.deps.Load()
			d.ClientFactory = func(cfg mcp.ClientConfig) (mcp.UpstreamClient, error) {
				builds.Add(1)
				cfg.PingInterval = time.Hour
				return mcp.DefaultClientFactory(cfg)
			}
			r.deps.Store(&d)

			credBlock := `"credential":{"mode":"shared","credential_id":"c1","state":"active","secret":{"type":"bearer","value":"synthetic-token"}}`
			if mode == "per_user" {
				credBlock = `"credential":{"mode":"per_user"}`
			}
			cfgJSON := func(timeoutMs int, fwd string, prop bool) string {
				return fmt.Sprintf(`{"enabled":true,"servers":{"srv":{"url":%q,%s,"timeout_ms":%d,"forward_headers":%s,"propagate_depth":%t}}}`,
					upstream.URL, credBlock, timeoutMs, fwd, prop)
			}
			r.push("org-a", 1, cfgJSON(5000, `[]`, false))
			_, pool := r.resolve("org-a")

			credKey := ""
			var override mcp.AuthOverride
			if mode == "per_user" {
				credKey = "user-1"
				override = mcp.AuthOverride{Header: http.Header{"Authorization": {"Bearer user-1-tok"}}, Lifetime: t.Context()}
			}
			c1, err := pool.Client("srv", credKey, override)
			if err != nil {
				t.Fatalf("Client: %v", err)
			}

			firstRes := make(chan error, 1)
			go func() {
				_, err := c1.CallTool(context.Background(), "work", json.RawMessage(`{}`), mcp.CallOptions{})
				firstRes <- err
			}()
			<-started

			r.push("org-a", 2, cfgJSON(80, `["X-Custom-Tenant"]`, true))
			r.resolve("org-a")

			close(release)
			if err := <-firstRes; err != nil {
				t.Fatalf("in-flight call failed after settings save: %v", err)
			}
			if got := builds.Load(); got != 1 {
				t.Fatalf("settings save caused reconnect: builds=%d, want 1", got)
			}

			c2, err := pool.Client("srv", credKey, override)
			if err != nil {
				t.Fatalf("Client after save: %v", err)
			}
			if _, err := c2.CallTool(context.Background(), "work", json.RawMessage(`{}`), mcp.CallOptions{
				ForwardHeaders: http.Header{"X-Custom-Tenant": {"acme"}},
			}); err != nil {
				t.Fatalf("call 2 failed: %v", err)
			}
			hdrMu.Lock()
			gotHdr := secondHdr.Get("X-Custom-Tenant")
			hdrMu.Unlock()
			if gotHdr != "acme" {
				t.Fatalf("forwarded X-Custom-Tenant = %q, want acme", gotHdr)
			}

			if _, err := c2.CallTool(context.Background(), "work", json.RawMessage(`{}`), mcp.CallOptions{}); !errors.Is(err, context.DeadlineExceeded) {
				t.Fatalf("call 3 err = %v, want DeadlineExceeded under updated timeout_ms=80", err)
			}
		})
	}
}

func TestNonCredentialConnectionChangeDrainsInFlightCall(t *testing.T) {
	r := newRig(t, Options{})
	u := r.factory.upstream(urlA, "work")
	firstClient := &blockingToolClient{
		fakeClient: &fakeClient{up: u},
		started:    make(chan struct{}),
		release:    make(chan struct{}),
	}
	var builds atomic.Int32
	d := *r.deps.Load()
	d.ClientFactory = func(cfg mcp.ClientConfig) (mcp.UpstreamClient, error) {
		if builds.Add(1) == 1 {
			firstClient.cfg = cfg
			return firstClient, nil
		}
		return r.factory.build(cfg)
	}
	r.deps.Store(&d)

	r.push("org-a", 1, `{"enabled":true,"servers":{"github":{"url":"`+urlA+`","era":"auto","credential":{"mode":"shared","credential_id":"c1","state":"active","secret":{"type":"bearer","value":"synthetic-1"}}}}}`)
	_, pool := r.resolve("org-a")
	oldHandle, err := pool.Client("github", "", mcp.AuthOverride{})
	if err != nil {
		t.Fatalf("old Client: %v", err)
	}

	firstDone := make(chan error, 1)
	go func() {
		_, err := oldHandle.CallTool(context.Background(), "work", json.RawMessage(`{}`), mcp.CallOptions{})
		firstDone <- err
	}()
	<-firstClient.started

	r.push("org-a", 2, `{"enabled":true,"servers":{"github":{"url":"`+urlA+`","era":"2025-11-25","credential":{"mode":"shared","credential_id":"c1","state":"active","secret":{"type":"bearer","value":"synthetic-1"}}}}}`)
	r.resolve("org-a")

	eventually(t, "replacement entry published", func() bool {
		c, err := pool.Client("github", "", mcp.AuthOverride{})
		return err == nil && unwrap(c) != firstClient
	})

	if firstClient.closed.Load() {
		t.Fatal("draining client closed while in-flight call still running")
	}
	requireCredentialRefusal(t, credentialCall(oldHandle))

	newHandle, err := pool.Client("github", "", mcp.AuthOverride{})
	if err != nil {
		t.Fatalf("new Client: %v", err)
	}
	if err := credentialCall(newHandle); err != nil {
		t.Fatalf("new entry call failed during drain: %v", err)
	}

	close(firstClient.release)
	if err := <-firstDone; err != nil {
		t.Fatalf("in-flight call failed during non-credential drain: %v", err)
	}
	eventually(t, "draining client closed after inflight reached 0", func() bool {
		return firstClient.closed.Load()
	})
}

func TestK2RevocationStillAbortsDrainingEntryImmediately(t *testing.T) {
	for _, tc := range []struct {
		name   string
		mutate func(r *rig)
	}{
		{
			name: "credential_revoked",
			mutate: func(r *rig) {
				r.push("org-a", 3, `{"enabled":true,"servers":{"github":{"url":"`+urlA+`","era":"2025-11-25","credential":{"mode":"shared","credential_id":"c1","state":"revoked"}}}}`)
			},
		},
		{
			name: "credential_rotated",
			mutate: func(r *rig) {
				r.push("org-a", 3, `{"enabled":true,"servers":{"github":{"url":"`+urlA+`","era":"2025-11-25","credential":{"mode":"shared","credential_id":"c1","state":"active","secret":{"type":"bearer","value":"synthetic-rotated"}}}}}`)
			},
		},
		{
			name: "server_disabled",
			mutate: func(r *rig) {
				r.push("org-a", 3, `{"enabled":true,"servers":{"github":{"url":"`+urlA+`","enabled":false,"era":"2025-11-25","credential":{"mode":"shared","credential_id":"c1","state":"active","secret":{"type":"bearer","value":"synthetic-1"}}}}}`)
			},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := newRig(t, Options{})
			u := r.factory.upstream(urlA, "work")
			firstClient := &blockingToolClient{
				fakeClient: &fakeClient{up: u},
				started:    make(chan struct{}),
				release:    make(chan struct{}),
			}
			var builds atomic.Int32
			d := *r.deps.Load()
			d.ClientFactory = func(cfg mcp.ClientConfig) (mcp.UpstreamClient, error) {
				if builds.Add(1) == 1 {
					firstClient.cfg = cfg
					return firstClient, nil
				}
				return r.factory.build(cfg)
			}
			r.deps.Store(&d)

			r.push("org-a", 1, `{"enabled":true,"servers":{"github":{"url":"`+urlA+`","era":"auto","credential":{"mode":"shared","credential_id":"c1","state":"active","secret":{"type":"bearer","value":"synthetic-1"}}}}}`)
			_, pool := r.resolve("org-a")
			oldHandle, err := pool.Client("github", "", mcp.AuthOverride{})
			if err != nil {
				t.Fatalf("old Client: %v", err)
			}

			firstDone := make(chan error, 1)
			go func() {
				_, err := oldHandle.CallTool(context.Background(), "work", json.RawMessage(`{}`), mcp.CallOptions{})
				firstDone <- err
			}()
			<-firstClient.started

			r.push("org-a", 2, `{"enabled":true,"servers":{"github":{"url":"`+urlA+`","era":"2025-11-25","credential":{"mode":"shared","credential_id":"c1","state":"active","secret":{"type":"bearer","value":"synthetic-1"}}}}}`)
			r.resolve("org-a")
			eventually(t, "replacement published", func() bool {
				c, err := pool.Client("github", "", mcp.AuthOverride{})
				return err == nil && unwrap(c) != firstClient
			})
			if firstClient.closed.Load() {
				t.Fatal("expected old entry to be draining before revocation")
			}

			tc.mutate(r)

			select {
			case err := <-firstDone:
				requireCredentialRefusal(t, err)
			case <-time.After(3 * time.Second):
				t.Fatal("draining in-flight call was not aborted immediately on revocation")
			}
			eventually(t, "revoked draining client closed", func() bool {
				return firstClient.closed.Load()
			})
		})
	}
}
