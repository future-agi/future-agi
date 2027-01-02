package mcp

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
)

type legacySSEHarness struct {
	t  *testing.T
	s  *Server
	ts *httptest.Server
}

func newLegacySSEHarness(t *testing.T) *legacySSEHarness {
	t.Helper()
	s := newTestServer(t)
	t.Cleanup(s.Close)
	h := &legacySSEHarness{t: t, s: s}
	h.ts = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if keyID := r.Header.Get("X-Test-Key"); keyID != "" || r.Header.Get("X-Test-Org") != "" {
			r = withPrincipal(r, Principal{
				Kind:  PrincipalKey,
				KeyID: keyID,
				OrgID: r.Header.Get("X-Test-Org"),
			})
		}
		switch {
		case r.Method == http.MethodGet && strings.HasSuffix(r.URL.Path, "/sse"):
			s.HandleLegacySSE(w, r)
		case r.Method == http.MethodPost && strings.HasSuffix(r.URL.Path, "/messages"):
			s.HandleLegacyMessages(w, r)
		default:
			http.NotFound(w, r)
		}
	}))
	t.Cleanup(h.ts.Close)
	return h
}

type legacySSEClient struct {
	endpoint string
	resp     *http.Response
	cancel   context.CancelFunc
	messages chan string
	done     chan struct{}
}

func (c *legacySSEClient) close() {
	c.cancel()
	c.resp.Body.Close()
	<-c.done
}

func (h *legacySSEHarness) openSSE(keyID, orgID string, extraHeaders ...string) (*legacySSEClient, *http.Response, string) {
	h.t.Helper()
	c, resp, body, err := h.tryOpenSSE(keyID, orgID, extraHeaders...)
	if err != nil {
		h.t.Fatal(err)
	}
	return c, resp, body
}

func (h *legacySSEHarness) tryOpenSSE(keyID, orgID string, extraHeaders ...string) (*legacySSEClient, *http.Response, string, error) {
	ctx, cancel := context.WithCancel(context.Background())
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, h.ts.URL+"/mcp/sse", nil)
	if err != nil {
		cancel()
		return nil, nil, "", err
	}
	req.Header.Set("Accept", "text/event-stream")
	if keyID != "" {
		req.Header.Set("X-Test-Key", keyID)
	}
	if orgID != "" {
		req.Header.Set("X-Test-Org", orgID)
	}
	for i := 0; i+1 < len(extraHeaders); i += 2 {
		req.Header.Set(extraHeaders[i], extraHeaders[i+1])
	}
	resp, err := h.ts.Client().Do(req)
	if err != nil {
		cancel()
		return nil, nil, "", fmt.Errorf("GET /mcp/sse: %w", err)
	}
	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		cancel()
		return nil, resp, string(body), nil
	}

	c := &legacySSEClient{
		resp:     resp,
		cancel:   cancel,
		messages: make(chan string, 32),
		done:     make(chan struct{}),
	}
	endpointCh := make(chan string, 1)
	go func() {
		defer close(c.done)
		defer close(c.messages)
		sc := bufio.NewScanner(resp.Body)
		var evName, evData string
		for sc.Scan() {
			line := sc.Text()
			switch {
			case line == "":
				if evName == "endpoint" && evData != "" {
					select {
					case endpointCh <- evData:
					default:
					}
				} else if evName == "message" && evData != "" {
					c.messages <- evData
				}
				evName, evData = "", ""
			case strings.HasPrefix(line, "event: "):
				evName = strings.TrimPrefix(line, "event: ")
			case strings.HasPrefix(line, "data: "):
				evData += strings.TrimPrefix(line, "data: ")
			}
		}
	}()

	select {
	case ep := <-endpointCh:
		c.endpoint = ep
	case <-time.After(5 * time.Second):
		c.close()
		return nil, nil, "", fmt.Errorf("timed out waiting for endpoint event")
	}
	return c, resp, "", nil
}

func (h *legacySSEHarness) postMessage(ctx context.Context, endpoint, keyID, orgID string, body []byte, extraHeaders ...string) (int, http.Header, string) {
	h.t.Helper()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, h.ts.URL+endpoint, bytes.NewReader(body))
	if err != nil {
		h.t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	if keyID != "" {
		req.Header.Set("X-Test-Key", keyID)
	}
	if orgID != "" {
		req.Header.Set("X-Test-Org", orgID)
	}
	for i := 0; i+1 < len(extraHeaders); i += 2 {
		req.Header.Set(extraHeaders[i], extraHeaders[i+1])
	}
	resp, err := h.ts.Client().Do(req)
	if err != nil {
		h.t.Fatalf("POST %s: %v", endpoint, err)
	}
	defer resp.Body.Close()
	data, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, resp.Header, string(data)
}

func waitLegacySSECount(t *testing.T, s *Server, want int) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for {
		s.sseMu.RLock()
		n := len(s.legacySSE)
		s.sseMu.RUnlock()
		if n == want {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("legacySSE count = %d, want %d", n, want)
		}
		time.Sleep(5 * time.Millisecond)
	}
}

func TestLegacySSEOriginRejectedWith403(t *testing.T) {
	h := newLegacySSEHarness(t)

	_, resp, body := h.openSSE("key-1", "org-1", "Origin", "https://evil.example")
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("GET /mcp/sse bad Origin = %d %s, want 403", resp.StatusCode, body)
	}
	if !strings.Contains(body, "origin_not_allowed") {
		t.Fatalf("GET /mcp/sse bad Origin body = %s, want origin_not_allowed", body)
	}

	c, _, _ := h.openSSE("key-1", "org-1")
	defer c.close()

	status, _, msgBody := h.postMessage(context.Background(), c.endpoint, "key-1", "org-1",
		rpc(MethodInitialize, map[string]any{
			"protocolVersion": "2024-11-05",
			"capabilities":    map[string]any{},
			"clientInfo":      map[string]any{"name": "legacy-test", "version": "1"},
		}),
		"Origin", "https://evil.example",
	)
	if status != http.StatusForbidden {
		t.Fatalf("POST /mcp/messages bad Origin = %d %s, want 403", status, msgBody)
	}
	if !strings.Contains(msgBody, "origin_not_allowed") {
		t.Fatalf("POST /mcp/messages bad Origin body = %s, want origin_not_allowed", msgBody)
	}
}

func TestLegacySSEPerKeyAndPerOrgCapsAndCleanDecrement(t *testing.T) {
	h := newLegacySSEHarness(t)

	// Per-key cap: open maxLegacySSESessionsPerKey (16) streams for key-1 in org-1.
	key1Streams := make([]*legacySSEClient, 0, maxLegacySSESessionsPerKey)
	for i := 0; i < maxLegacySSESessionsPerKey; i++ {
		c, _, body := h.openSSE("key-1", "org-1")
		if c == nil {
			t.Fatalf("stream %d for key-1 failed: %s", i, body)
		}
		key1Streams = append(key1Streams, c)
	}
	defer func() {
		for _, c := range key1Streams {
			if c != nil {
				c.close()
			}
		}
	}()

	// 17th stream for the same key is rejected with 429 JSON.
	cOverKey, respOverKey, bodyOverKey := h.openSSE("key-1", "org-1")
	if cOverKey != nil {
		cOverKey.close()
		t.Fatal("expected 17th stream for key-1 to be rejected")
	}
	if respOverKey.StatusCode != http.StatusTooManyRequests {
		t.Fatalf("per-key cap status = %d %s, want 429", respOverKey.StatusCode, bodyOverKey)
	}
	if !strings.HasPrefix(respOverKey.Header.Get("Content-Type"), "application/json") {
		t.Fatalf("per-key cap Content-Type = %q, want application/json", respOverKey.Header.Get("Content-Type"))
	}
	var errResp map[string]any
	if err := json.Unmarshal([]byte(bodyOverKey), &errResp); err != nil || !strings.Contains(bodyOverKey, "sse_session_limit_exceeded") {
		t.Fatalf("per-key cap JSON body = %s (err=%v), want sse_session_limit_exceeded", bodyOverKey, err)
	}

	// Disconnect one stream for key-1 and verify the count decrements cleanly so key-1 can reconnect.
	key1Streams[0].close()
	key1Streams[0] = nil
	waitLegacySSECount(t, h.s, maxLegacySSESessionsPerKey-1)

	reopened, _, bodyReopen := h.openSSE("key-1", "org-1")
	if reopened == nil {
		t.Fatalf("key-1 could not reopen after disconnect: %s", bodyReopen)
	}
	key1Streams[0] = reopened
	waitLegacySSECount(t, h.s, maxLegacySSESessionsPerKey)

	// Per-org cap: fill remaining slots in org-1 across keys 2..4 to reach maxLegacySSESessionsPerOrg (64).
	org1Extra := make([]*legacySSEClient, 0, maxLegacySSESessionsPerOrg-maxLegacySSESessionsPerKey)
	defer func() {
		for _, c := range org1Extra {
			if c != nil {
				c.close()
			}
		}
	}()
	for k := 2; k <= 4; k++ {
		keyID := fmt.Sprintf("key-%d", k)
		for i := 0; i < maxLegacySSESessionsPerKey; i++ {
			c, _, body := h.openSSE(keyID, "org-1")
			if c == nil {
				t.Fatalf("stream %d for %s/org-1 failed: %s", i, keyID, body)
			}
			org1Extra = append(org1Extra, c)
		}
	}
	waitLegacySSECount(t, h.s, maxLegacySSESessionsPerOrg)

	// A 5th key in org-1 hits the per-org 64 cap with 429 JSON.
	cOverOrg, respOverOrg, bodyOverOrg := h.openSSE("key-5", "org-1")
	if cOverOrg != nil {
		cOverOrg.close()
		t.Fatal("expected 65th stream for org-1 to be rejected")
	}
	if respOverOrg.StatusCode != http.StatusTooManyRequests {
		t.Fatalf("per-org cap status = %d %s, want 429", respOverOrg.StatusCode, bodyOverOrg)
	}
	if !strings.Contains(bodyOverOrg, "sse_session_limit_exceeded") {
		t.Fatalf("per-org cap body = %s, want sse_session_limit_exceeded", bodyOverOrg)
	}

	// Another org is unaffected by org-1 hitting its cap.
	org2Client, _, bodyOrg2 := h.openSSE("key-other", "org-2")
	if org2Client == nil {
		t.Fatalf("org-2 stream blocked by org-1 cap: %s", bodyOrg2)
	}
	defer org2Client.close()

	// Closing one stream in org-1 frees a slot for key-5 in org-1.
	org1Extra[0].close()
	org1Extra[0] = nil
	waitLegacySSECount(t, h.s, maxLegacySSESessionsPerOrg) // 63 in org-1 + 1 in org-2

	org1Recovered, _, bodyRec := h.openSSE("key-5", "org-1")
	if org1Recovered == nil {
		t.Fatalf("key-5 in org-1 could not connect after disconnect: %s", bodyRec)
	}
	org1Extra[0] = org1Recovered
}

func TestLegacyMessagesHonorsRequestDeadlineWhenSSEClientStalls(t *testing.T) {
	h := newLegacySSEHarness(t)

	owner := Principal{Kind: PrincipalKey, KeyID: "stalled-key", OrgID: "stalled-org"}
	sess := &legacySSESession{
		owner: owner,
		ch:    make(chan []byte, 1),
		done:  make(chan struct{}),
	}
	// Fill the session channel so the next send blocks unless r.Context().Done() fires.
	sess.ch <- []byte(`{"jsonrpc":"2.0","id":0,"result":{}}`)

	h.s.sseMu.Lock()
	h.s.legacySSE["stalled-session"] = sess
	h.s.sseMu.Unlock()
	t.Cleanup(func() {
		h.s.sseMu.Lock()
		h.s.removeLegacySSESessionLocked("stalled-session", sess)
		h.s.sseMu.Unlock()
	})

	req := httptest.NewRequest(http.MethodPost, "/mcp/messages?session_id=stalled-session", bytes.NewReader(rpc(MethodPing, nil)))
	req.Header.Set("Content-Type", "application/json")
	req = withPrincipal(req, owner)
	ctx, cancel := context.WithTimeout(req.Context(), 80*time.Millisecond)
	defer cancel()
	req = req.WithContext(ctx)

	rec := httptest.NewRecorder()
	start := time.Now()
	h.s.HandleLegacyMessages(rec, req)
	elapsed := time.Since(start)

	if elapsed > 2*time.Second {
		t.Fatalf("HandleLegacyMessages hung for %v past 80ms deadline", elapsed)
	}
	if rec.Code != http.StatusGatewayTimeout {
		t.Fatalf("HandleLegacyMessages stalled status = %d %s, want 504", rec.Code, rec.Body.String())
	}
}

func TestLegacySSEConcurrentConnectPostDisconnectRace(t *testing.T) {
	h := newLegacySSEHarness(t)

	const workers = 12
	var wg sync.WaitGroup
	wg.Add(workers)
	for i := 0; i < workers; i++ {
		go func(i int) {
			defer wg.Done()
			keyID := fmt.Sprintf("race-key-%d", i%4)
			orgID := fmt.Sprintf("race-org-%d", i%2)
			c, _, body, err := h.tryOpenSSE(keyID, orgID)
			if err != nil || c == nil {
				t.Errorf("worker %d openSSE failed: err=%v body=%s", i, err, body)
				return
			}
			// Send a ping while concurrently disconnecting shortly after.
			postDone := make(chan struct{})
			go func() {
				defer close(postDone)
				ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
				defer cancel()
				req, _ := http.NewRequestWithContext(ctx, http.MethodPost, h.ts.URL+c.endpoint, bytes.NewReader(rpc(MethodPing, nil)))
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("X-Test-Key", keyID)
				req.Header.Set("X-Test-Org", orgID)
				if resp, err := h.ts.Client().Do(req); err == nil {
					_, _ = io.Copy(io.Discard, resp.Body)
					resp.Body.Close()
				}
			}()
			c.close()
			<-postDone
		}(i)
	}
	wg.Wait()

	waitLegacySSECount(t, h.s, 0)
	h.s.sseMu.RLock()
	byKey := len(h.s.legacySSEByKey)
	byOrg := len(h.s.legacySSEByOrg)
	h.s.sseMu.RUnlock()
	if byKey != 0 || byOrg != 0 {
		t.Fatalf("leaked legacy SSE counters after disconnects: byKey=%d byOrg=%d", byKey, byOrg)
	}
}
