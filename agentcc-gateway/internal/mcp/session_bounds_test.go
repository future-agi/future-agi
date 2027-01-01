package mcp

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"
	"time"
)

// Redis expires a session's record, but only the reaper removes the copy that
// this process keeps of it.
func TestRedisSessionManagerDropsIdleSessionsOfThisProcess(t *testing.T) {
	sm := NewRedisSessionManager(nil, "", 50*time.Millisecond)
	defer sm.Close()
	const opened = 20
	for i := range opened {
		b := sessionBinding{Kind: PrincipalKey, KeyID: "key-" + strconv.Itoa(i), OrgID: "org"}
		if _, err := sm.create(context.Background(), sm.mem, b, "2025-06-18", Implementation{Name: "c"}, ClientCapabilities{}, nil); err != nil {
			t.Fatal(err)
		}
	}
	held := func() (n int) {
		sm.sessions.Range(func(_, _ any) bool { n++; return true })
		return n
	}
	if n := held(); n != opened {
		t.Fatalf("%d sessions held after opening %d", n, opened)
	}
	for deadline := time.Now().Add(10 * time.Second); held() > 0; time.Sleep(20 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatalf("%d idle sessions are still in memory long after their ttl", held())
		}
	}
}

// GET on the MCP endpoint is held to the limits of /mcp/sse: per key, over all
// of its sessions, and per organization. A closed stream gives its place back.
func TestSessionStreamsAreLimitedPerKey(t *testing.T) {
	s := newSessionServer(t)
	h := newSessionHarness(t, s)
	one, _ := h.initialize("/mcp", "a", "2025-06-18")
	two, _ := h.initialize("/mcp", "a", "2025-06-18")
	other, _ := h.initialize("/mcp", "other-key", "2025-06-18")

	var streams []*testStream
	for i := range maxLegacySSESessionsPerKey {
		id := one
		if i%2 == 1 {
			id = two
		}
		streams = append(streams, h.openStream("/mcp", "a", id, ""))
	}
	refused := func() (int, string) {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		req, _ := http.NewRequestWithContext(ctx, http.MethodGet, h.ts.URL+"/mcp", nil)
		req.Header.Set("Accept", "text/event-stream")
		req.Header.Set("X-Test-Principal", "a")
		req.Header.Set("MCP-Session-Id", one)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		if resp.StatusCode == http.StatusOK {
			return resp.StatusCode, ""
		}
		body, _ := io.ReadAll(resp.Body)
		return resp.StatusCode, string(body)
	}
	if code, body := refused(); code != http.StatusTooManyRequests || !strings.Contains(body, "sse_session_limit_exceeded") {
		t.Fatalf("stream %d of one key: %d %s, want 429 sse_session_limit_exceeded", maxLegacySSESessionsPerKey+1, code, body)
	}
	h.openStream("/mcp", "other-key", other, "") // another key of the organization is served

	streams[0].close()
	for deadline := time.Now().Add(5 * time.Second); ; time.Sleep(10 * time.Millisecond) {
		if code, _ := refused(); code == http.StatusOK {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("a closed stream did not give its place back")
		}
	}
}

func TestSessionStreamsAreLimitedPerOrganization(t *testing.T) {
	s := newSessionServer(t)
	admit := func(org, key string) (func(), string) {
		r := httptest.NewRequest(http.MethodGet, "/mcp", nil)
		return s.admitStream(withPrincipal(r, Principal{Kind: PrincipalKey, KeyID: key, OrgID: org}), "session")
	}
	var releases []func()
	for i := range maxLegacySSESessionsPerOrg {
		release, refusal := admit("org-1", "key-"+strconv.Itoa(i/8))
		if refusal != "" {
			t.Fatalf("stream %d: %s", i+1, refusal)
		}
		releases = append(releases, release)
	}
	if _, refusal := admit("org-1", "key-new"); refusal == "" {
		t.Errorf("stream %d of one organization was admitted", maxLegacySSESessionsPerOrg+1)
	}
	release, refusal := admit("org-2", "key-of-org-2")
	if refusal != "" {
		t.Errorf("another organization was refused: %s", refusal)
	} else {
		release()
	}
	for _, release := range releases {
		release()
	}
	if len(s.streamsByKey) != 0 || len(s.streamsByOrg) != 0 {
		t.Errorf("counts left after every stream closed: %v %v", s.streamsByKey, s.streamsByOrg)
	}
}
