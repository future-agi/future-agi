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
	"github.com/futureagi/agentcc-gateway/internal/tenant"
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

type readyHookPolicy struct {
	onAdmit func(mcp.ClientAdmissionRequest) mcp.ClientAdmission
}

func (p *readyHookPolicy) AdmitClient(req mcp.ClientAdmissionRequest) mcp.ClientAdmission {
	if p.onAdmit != nil {
		return p.onAdmit(req)
	}
	return mcp.ClientAdmission{}
}

func TestK2RevocationDuringReadyTransitionNoWindow(t *testing.T) {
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
			var armed atomic.Bool
			var fired atomic.Bool
			var poolPtr atomic.Pointer[Pool]
			var oldEntryPtr atomic.Pointer[entry]

			d := *r.deps.Load()
			d.ClientFactory = func(cfg mcp.ClientConfig) (mcp.UpstreamClient, error) {
				if builds.Add(1) == 1 {
					firstClient.cfg = cfg
					return firstClient, nil
				}
				return r.factory.build(cfg)
			}
			d.ClientAdmission = &readyHookPolicy{
				onAdmit: func(req mcp.ClientAdmissionRequest) mcp.ClientAdmission {
					p := poolPtr.Load()
					oldE := oldEntryPtr.Load()
					if armed.Load() && p != nil && oldE != nil && p.current()["github"] != oldE && !req.Inventory && req.Bound != nil && fired.CompareAndSwap(false, true) {
						tc.mutate(r)
					}
					return mcp.ClientAdmission{}
				},
			}
			r.deps.Store(&d)

			r.push("org-a", 1, `{"enabled":true,"servers":{"github":{"url":"`+urlA+`","era":"auto","credential":{"mode":"shared","credential_id":"c1","state":"active","secret":{"type":"bearer","value":"synthetic-1"}}}}}`)
			_, tp := r.resolve("org-a")
			pool := tp.(*Pool)
			poolPtr.Store(pool)
			oldEntryPtr.Store(pool.current()["github"])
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

			armed.Store(true)
			r.push("org-a", 2, `{"enabled":true,"servers":{"github":{"url":"`+urlA+`","era":"2025-11-25","credential":{"mode":"shared","credential_id":"c1","state":"active","secret":{"type":"bearer","value":"synthetic-1"}}}}}`)
			r.resolve("org-a")

			eventually(t, "ready revocation hook fired", func() bool { return fired.Load() })

			select {
			case err := <-firstDone:
				requireCredentialRefusal(t, err)
			case <-time.After(2 * time.Second):
				close(firstClient.release)
				t.Fatal("draining entry escaped concurrent revocation in Pool.ready transition window")
			}
			eventually(t, "revoked old client closed", func() bool {
				return firstClient.closed.Load()
			})
		})
	}
}

func TestK2DrainingSweptEvenWhenSiblingHasConfigError(t *testing.T) {
	t.Run("revoked_behind_broken_sibling", func(t *testing.T) {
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
		_, tp := r.resolve("org-a")
		pool := tp.(*Pool)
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
			t.Fatal("expected old entry to be draining before sibling-error apply")
		}

		var cfgV3 tenant.OrgConfig
		if err := json.Unmarshal([]byte(`{"meta":{"version":3},"mcp":{"enabled":true,"servers":{"github":{"url":"`+urlA+`","era":"2025-11-25","credential":{"mode":"shared","credential_id":"c1","state":"revoked"}},"broken":{"url":"not-a-url"}}}}`), &cfgV3); err != nil {
			t.Fatalf("unmarshal v3: %v", err)
		}
		specs, errs := orgSpecsForRelease(&cfgV3, nil, false)
		if len(errs) == 0 {
			t.Fatal("expected fatal config error for broken sibling")
		}
		if err := pool.apply(specs, errs, &cfgV3, nil); err != nil {
			t.Fatalf("apply with LKG returned err: %v", err)
		}

		select {
		case err := <-firstDone:
			requireCredentialRefusal(t, err)
		case <-time.After(2 * time.Second):
			close(firstClient.release)
			t.Fatal("draining entry was not retired when Pool.apply saw a sibling config error")
		}
		eventually(t, "revoked draining client closed", func() bool {
			return firstClient.closed.Load()
		})
	})

	t.Run("active_draining_kept_behind_broken_sibling", func(t *testing.T) {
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
		_, tp := r.resolve("org-a")
		pool := tp.(*Pool)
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

		r.push("org-a", 3, `{"enabled":true,"servers":{"github":{"url":"`+urlA+`","era":"2025-11-25","credential":{"mode":"shared","credential_id":"c1","state":"active","secret":{"type":"bearer","value":"synthetic-1"}}},"broken":{"url":"not-a-url"}}}`)
		r.resolve("org-a")
		if firstClient.closed.Load() {
			t.Fatal("healthy draining entry was killed by unrelated sibling config error")
		}
		close(firstClient.release)
		if err := <-firstDone; err != nil {
			t.Fatalf("healthy draining call failed: %v", err)
		}
		eventually(t, "draining client closed after inflight reached 0", func() bool {
			return firstClient.closed.Load()
		})
	})
}

func TestCallSettingsEditPreservedOnMatchingPendingEntry(t *testing.T) {
	r := newRig(t, Options{InitialWait: 50 * time.Millisecond})
	var builds atomic.Int32
	pendingStarted := make(chan struct{})
	releasePending := make(chan struct{})
	var secondMCP *mcp.Client

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		var msg mcp.Message
		if err := json.NewDecoder(req.Body).Decode(&msg); err != nil {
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
				"serverInfo":      map[string]string{"name": "p21-http", "version": "1"},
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
		default:
			_ = json.NewEncoder(w).Encode(mcp.NewErrorResponse(msg.ID, mcp.ErrCodeMethodNotFound, "unknown"))
		}
	}))
	t.Cleanup(upstream.Close)

	d := *r.deps.Load()
	d.ClientFactory = func(cfg mcp.ClientConfig) (mcp.UpstreamClient, error) {
		cfg.PingInterval = time.Hour
		n := builds.Add(1)
		if n == 2 {
			close(pendingStarted)
			<-releasePending
		}
		c, err := mcp.DefaultClientFactory(cfg)
		if err == nil && n == 2 {
			if u, ok := c.(interface{ Unwrap() *mcp.Client }); ok {
				secondMCP = u.Unwrap()
			}
		}
		return c, err
	}
	r.deps.Store(&d)

	cfgJSON := func(era string, timeoutMs, ttlSec int, fwd string) string {
		return fmt.Sprintf(`{"enabled":true,"servers":{"srv":{"url":%q,"era":%q,"credential":{"mode":"shared","credential_id":"c1","state":"active","secret":{"type":"bearer","value":"synthetic-1"}},"timeout_ms":%d,"tools_cache_ttl_seconds":%d,"forward_headers":[%q]}}}`,
			upstream.URL, era, timeoutMs, ttlSec, fwd)
	}

	r.push("org-a", 1, cfgJSON("auto", 5000, 300, "X-V1"))
	_, pool := r.resolve("org-a")
	eventually(t, "v1 connected", func() bool {
		_, err := pool.Client("srv", "", mcp.AuthOverride{})
		return err == nil
	})

	// v2 changes era (new fingerprint) -> creates pending entry that blocks in factory.
	r.push("org-a", 2, cfgJSON("2025-11-25", 5000, 300, "X-V2"))
	r.resolve("org-a")
	<-pendingStarted

	// v3 keeps the same era/fingerprint as pending, but edits call settings & TTL.
	r.push("org-a", 3, cfgJSON("2025-11-25", 45000, 120, "X-Pending-Edit"))
	r.resolve("org-a")

	close(releasePending)
	eventually(t, "pending entry published with v3 call settings", func() bool {
		srv, ok := pool.Server("srv")
		return ok && srv.Era == "2025-11-25"
	})

	srv, ok := pool.Server("srv")
	if !ok || srv.TimeoutMs != 45000 || srv.ToolsCacheTTLSeconds != 120 {
		t.Fatalf("published server metadata = %+v, want TimeoutMs=45000 ToolsCacheTTLSeconds=120", srv)
	}
	if secondMCP == nil {
		t.Fatal("expected second *mcp.Client")
	}
	got := secondMCP.CallSettings()
	if got.Timeout != 45*time.Second || len(got.ForwardHeaders) != 1 || got.ForwardHeaders[0] != "X-Pending-Edit" {
		t.Fatalf("published pending client CallSettings = %+v, want Timeout=45s ForwardHeaders=[X-Pending-Edit]", got)
	}
}

func TestCallSettingsAndTTLSavedDuringListSyncedOnInstall(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		var msg mcp.Message
		if err := json.NewDecoder(req.Body).Decode(&msg); err != nil {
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
				"serverInfo":      map[string]string{"name": "p22-http", "version": "1"},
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
		default:
			_ = json.NewEncoder(w).Encode(mcp.NewErrorResponse(msg.ID, mcp.ErrCodeMethodNotFound, "unknown"))
		}
	}))
	t.Cleanup(upstream.Close)

	r := newRig(t, Options{InitialWait: 20 * time.Millisecond})
	listEntered := make(chan struct{})
	releaseList := make(chan struct{})
	var realClient *mcp.Client
	var wrapper *listBlockingClientWrapper

	d := *r.deps.Load()
	d.ClientFactory = func(cfg mcp.ClientConfig) (mcp.UpstreamClient, error) {
		cfg.PingInterval = time.Hour
		c, err := mcp.DefaultClientFactory(cfg)
		if err != nil {
			return nil, err
		}
		realClient = c.(interface{ Unwrap() *mcp.Client }).Unwrap()
		wrapper = &listBlockingClientWrapper{
			UpstreamClient: c,
			listEntered:    listEntered,
			releaseList:    releaseList,
		}
		return wrapper, nil
	}
	r.deps.Store(&d)

	cfgJSON := func(timeoutMs, ttlSec int, fwd string) string {
		return fmt.Sprintf(`{"enabled":true,"servers":{"srv":{"url":%q,"credential":{"mode":"shared","credential_id":"c1","state":"active","secret":{"type":"bearer","value":"synthetic-1"}},"timeout_ms":%d,"tools_cache_ttl_seconds":%d,"forward_headers":[%q]}}}`,
			upstream.URL, timeoutMs, ttlSec, fwd)
	}

	r.push("org-a", 1, cfgJSON(5000, 300, "X-Before-List"))
	_, pool := r.resolve("org-a")
	<-listEntered

	// Save new CallSettings + ToolsCacheTTL while entry.connect is blocked inside
	// e.list(c) (before e.client is installed at line 198).
	r.push("org-a", 2, cfgJSON(42000, 90, "X-During-List"))
	r.resolve("org-a")
	close(releaseList)

	eventually(t, "client installed after list", func() bool {
		_, err := pool.Client("srv", "", mcp.AuthOverride{})
		return err == nil
	})

	got := realClient.CallSettings()
	if got.Timeout != 42*time.Second || len(got.ForwardHeaders) != 1 || got.ForwardHeaders[0] != "X-During-List" {
		t.Fatalf("installed client CallSettings = %+v, want Timeout=42s ForwardHeaders=[X-During-List]", got)
	}
	if gotTTL := wrapper.getTTL(); gotTTL != 90*time.Second {
		t.Fatalf("installed client ToolsCacheTTL = %s, want 90s", gotTTL)
	}
}

type listBlockingClientWrapper struct {
	mcp.UpstreamClient
	listEntered chan struct{}
	releaseList chan struct{}
	listOnce    sync.Once
	ttlMu       sync.Mutex
	lastTTL     time.Duration
}

func (w *listBlockingClientWrapper) Upstream() mcp.UpstreamClient { return w.UpstreamClient }

func (w *listBlockingClientWrapper) ListTools(ctx context.Context) ([]json.RawMessage, error) {
	w.listOnce.Do(func() { close(w.listEntered) })
	select {
	case <-w.releaseList:
		return w.UpstreamClient.ListTools(ctx)
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

func (w *listBlockingClientWrapper) SetOnListsRead(fn func()) {
	if lc := listClockOf(w.UpstreamClient); lc != nil {
		lc.SetOnListsRead(fn)
	}
}

func (w *listBlockingClientWrapper) SetToolsCacheTTL(d time.Duration) {
	w.ttlMu.Lock()
	w.lastTTL = d
	w.ttlMu.Unlock()
	if lc := listClockOf(w.UpstreamClient); lc != nil {
		lc.SetToolsCacheTTL(d)
	}
}

func (w *listBlockingClientWrapper) getTTL() time.Duration {
	w.ttlMu.Lock()
	defer w.ttlMu.Unlock()
	return w.lastTTL
}

func TestDrainZeroInflightSetsDrainingBeforeUnlock(t *testing.T) {
	// When drain() observes inflight == 0, it must set e.draining = true BEFORE
	// releasing e.mu so a concurrent begin() either:
	//   (a) wins e.mu first -> increments inflight -> drain() waits & call completes cleanly, OR
	//   (b) loses e.mu -> sees e.draining == true -> refuses with superseded BEFORE calling upstream.
	// A call must NEVER be admitted to upstream and then cancelled mid-flight by drain's retire().
	for iter := 0; iter < 150; iter++ {
		r := newRig(t, Options{})
		u := r.factory.upstream(urlA, "work")
		c := &cancellableFakeClient{fakeClient: &fakeClient{up: u}}
		d := *r.deps.Load()
		d.ClientFactory = func(cfg mcp.ClientConfig) (mcp.UpstreamClient, error) {
			c.cfg = cfg
			return c, nil
		}
		r.deps.Store(&d)

		r.push("org-a", 1, `{"enabled":true,"servers":{"github":{"url":"`+urlA+`","credential":{"mode":"shared","credential_id":"c1","state":"active","secret":{"type":"bearer","value":"synthetic-1"}}}}}`)
		_, tp := r.resolve("org-a")
		pool := tp.(*Pool)
		e := pool.current()["github"]
		handle, err := pool.Client("github", "", mcp.AuthOverride{})
		if err != nil {
			t.Fatalf("iter %d Client: %v", iter, err)
		}

		start := make(chan struct{})
		callDone := make(chan error, 1)
		drainDone := make(chan struct{})
		go func() {
			<-start
			e.drain()
			close(drainDone)
		}()
		go func() {
			<-start
			_, err := handle.CallTool(context.Background(), "work", json.RawMessage(`{}`), mcp.CallOptions{})
			callDone <- err
		}()
		close(start)

		callErr := <-callDone
		<-drainDone
		if c.cancelledMidFlight.Load() {
			t.Fatalf("iter %d: call was admitted in drain() inflight==0 unlock gap and cancelled mid-flight (err=%v)", iter, callErr)
		}
		if callErr != nil {
			requireCredentialRefusal(t, callErr)
		}
	}
}

type cancellableFakeClient struct {
	*fakeClient
	cancelledMidFlight atomic.Bool
}

func (c *cancellableFakeClient) CallTool(ctx context.Context, name string, args json.RawMessage, opts mcp.CallOptions) (json.RawMessage, error) {
	select {
	case <-ctx.Done():
		c.cancelledMidFlight.Store(true)
		return nil, ctx.Err()
	case <-time.After(2 * time.Millisecond):
		if ctx.Err() != nil {
			c.cancelledMidFlight.Store(true)
			return nil, ctx.Err()
		}
		return c.fakeClient.CallTool(ctx, name, args, opts)
	}
}

func TestPoolReadyReChecksPublishedEntryAgainstStoreRevocation(t *testing.T) {
	t.Run("revoked_missed_by_invalidate_on_entries_pending_race", func(t *testing.T) {
		r := newRig(t, Options{})
		u := r.factory.upstream(urlA, "work")
		r.push("org-a", 1, `{"enabled":true,"servers":{"github":{"url":"`+urlA+`","era":"auto","credential":{"mode":"shared","credential_id":"c1","state":"active","secret":{"type":"bearer","value":"synthetic-1"}}}}}`)
		_, tp := r.resolve("org-a")
		pool := tp.(*Pool)
		old := pool.current()["github"]
		if old == nil {
			t.Fatal("expected initial github entry")
		}

		// Build a ready replacement entry e with a live client, matching old's
		// credential but a new era fingerprint.
		sp2 := old.spec()
		sp2.era = "2025-11-25"
		sp2.fp = sp2.fp + "-v2"
		e := newEntry(pool, sp2)
		newClient := &fakeClient{up: u}
		e.mu.Lock()
		e.client = newClient
		e.mu.Unlock()

		// Simulate the exact race where invalidateCredentials loaded p.current()
		// before p.entries.Store(&next) and read old.pending after old.setPending(nil):
		// push v3 (revoked) before old.pending is visible so invalidateCredentials
		// retires old without seeing e, then run Pool.ready(e).
		r.push("org-a", 3, `{"enabled":true,"servers":{"github":{"url":"`+urlA+`","era":"2025-11-25","credential":{"mode":"shared","credential_id":"c1","state":"revoked"}}}}`)
		old.setPending(e)
		pool.ready(e)

		if got := pool.current()["github"]; got == e {
			t.Fatal("revoked replacement entry e remained published in pool.entries after Pool.ready")
		}
		if !e.isRetired() {
			t.Fatal("revoked replacement entry e was not retired by Pool.ready")
		}
		eventually(t, "revoked replacement client closed", func() bool {
			return newClient.closed.Load()
		})
	})

	t.Run("admission_refused_during_ready_drain_retires_published_entry", func(t *testing.T) {
		r := newRig(t, Options{})
		u := r.factory.upstream(urlA, "work")
		var refuse atomic.Bool
		var armed atomic.Bool
		var poolPtr atomic.Pointer[Pool]
		var oldPtr atomic.Pointer[entry]
		d := *r.deps.Load()
		d.ClientAdmission = &readyHookPolicy{
			onAdmit: func(req mcp.ClientAdmissionRequest) mcp.ClientAdmission {
				if refuse.Load() {
					return mcp.ClientAdmission{Denial: mcp.CredentialUnavailable()}
				}
				// Flip admission to refusing right after old's first refusalFor
				// inside Pool.ready (so canDrain stays true and old.drain() runs),
				// then both old and e must be caught by the post-publish re-check.
				p := poolPtr.Load()
				oldE := oldPtr.Load()
				if armed.Load() && p != nil && oldE != nil && p.current()["github"] != oldE && !req.Inventory && req.Bound != nil {
					refuse.Store(true)
				}
				return mcp.ClientAdmission{}
			},
		}
		r.deps.Store(&d)

		r.push("org-a", 1, `{"enabled":true,"servers":{"github":{"url":"`+urlA+`","era":"auto","credential":{"mode":"shared","credential_id":"c1","state":"active","secret":{"type":"bearer","value":"synthetic-1"}}}}}`)
		_, tp := r.resolve("org-a")
		pool := tp.(*Pool)
		old := pool.current()["github"]
		poolPtr.Store(pool)
		oldPtr.Store(old)

		sp2 := old.spec()
		sp2.era = "2025-11-25"
		sp2.fp = sp2.fp + "-v2"
		e := newEntry(pool, sp2)
		newClient := &fakeClient{up: u}
		e.mu.Lock()
		e.client = newClient
		e.mu.Unlock()
		old.setPending(e)

		armed.Store(true)
		pool.ready(e)

		if got := pool.current()["github"]; got == e {
			t.Fatal("admission-refused replacement entry e remained published in pool.entries after Pool.ready")
		}
		if !e.isRetired() {
			t.Fatal("admission-refused replacement entry e was not retired by Pool.ready")
		}
		if !old.isRetired() {
			t.Fatal("admission-refused old entry was not retired by Pool.ready")
		}
		eventually(t, "admission-refused replacement client closed", func() bool {
			return newClient.closed.Load()
		})
	})
}
