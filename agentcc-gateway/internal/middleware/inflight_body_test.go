package middleware

import (
	"bufio"
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"math"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Most tests here want the refusal, not the wait before it.
func init() { bodyBudgetWait = 20 * time.Millisecond }

func withOrgIdentity(r *http.Request, orgID string) *http.Request {
	return r.WithContext(context.WithValue(r.Context(), keyIdentityContextKey{}, auth.Identity{OrgID: orgID}))
}

func TestMaxInFlightBodyBytesPerOrgIsolation(t *testing.T) {
	started := make(chan struct{})
	release := make(chan struct{})

	next := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Hold") == "1" {
			close(started)
			<-release
		}
		w.WriteHeader(http.StatusOK)
	})

	// Total 120 bytes, per-org share 60 bytes.
	h := MaxInFlightBodyBytes(120, 60, 0, 0, 0)(next)

	// Hold a 100-byte request for org-a.
	done := make(chan int, 1)
	go func() {
		req := withOrgIdentity(httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, 100))), "org-a")
		req.Header.Set("X-Hold", "1")
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		done <- rec.Code
	}()
	select {
	case <-started:
	case code := <-done:
		t.Fatalf("org-a alone, above its share = %d, want 200", code)
	}

	// A 50-byte request from org-a pushes the total to 150 > 120, and org-a is over its share -> 503.
	reqA2 := withOrgIdentity(httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, 50))), "org-a")
	recA2 := httptest.NewRecorder()
	h.ServeHTTP(recA2, reqA2)
	if recA2.Code != http.StatusServiceUnavailable {
		t.Fatalf("second org-a request status = %d, want 503", recA2.Code)
	}
	if recA2.Header().Get("Retry-After") != "1" {
		t.Fatalf("Retry-After = %q, want %q", recA2.Header().Get("Retry-After"), "1")
	}

	// Meanwhile, a 50-byte request from org-b stays within its share (50 <= 60) and total + 25% (150 <= 150) -> 200.
	reqB := withOrgIdentity(httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, 50))), "org-b")
	recB := httptest.NewRecorder()
	h.ServeHTTP(recB, reqB)
	if recB.Code != http.StatusOK {
		t.Fatalf("org-b request status = %d, want 200", recB.Code)
	}

	// Release held org-a request and verify org-a's budget is freed.
	close(release)
	if code := <-done; code != http.StatusOK {
		t.Fatalf("held org-a request status = %d, want 200", code)
	}

	reqA3 := withOrgIdentity(httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, 80))), "org-a")
	recA3 := httptest.NewRecorder()
	h.ServeHTTP(recA3, reqA3)
	if recA3.Code != http.StatusOK {
		t.Fatalf("org-a request after release status = %d, want 200", recA3.Code)
	}
}

func TestMaxInFlightBodyBytesTotalCap(t *testing.T) {
	started := make(chan struct{})
	release := make(chan struct{})

	next := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Hold") == "1" {
			close(started)
			<-release
		}
		w.WriteHeader(http.StatusOK)
	})

	// Total 120 bytes, per-org 100 bytes.
	h := MaxInFlightBodyBytes(120, 100, 0, 0, 0)(next)

	done := make(chan int, 1)
	go func() {
		req := withOrgIdentity(httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, 80))), "org-a")
		req.Header.Set("X-Hold", "1")
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		done <- rec.Code
	}()
	<-started

	// org-b's 101-byte request may use the bytes past the total, but not past total + 25% (181 > 150) -> 503.
	reqB := withOrgIdentity(httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, 101))), "org-b")
	recB := httptest.NewRecorder()
	h.ServeHTTP(recB, reqB)
	if recB.Code != http.StatusServiceUnavailable {
		t.Fatalf("org-b request over total cap status = %d, want 503", recB.Code)
	}

	close(release)
	if code := <-done; code != http.StatusOK {
		t.Fatalf("held request status = %d, want 200", code)
	}
}

func TestMaxInFlightBodyBytesChunkedBodyAndRelease(t *testing.T) {
	// The handler reads its body, then runs during, with that body still in progress.
	var during func()
	var readErr error
	next := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, readErr = io.ReadAll(r.Body)
		if errors.Is(readErr, ErrInFlightBodyBudgetExceeded) {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		if f := during; f != nil {
			during = nil
			f()
		}
		w.WriteHeader(http.StatusOK)
	})

	// Total 128 bytes, per-org share 64 bytes.
	h := MaxInFlightBodyBytes(128, 64, 0, 0, 0)(next)
	chunked := func(orgID string, n int) int {
		req := withOrgIdentity(httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, n))), orgID)
		req.ContentLength = -1
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		return rec.Code
	}

	during = func() {
		// Chunked requests (ContentLength = -1) are counted as they are read.
		if code := chunked("org-a", 100); code != http.StatusServiceUnavailable || !errors.Is(readErr, ErrInFlightBodyBudgetExceeded) {
			t.Fatalf("second org-a body = %d, read error %v, want 503 ErrInFlightBodyBudgetExceeded", code, readErr)
		}
		if code := chunked("org-b", 60); code != http.StatusOK {
			t.Fatalf("org-b body inside its share = %d, want 200", code)
		}
	}
	if code := chunked("org-a", 100); code != http.StatusOK {
		t.Fatalf("org-a alone, above its share = %d, want 200", code)
	}

	// Every byte, also those charged before a refusal, is released on return:
	// a body of the whole budget and one above it run again.
	for _, n := range []int{128, 1000} {
		if code := chunked("org-a", n); code != http.StatusOK {
			t.Fatalf("%d-byte chunked body on an idle gateway = %d, want 200", n, code)
		}
	}
}

// A body above the org's share, or above the whole budget, runs when nothing
// else does, and two bodies that fit the total together run together.
func TestMaxInFlightBodyBytesLargeBodyIsNotRefusedForever(t *testing.T) {
	var during func()
	h := MaxInFlightBodyBytes(200, 50, 0, 0, 0)(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		if f := during; f != nil {
			during = nil
			f()
		}
		w.WriteHeader(http.StatusOK)
	}))
	send := func(orgID string, n int) int {
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, withOrgIdentity(httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, n))), orgID))
		return rec.Code
	}
	for _, tc := range []struct {
		name          string
		first, second string
		held, body    int
		want          int
	}{
		{"two bodies above the share, one org", "org-a", "org-a", 90, 90, http.StatusOK},
		{"above the whole budget, next to small bodies of another org", "org-b", "org-a", 40, 1000, http.StatusOK},
		{"small body next to one above the whole budget", "org-a", "org-b", 1000, 40, http.StatusOK},
		{"same org next to its body above the whole budget", "org-a", "org-a", 1000, 40, http.StatusServiceUnavailable},
		{"two bodies above the whole budget", "org-a", "org-b", 1000, 1000, http.StatusServiceUnavailable},
	} {
		t.Run(tc.name, func(t *testing.T) {
			during = func() {
				if code := send(tc.second, tc.body); code != tc.want {
					t.Errorf("second body = %d, want %d", code, tc.want)
				}
			}
			if code := send(tc.first, tc.held); code != http.StatusOK {
				t.Errorf("first body = %d, want 200", code)
			}
		})
	}
}

func TestMaxInFlightBodyBytesExemptsControlPlaneAndHealth(t *testing.T) {
	next := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	})

	// Tiny 1-byte limit: every counted request with >1 byte would be shed.
	h := MaxInFlightBodyBytes(1, 1, 0, 0, 0, func(r *http.Request) bool {
		return r.URL.Path == "/v1/exempt"
	})(next)

	for _, path := range []string{"/healthz", "/readyz", "/livez", "/-/orgs/org-a/config", "/v1/exempt"} {
		req := withOrgIdentity(httptest.NewRequest(http.MethodPost, path, bytes.NewReader(make([]byte, 64))), "org-a")
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Errorf("%s: status = %d, want 200", path, rec.Code)
		}
	}
}

func TestMaxInFlightBodyBytesOverflowSafeAndKeyFallback(t *testing.T) {
	started := make(chan struct{})
	release := make(chan struct{})

	next := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Hold") == "1" {
			close(started)
			<-release
		}
		w.WriteHeader(http.StatusOK)
	})

	h := MaxInFlightBodyBytes(200, 100, 0, 0, 0)(next)

	// Hold an 80-byte request for an org-less key (falls back to key:<KeyID>).
	done := make(chan int, 1)
	go func() {
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, 80)))
		req = req.WithContext(context.WithValue(req.Context(), keyIdentityContextKey{}, auth.Identity{KeyID: "key-1"}))
		req.Header.Set("X-Hold", "1")
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		done <- rec.Code
	}()
	<-started

	// A request with ContentLength = math.MaxInt64 must be refused without int64 overflow.
	reqMax := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", http.NoBody)
	reqMax = reqMax.WithContext(context.WithValue(reqMax.Context(), keyIdentityContextKey{}, auth.Identity{KeyID: "key-1"}))
	reqMax.ContentLength = math.MaxInt64
	recMax := httptest.NewRecorder()
	h.ServeHTTP(recMax, reqMax)
	if recMax.Code != http.StatusServiceUnavailable {
		t.Fatalf("math.MaxInt64 ContentLength status = %d, want 503", recMax.Code)
	}

	// Live accounting for key-1 must remain intact (80 + 130 > 200 -> 503).
	reqKey2 := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, 130)))
	reqKey2 = reqKey2.WithContext(context.WithValue(reqKey2.Context(), keyIdentityContextKey{}, auth.Identity{KeyID: "key-1"}))
	recKey2 := httptest.NewRecorder()
	h.ServeHTTP(recKey2, reqKey2)
	if recKey2.Code != http.StatusServiceUnavailable {
		t.Fatalf("second org-less key request status = %d, want 503", recKey2.Code)
	}

	close(release)
	if code := <-done; code != http.StatusOK {
		t.Fatalf("held request status = %d, want 200", code)
	}
}

// A body that does not fit waits for the others, declared or chunked, and runs
// when they finish.
func TestMaxInFlightBodyBytesWaitsForRoom(t *testing.T) {
	defer func(d time.Duration) { bodyBudgetWait = d }(bodyBudgetWait)
	bodyBudgetWait = 10 * time.Second
	for _, declared := range []bool{true, false} {
		held, release := make(chan struct{}), make(chan struct{})
		h := MaxInFlightBodyBytes(100, 25, 0, 0, 0)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if _, err := io.ReadAll(r.Body); err != nil {
				w.WriteHeader(http.StatusServiceUnavailable)
				return
			}
			if r.Header.Get("X-Hold") != "" {
				close(held)
				<-release
			}
		}))
		send := func(hold string) chan int {
			code := make(chan int, 1)
			go func() {
				req := withOrgIdentity(httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, 80))), "org-a")
				req.Header.Set("X-Hold", hold)
				if !declared {
					req.ContentLength = -1
				}
				rec := httptest.NewRecorder()
				h.ServeHTTP(rec, req)
				code <- rec.Code
			}()
			return code
		}
		first := send("1")
		<-held
		second := send("")
		select {
		case code := <-second:
			t.Fatalf("declared %v: second body = %d while the first is in progress, want it to wait", declared, code)
		case <-time.After(50 * time.Millisecond):
		}
		// Only one body may wait under this small limit: the next is refused now.
		if code := <-send(""); code != http.StatusServiceUnavailable {
			t.Fatalf("declared %v: third body = %d, want 503 without a wait", declared, code)
		}
		close(release)
		if a, b := <-first, <-second; a != http.StatusOK || b != http.StatusOK {
			t.Fatalf("declared %v: first %d, second %d, want 200 and 200", declared, a, b)
		}
	}
}

// Large bodies that fill the budget do not shut out the small ones of their own
// org, and small ones do not keep a body above the whole budget from running.
func TestMaxInFlightBodyBytesDoesNotCountSmallBodies(t *testing.T) {
	const total = 128 << 10 // so 64 bytes are small
	for _, declared := range []bool{true, false} {
		var during func()
		h := MaxInFlightBodyBytes(total, total/4, 0, 0, 0)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if _, err := io.ReadAll(r.Body); err != nil {
				w.WriteHeader(http.StatusServiceUnavailable)
				return
			}
			if f := during; f != nil {
				during = nil
				f()
			}
		}))
		send := func(n int) int {
			req := withOrgIdentity(httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, n))), "org-a")
			if !declared {
				req.ContentLength = -1
			}
			rec := httptest.NewRecorder()
			h.ServeHTTP(rec, req)
			return rec.Code
		}
		for _, tc := range []struct{ held, body, want int }{
			{total, 64, http.StatusOK},
			{total, 65, http.StatusServiceUnavailable},
			{64, 2 * total, http.StatusOK},
			{65, 2 * total, http.StatusServiceUnavailable},
		} {
			during = func() {
				if code := send(tc.body); code != tc.want {
					t.Errorf("declared %v: %d bytes next to %d = %d, want %d", declared, tc.body, tc.held, code, tc.want)
				}
			}
			if code := send(tc.held); code != http.StatusOK {
				t.Errorf("declared %v: %d bytes alone = %d, want 200", declared, tc.held, code)
			}
		}
	}
}

// Of the bodies that fit, the one that has waited longest gets the room that a
// finished body leaves, and a body that gives up leaves the queue.
func TestMaxInFlightBodyBytesServesTheOldestWaiterFirst(t *testing.T) {
	defer func(d time.Duration) { bodyBudgetWait = d }(bodyBudgetWait)
	bodyBudgetWait = 10 * time.Second
	const mib = 1 << 20
	orgA := bodyTenant{key: "org:org-a"}
	b := &bodyBudgetTracker{totalLimit: 4 * mib, perOrgLimit: mib, byOrg: map[string]int64{}, places: 6}
	if _, ok := b.add(t.Context(), orgA, 4*mib, 0); !ok {
		t.Fatal("the first body does not fit an empty budget")
	}
	queue := func(ctx context.Context, before int) chan bool {
		ok := make(chan bool, 1)
		go func() {
			_, fits := b.add(ctx, orgA, 3*mib, 0)
			ok <- fits
		}()
		for {
			b.mu.Lock()
			n := len(b.waiting)
			b.mu.Unlock()
			if n > before {
				return ok
			}
			time.Sleep(time.Millisecond)
		}
	}
	gone, cancel := context.WithCancel(t.Context())
	leaver := queue(gone, 0)
	second := queue(t.Context(), 1)
	third := queue(t.Context(), 2)
	cancel()
	if <-leaver {
		t.Fatal("a caller that left got room")
	}
	b.release(orgA, 4*mib)
	if !<-second {
		t.Fatal("the oldest waiting body did not get the room")
	}
	select {
	case ok := <-third:
		t.Fatalf("the next body ended with %v, want it to wait", ok)
	case <-time.After(20 * time.Millisecond):
	}
	b.release(orgA, 3*mib)
	if !<-third {
		t.Fatal("the last body did not get the room")
	}
	b.release(orgA, 3*mib)
	if b.total != 0 || len(b.byOrg) != 0 || len(b.waiting) != 0 {
		t.Fatalf("after all: total %d, orgs %v, waiting %d, want none", b.total, b.byOrg, len(b.waiting))
	}
}

// The backend's own key sends the calls of many customers, so it is not held to
// one organization's share. A synced internal key belongs to one hosted run.
func TestMaxInFlightBodyBytesBackendKeepsHalfOfTheTotal(t *testing.T) {
	const total, share = 80, 20 // at most 100 with the quarter past the total
	backend := auth.Identity{KeyID: "k-backend", Internal: true, FromConfig: true}
	synced := auth.Identity{KeyID: "harness_authoring_1", Internal: true}
	orgA, orgB := auth.Identity{OrgID: "org-a"}, auth.Identity{OrgID: "org-b"}
	type bodies struct {
		id    auth.Identity
		sizes []int
	}
	many := func(n, size int) (sizes []int) {
		for range n {
			sizes = append(sizes, size)
		}
		return sizes
	}
	for _, tc := range []struct {
		name         string
		total, share int64
		held         []bodies
		next         auth.Identity
		size         int
		want         int
	}{
		{"alone it uses the whole total", total, share, []bodies{{backend, many(7, 10)}}, backend, 10, http.StatusOK},
		{"alone it never gets the quarter past it", total, share, []bodies{{backend, many(8, 10)}}, backend, 1, http.StatusServiceUnavailable},
		{"another organization does", total, share, []bodies{{backend, many(8, 10)}}, orgA, 20, http.StatusOK},
		{"beside others it gets the quarter", total, share, []bodies{{orgA, many(5, 10)}, {backend, many(3, 10)}}, backend, 10, http.StatusOK},
		{"up to half of the total", total, share, []bodies{{orgA, many(4, 10)}, {backend, many(4, 10)}}, backend, 1, http.StatusServiceUnavailable},
		{"and never past the quarter", total, share, []bodies{{orgA, many(8, 10)}, {backend, many(2, 10)}}, backend, 1, http.StatusServiceUnavailable},
		{"a synced internal key keeps the ordinary share", total, share, []bodies{{orgA, many(6, 10)}, {synced, many(2, 10)}}, synced, 1, http.StatusServiceUnavailable},
		{"an organization too", total, share, []bodies{{orgA, many(6, 10)}, {orgB, many(2, 10)}}, orgB, 1, http.StatusServiceUnavailable},
	} {
		t.Run(tc.name, func(t *testing.T) {
			// Each held body sends the next one from inside its handler.
			var send []func()
			h := MaxInFlightBodyBytes(tc.total, tc.share, 0, 0, 0)(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				if len(send) > 0 {
					f := send[0]
					send = send[1:]
					f()
				}
				w.WriteHeader(http.StatusOK)
			}))
			call := func(id auth.Identity, size int) int {
				r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, size)))
				rec := httptest.NewRecorder()
				h.ServeHTTP(rec, r.WithContext(context.WithValue(r.Context(), keyIdentityContextKey{}, id)))
				return rec.Code
			}
			got := 0
			for _, b := range tc.held {
				for _, size := range b.sizes {
					send = append(send, func() {
						if code := call(b.id, size); code != http.StatusOK {
							t.Errorf("held body of %+v = %d", b.id, code)
						}
					})
				}
			}
			send = append(send, func() { got = call(tc.next, tc.size) })
			first := send[0]
			send = send[1:]
			first()
			if got != tc.want {
				t.Errorf("next body = %d, want %d", got, tc.want)
			}
		})
	}
}

// A backend call that ends while it waits leaves its place at once.
func TestMaxInFlightBodyBytesBackendCallLeavesTheQueue(t *testing.T) {
	b := &bodyBudgetTracker{totalLimit: 80, perOrgLimit: 20, byOrg: map[string]int64{}, places: 4}
	backend := bodyTenant{key: "key:k-backend", backend: true}
	if _, ok := b.add(context.Background(), backend, 80, 0); !ok {
		t.Fatal("the first body does not fit")
	}
	gone, cancel := context.WithCancel(context.Background())
	cancel()
	defer func(d time.Duration) { bodyBudgetWait = d }(bodyBudgetWait)
	bodyBudgetWait = time.Minute
	if _, ok := b.add(gone, backend, 10, 0); ok {
		t.Fatal("a call that ended got room")
	}
	if len(b.waiting) != 0 || b.total != 80 || b.byOrg[backend.key] != 80 {
		t.Errorf("%d waiting, %d bytes in all, %d of the backend, want 0, 80, 80", len(b.waiting), b.total, b.byOrg[backend.key])
	}
	b.release(backend, 80)
	if b.total != 0 || len(b.byOrg) != 0 {
		t.Errorf("%d bytes left, %v", b.total, b.byOrg)
	}
}

// waitingCalls runs the gate with a limit of 100 bytes behind a real server, holds
// the whole limit, and returns the server's URL, its handler's calls and the
// release of the held body.
func waitingCalls(t *testing.T, wait, readTimeout time.Duration, http2 bool) (srv *httptest.Server, calls *atomic.Int64, ended chan struct{}, release func()) {
	t.Helper()
	old := bodyBudgetWait
	bodyBudgetWait = wait
	held, free := make(chan struct{}), make(chan struct{})
	calls, ended = new(atomic.Int64), make(chan struct{}, 8)
	gate := MaxInFlightBodyBytes(100, 25, 0, 0, readTimeout)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Hold") != "" {
			close(held)
			<-free
			return
		}
		if _, err := io.ReadAll(r.Body); err != nil {
			models.WriteError(w, models.ErrRequestTimeout(err.Error()))
			return
		}
		if work, _ := time.ParseDuration(r.Header.Get("X-Work")); work > 0 {
			select {
			case <-time.After(work):
			case <-r.Context().Done():
				return
			}
		}
		calls.Add(1)
	}))
	srv = httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Hold") == "" {
			defer func() { ended <- struct{}{} }()
		}
		gate.ServeHTTP(w, r)
	}))
	srv.Config.ReadTimeout = readTimeout
	if http2 {
		srv.EnableHTTP2 = true
		srv.StartTLS()
	} else {
		srv.Start()
	}
	first := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, 100)))
	first.Header.Set("X-Hold", "1")
	done := make(chan struct{})
	go func() { defer close(done); gate.ServeHTTP(httptest.NewRecorder(), first) }()
	<-held
	release = sync.OnceFunc(func() { close(free); <-done })
	t.Cleanup(func() { release(); srv.Close(); bodyBudgetWait = old })
	return srv, calls, ended, release
}

// startUpload opens a connection and sends the head of a request with a body of
// 80 bytes, and none of the body.
func startUpload(t *testing.T, srv *httptest.Server) net.Conn {
	t.Helper()
	conn, err := net.Dial("tcp", srv.Listener.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { conn.Close() })
	fmt.Fprintf(conn, "POST /v1/chat/completions HTTP/1.1\r\nHost: gateway\r\nContent-Length: 80\r\n\r\n")
	return conn
}

// The server's read timeout starts when the request comes, so the wait would use
// it up. A call that waited gets all of it again, once, and one that did not wait
// gets nothing more.
func TestMaxInFlightBodyBytesWaitDoesNotUseUpTheReadTimeout(t *testing.T) {
	const readTimeout = 600 * time.Millisecond
	srv, calls, _, release := waitingCalls(t, 10*time.Second, readTimeout, false)
	send := func(before func(), pause time.Duration) int {
		conn := startUpload(t, srv)
		before()
		time.Sleep(pause)
		_, _ = conn.Write(make([]byte, 80))
		resp, err := http.ReadResponse(bufio.NewReader(conn), nil)
		if err != nil {
			t.Fatal(err)
		}
		return resp.StatusCode
	}
	waited := func() { time.Sleep(readTimeout + 100*time.Millisecond); release() }
	if code := send(waited, readTimeout/2); code != http.StatusOK || calls.Load() != 1 {
		t.Errorf("a body sent after the wait = %d, want 200", code)
	}
	if code := send(func() {}, readTimeout+200*time.Millisecond); code != http.StatusRequestTimeout {
		t.Errorf("a slow body that did not wait = %d, want 408", code)
	}
}

// A chunked body can end with the piece that waits. The server waits for the end of the
// connection then, and a new read timeout would end the call.
func TestMaxInFlightBodyBytesReadTimeoutDoesNotStartAfterTheBody(t *testing.T) {
	const readTimeout = 300 * time.Millisecond
	srv, calls, _, release := waitingCalls(t, 10*time.Second, readTimeout, false)
	time.AfterFunc(readTimeout/2, release)
	conn, err := net.Dial("tcp", srv.Listener.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	// In one write, so that the first read of the body brings its end too.
	fmt.Fprintf(conn, "POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nX-Work: %v\r\nTransfer-Encoding: chunked\r\n\r\n50\r\n%s\r\n0\r\n\r\n",
		3*readTimeout, strings.Repeat("a", 80))
	resp, err := http.ReadResponse(bufio.NewReader(conn), nil)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK || calls.Load() != 1 {
		t.Errorf("status %d after %d calls, want 200 and 1", resp.StatusCode, calls.Load())
	}
}

// A body whose read timeout is over during the wait can still be read after it. One that
// sends nothing more then is ended by the read timeout.
func TestMaxInFlightBodyBytesReadTimeoutStopsDuringTheWait(t *testing.T) {
	const readTimeout = 400 * time.Millisecond
	for _, tc := range []struct {
		name                   string
		http2, chunked, silent bool
	}{
		{"HTTP/1", false, false, false}, {"HTTP/1 chunked", false, true, false},
		{"HTTP/2", true, false, false}, {"HTTP/2 chunked", true, true, false},
		{"HTTP/1 silent", false, false, true}, {"HTTP/1 chunked silent", false, true, true},
		{"HTTP/2 silent", true, false, true}, {"HTTP/2 chunked silent", true, true, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var released time.Time
			srv, calls, _, release := waitingCalls(t, 10*time.Second, readTimeout, tc.http2)
			body, send := io.Pipe()
			go func() {
				_, _ = send.Write(make([]byte, 40))
				time.Sleep(2 * readTimeout)
				released = time.Now()
				release()
				if tc.silent {
					return
				}
				time.Sleep(readTimeout / 2)
				_, _ = send.Write(make([]byte, 40))
				_ = send.Close()
			}()
			req, _ := http.NewRequestWithContext(t.Context(), http.MethodPost, srv.URL+"/v1/chat/completions", body)
			if !tc.chunked {
				req.ContentLength = 80
			}
			resp, err := srv.Client().Do(req)
			if err != nil {
				t.Fatal(err)
			}
			defer resp.Body.Close()
			took := time.Since(released)
			_ = send.Close()
			if tc.silent {
				if resp.StatusCode != http.StatusRequestTimeout || took < readTimeout || took > 5*readTimeout || calls.Load() != 0 {
					t.Errorf("status %d, %v after the wait, %d calls, want 408 after one read timeout and 0", resp.StatusCode, took, calls.Load())
				}
			} else if resp.StatusCode != http.StatusOK || calls.Load() != 1 {
				t.Errorf("status %d after %d calls, want 200 and 1", resp.StatusCode, calls.Load())
			}
		})
	}
}

type readDeadlineRecorder struct {
	*httptest.ResponseRecorder
	set int
}

func (d *readDeadlineRecorder) SetReadDeadline(time.Time) error { d.set++; return nil }

func TestMaxInFlightBodyBytesKeepsTheReadTimeoutWithoutAWait(t *testing.T) {
	h := MaxInFlightBodyBytes(100, 25, 0, 0, time.Minute)(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	rec := &readDeadlineRecorder{ResponseRecorder: httptest.NewRecorder()}
	h.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, 80))))
	if rec.Code != http.StatusOK || rec.set != 0 {
		t.Errorf("status %d, read deadline set %d times, want 200 and 0", rec.Code, rec.set)
	}
}

func TestMaxInFlightBodyBytesReadTimeoutIsGivenOnce(t *testing.T) {
	const readTimeout = 500 * time.Millisecond
	srv, calls, _, release := waitingCalls(t, 10*time.Second, readTimeout, false)
	conn := startUpload(t, srv)
	time.Sleep(100 * time.Millisecond)
	release()
	// One byte at a time is far slower than one read timeout allows.
	start := time.Now()
	go func() {
		for range 79 {
			if _, err := conn.Write([]byte("a")); err != nil {
				return
			}
			time.Sleep(50 * time.Millisecond)
		}
	}()
	resp, err := http.ReadResponse(bufio.NewReader(conn), nil)
	if err != nil {
		t.Fatal(err)
	}
	if took := time.Since(start); resp.StatusCode != http.StatusRequestTimeout || took > 3*readTimeout || calls.Load() != 0 {
		t.Errorf("a slow sender = %d after %v, want 408 after one more read timeout", resp.StatusCode, took)
	}
	if resp, err := http.Post(srv.URL+"/v1/chat/completions", "application/json", bytes.NewReader(make([]byte, 100))); err != nil || resp.StatusCode != http.StatusOK {
		t.Errorf("the next call = %v, %v, want 200: the slow sender still holds its room", resp, err)
	}
}

// A caller that hangs up while its body waits never reaches the next handler, so
// it starts no provider call. HTTP/1 shows it only when the body is read: the call
// keeps its place until the wait ends. HTTP/2 shows it at once.
func TestMaxInFlightBodyBytesCallerThatHangsUp(t *testing.T) {
	t.Run("HTTP/1 while the limit stays full", func(t *testing.T) {
		srv, calls, ended, _ := waitingCalls(t, 300*time.Millisecond, 0, false)
		conn := startUpload(t, srv)
		time.Sleep(50 * time.Millisecond)
		conn.Close()
		select {
		case <-ended:
		case <-time.After(5 * time.Second):
			t.Fatal("the call still waits after the longest wait")
		}
		if calls.Load() != 0 {
			t.Error("the call went on")
		}
	})
	t.Run("HTTP/1 when there is room again", func(t *testing.T) {
		srv, calls, ended, release := waitingCalls(t, 10*time.Second, 0, false)
		conn := startUpload(t, srv)
		time.Sleep(50 * time.Millisecond)
		conn.Close()
		release()
		<-ended
		if calls.Load() != 0 {
			t.Error("the call went on without its body")
		}
		if resp, err := http.Post(srv.URL+"/v1/chat/completions", "application/json", bytes.NewReader(make([]byte, 100))); err != nil || resp.StatusCode != http.StatusOK {
			t.Errorf("the next call = %v, %v, want 200: its room was not given back", resp, err)
		}
	})
	t.Run("HTTP/2", func(t *testing.T) {
		srv, calls, ended, _ := waitingCalls(t, 10*time.Second, 0, true)
		ctx, hangUp := context.WithTimeout(t.Context(), 200*time.Millisecond)
		defer hangUp()
		req, _ := http.NewRequestWithContext(ctx, http.MethodPost, srv.URL+"/v1/chat/completions", bytes.NewReader(make([]byte, 80)))
		if resp, err := srv.Client().Do(req); err == nil {
			t.Fatalf("answered %d while it should wait", resp.StatusCode)
		}
		select {
		case <-ended:
		case <-time.After(2 * time.Second):
			t.Fatal("the call keeps its place after its caller left")
		}
		if calls.Load() != 0 {
			t.Error("the call went on")
		}
	})
}

// The wait never lasts longer than the request may, and a gateway that stops ends it
// after its shutdown timeout, with every other call.
// The refusal has the shape the route's clients read, and Retry-After when only
// the room was missing.
func TestMaxInFlightBodyBytesHowTheWaitEnds(t *testing.T) {
	defer func(d time.Duration) { bodyBudgetWait = d }(bodyBudgetWait)
	expired, cancel := context.WithTimeout(t.Context(), 30*time.Millisecond)
	defer cancel()
	stopping, stop := context.WithCancelCause(t.Context())
	time.AfterFunc(30*time.Millisecond, func() { stop(models.ErrServerShutdown) })
	for _, tc := range []struct {
		name       string
		ctx        context.Context
		wait       time.Duration
		path       string
		status     int
		body       string
		retryAfter string
	}{
		{"no room", t.Context(), 30 * time.Millisecond, "/v1/chat/completions", 503, `"code":"server_overloaded"`, "1"},
		{"no room, Messages API", t.Context(), 30 * time.Millisecond, "/v1/messages", 503, `{"type":"error"`, "1"},
		{"the request's own timeout", expired, time.Minute, "/v1/chat/completions", 408, "timed out", ""},
		{"the shutdown timeout is over", stopping, time.Minute, "/v1/chat/completions", 503, `"code":"server_shutdown"`, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bodyBudgetWait = tc.wait
			rec := httptest.NewRecorder()
			body := &countingBody{}
			calls := 0
			var h http.Handler
			h = MaxInFlightBodyBytes(100, 25, 0, 0, 0)(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
				if calls++; calls > 1 {
					return
				}
				next := httptest.NewRequest(http.MethodPost, tc.path, body).WithContext(tc.ctx)
				next.ContentLength = 80
				h.ServeHTTP(rec, next)
			}))
			h.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest(http.MethodPost, tc.path, bytes.NewReader(make([]byte, 100))))
			if rec.Code != tc.status || !strings.Contains(rec.Body.String(), tc.body) || rec.Header().Get("Retry-After") != tc.retryAfter {
				t.Errorf("got %d %s, Retry-After %q", rec.Code, rec.Body.String(), rec.Header().Get("Retry-After"))
			}
			if calls != 1 {
				t.Error("the call went on")
			}
			if body.reads != 0 {
				t.Errorf("%d reads of a body that waited, want none: it is not counted", body.reads)
			}
		})
	}
}

type countingBody struct{ reads int }

func (b *countingBody) Read([]byte) (int, error) { b.reads++; return 0, io.EOF }

// At most a quarter of the gateway's slots wait, so that small calls still get
// one, and never more than 128 or none.
func TestMaxInFlightBodyBytesPlacesToWait(t *testing.T) {
	defer func(d time.Duration) { bodyBudgetWait = d }(bodyBudgetWait)
	bodyBudgetWait = time.Minute
	const mib = 1 << 20
	for _, tc := range []struct {
		limit int64
		slots int
		want  int
	}{{24 * mib, 512, 24}, {433 * mib, 512, 128}, {433 * mib, 4096, 128}, {433 * mib, 20, 5}, {433 * mib, 2, 1}, {433 * mib, 0, 128}, {1000, 512, 1}} {
		held, free := make(chan struct{}, 200), make(chan struct{}) // room for every call
		h := MaxInFlightBodyBytes(tc.limit, tc.limit/4, 0, tc.slots, 0)(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
			held <- struct{}{}
			<-free
		}))
		var orgs atomic.Int64 // each call has its own: one takes half of the places
		call := func(ctx context.Context, h http.Handler) int {
			r := withOrgIdentity(httptest.NewRequest(http.MethodPost, "/v1/chat/completions", http.NoBody).WithContext(ctx), fmt.Sprint("org-", orgs.Add(1)))
			r.ContentLength = tc.limit
			rec := httptest.NewRecorder()
			h.ServeHTTP(rec, r)
			return rec.Code
		}
		var all sync.WaitGroup
		all.Go(func() { call(t.Context(), h) })
		<-held
		ctx, cancel := context.WithCancel(t.Context())
		// Batch items wait too, and take no place.
		for range 3 {
			all.Go(func() { call(ctx, BodyWaitsForRoom(h)) })
		}
		refused := make(chan struct{}, 2*tc.want+2)
		for range tc.want + 1 {
			all.Go(func() {
				if call(ctx, h) == http.StatusServiceUnavailable {
					refused <- struct{}{}
				}
			})
		}
		select {
		case <-refused: // the one without a place, at once
		case <-time.After(5 * time.Second):
			t.Errorf("limit %d, %d slots: more than %d wait", tc.limit, tc.slots, tc.want)
		}
		select {
		case <-refused:
			t.Errorf("limit %d, %d slots: fewer than %d wait", tc.limit, tc.slots, tc.want)
		case <-time.After(20 * time.Millisecond):
		}
		cancel()
		close(free)
		all.Wait()
	}
}

// One organization, or the backend's own key, takes at most half of the places, so
// another one can still wait. The places come back however a wait ends.
func TestMaxInFlightBodyBytesOneOrgWaitsInHalfOfThePlaces(t *testing.T) {
	defer func(d time.Duration) { bodyBudgetWait = d }(bodyBudgetWait)
	const mib = 1 << 20
	tenant := func(id auth.Identity) (org bodyTenant) {
		r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", http.NoBody)
		org.key, _, org.backend = inFlightTenant(r.WithContext(context.WithValue(r.Context(), keyIdentityContextKey{}, id)))
		return org
	}
	holder, other := tenant(auth.Identity{OrgID: "org-holder"}), tenant(auth.Identity{OrgID: "org-other"})
	for name, one := range map[string]bodyTenant{
		"organization": tenant(auth.Identity{OrgID: "org-a"}),
		"backend":      tenant(auth.Identity{KeyID: "k-backend", Internal: true, FromConfig: true}),
	} {
		for _, end := range []string{"hang-up", "timeout", "start"} {
			t.Run(name+" "+end, func(t *testing.T) {
				bodyBudgetWait = time.Minute
				if end == "timeout" {
					bodyBudgetWait = 500 * time.Millisecond
				}
				b := &bodyBudgetTracker{totalLimit: 8 * mib, perOrgLimit: 2 * mib, byOrg: map[string]int64{}, places: 8}
				ended := make(chan bool, 5)
				// wait starts a call and returns when n calls wait.
				wait := func(ctx context.Context, org bodyTenant, n int) {
					t.Helper()
					go func() {
						_, ok := b.add(ctx, org, 4*mib, 0)
						if ok {
							b.release(org, 4*mib)
						}
						ended <- ok
					}()
					for start := time.Now(); ; time.Sleep(time.Millisecond) {
						b.mu.Lock()
						waiting := len(b.waiting)
						b.mu.Unlock()
						if waiting == n {
							return
						}
						if time.Since(start) > 5*time.Second {
							t.Fatalf("%d calls wait, want %d", waiting, n)
						}
					}
				}
				for round := range 2 { // the second needs the places of the first
					if _, ok := b.add(t.Context(), holder, 8*mib, 0); !ok {
						t.Fatal("the first body does not fit an empty budget")
					}
					ctx, hangUp := context.WithCancel(t.Context())
					defer hangUp()
					for n := range 4 {
						wait(ctx, one, n+1)
					}
					brief, cancel := context.WithTimeout(ctx, 100*time.Millisecond)
					defer cancel()
					if waited, ok := b.add(brief, one, 4*mib, 0); waited || ok {
						t.Errorf("round %d: a fifth call of one caller: waited %v, room %v, want a refusal at once", round, waited, ok)
					}
					wait(ctx, other, 5)
					switch end {
					case "hang-up":
						hangUp()
					case "start":
						b.release(holder, 8*mib)
					}
					for range 5 {
						if ok := <-ended; ok != (end == "start") {
							t.Errorf("round %d: a wait ended with room %v", round, ok)
						}
					}
					if end != "start" {
						b.release(holder, 8*mib)
					}
				}
			})
		}
	}
}

// Half of an odd number of places is rounded up, so one place still lets a call wait.
func TestMaxInFlightBodyBytesHalfOfFewPlaces(t *testing.T) {
	defer func(d time.Duration) { bodyBudgetWait = d }(bodyBudgetWait)
	bodyBudgetWait = time.Minute
	for places, half := range map[int]int{1: 1, 2: 1, 3: 2} {
		b := &bodyBudgetTracker{totalLimit: 100, perOrgLimit: 25, byOrg: map[string]int64{}, places: places}
		b.add(t.Context(), bodyTenant{key: "holder"}, 100, 0)
		ctx, cancel := context.WithTimeout(t.Context(), 200*time.Millisecond)
		var waits atomic.Int64
		var calls sync.WaitGroup
		for range places + 1 {
			calls.Go(func() {
				if waited, _ := b.add(ctx, bodyTenant{key: "one"}, 50, 0); waited {
					waits.Add(1)
				}
			})
		}
		calls.Wait()
		cancel()
		if got := int(waits.Load()); got != half {
			t.Errorf("%d places: %d calls of one organization waited, want %d", places, got, half)
		}
	}
}

// Two chunked bodies that are half read would wait for each other until both are
// refused. So only the first counted piece waits: one is refused at once, and the
// other gets its room.
func TestMaxInFlightBodyBytesHalfReadBodiesDoNotBlockEachOther(t *testing.T) {
	defer func(d time.Duration) { bodyBudgetWait = d }(bodyBudgetWait)
	bodyBudgetWait = 10 * time.Second
	half := make(chan struct{})
	h := MaxInFlightBodyBytes(100, 25, 0, 0, 0)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if _, err := io.ReadFull(r.Body, make([]byte, 50)); err != nil {
			t.Errorf("the first half: %v", err)
		}
		half <- struct{}{}
		if _, err := io.ReadAll(r.Body); err != nil && !AnsweredBodyWithoutRoom(w, r) {
			t.Errorf("the second half: %v", err)
		}
	}))
	var senders [2]*io.PipeWriter
	codes := make(chan int, 2)
	for i := range senders {
		body, sender := io.Pipe()
		senders[i] = sender
		r := withOrgIdentity(httptest.NewRequest(http.MethodPost, "/v1/chat/completions", body), fmt.Sprintf("org-%d", i))
		r.ContentLength = -1
		go func() {
			rec := httptest.NewRecorder()
			h.ServeHTTP(rec, r)
			body.Close()
			codes <- rec.Code
		}()
		_, _ = sender.Write(make([]byte, 50))
		<-half
	}
	start := time.Now()
	for i, want := range []int{http.StatusServiceUnavailable, http.StatusOK} {
		go func() { _, _ = senders[i].Write(make([]byte, 50)); senders[i].Close() }()
		if code := <-codes; code != want || time.Since(start) > 5*time.Second {
			t.Errorf("body %d = %d after %v, want %d at once", i, code, time.Since(start), want)
		}
	}
}

// Nobody sends a refused batch item again, so it waits past the usual wait.
func TestBodyWaitsForRoom(t *testing.T) {
	for _, patient := range []bool{true, false} {
		held, free := make(chan struct{}, 2), make(chan struct{})
		h := MaxInFlightBodyBytes(100, 25, 0, 0, 0)(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
			held <- struct{}{}
			<-free
		}))
		call := func(h http.Handler) chan int {
			code := make(chan int, 1)
			go func() {
				rec := httptest.NewRecorder()
				h.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, 100))))
				code <- rec.Code
			}()
			return code
		}
		first := call(h)
		<-held
		item, want := h, http.StatusServiceUnavailable
		if patient {
			item, want = BodyWaitsForRoom(h), http.StatusOK
		}
		second := call(item)
		time.Sleep(5 * bodyBudgetWait)
		close(free)
		if a, b := <-first, <-second; a != http.StatusOK || b != want {
			t.Errorf("patient %v: %d and %d, want 200 and %d", patient, a, b, want)
		}
	}
}

// The largest body still runs on an idle gateway whose limit is smaller, here the
// 75 MiB of a gateway with GOMEMLIMIT=768MiB.
func TestMaxInFlightBodyBytesLargestBodyRunsOnAnIdleGateway(t *testing.T) {
	const total = ((768 - 240) << 20) / 7
	h := MaxInFlightBodyBytes(total, total/4, 0, 512, 0)(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	for range 2 { // the first gives all its room back
		r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", http.NoBody)
		r.ContentLength = 100 << 20
		rec := httptest.NewRecorder()
		if h.ServeHTTP(rec, r); rec.Code != http.StatusOK {
			t.Fatalf("a body of 100 MiB alone = %d, want 200", rec.Code)
		}
	}
}

// One organization holds no more than its maximum, also with room for more, so
// that two of them do not take the room of all others.
func TestMaxInFlightBodyBytesOneOrgHoldsNoMoreThanItsMaximum(t *testing.T) {
	const total, share, most = 256, 64, 96
	type caller func(context.Context) context.Context
	key := func(id auth.Identity) caller {
		return func(ctx context.Context) context.Context {
			return context.WithValue(ctx, keyIdentityContextKey{}, id)
		}
	}
	a, b, c, d := key(auth.Identity{OrgID: "a"}), key(auth.Identity{OrgID: "b"}), key(auth.Identity{OrgID: "c"}), key(auth.Identity{OrgID: "d"})
	keyOnly, backend := key(auth.Identity{KeyID: "k"}), key(auth.Identity{KeyID: "k-backend", Internal: true, FromConfig: true})
	noAuth := func(ctx context.Context) context.Context { return ctx }
	license := func(ctx context.Context) context.Context {
		return context.WithValue(ctx, licenseClaimsContextKey{}, &licenseClaims{LicenseID: "l", CustomerID: "c"})
	}
	type body struct {
		from caller
		size int64
	}
	for _, tc := range []struct {
		name               string
		total, share, most int64
		held               []body
		next               body
		want               int
	}{
		{"up to its maximum", total, share, most, []body{{a, 48}, {a, 47}}, body{a, 1}, http.StatusOK},
		{"and no further", total, share, most, []body{{a, 48}, {a, 47}}, body{a, 2}, http.StatusServiceUnavailable},
		{"a key without an organization", total, share, most, []body{{keyOnly, 90}}, body{keyOnly, 7}, http.StatusServiceUnavailable},
		{"one larger body runs alone", total, share, most, nil, body{a, 200}, http.StatusOK},
		{"but not beside another of its own", total, share, most, []body{{a, 1}}, body{a, 96}, http.StatusServiceUnavailable},
		{"others get in beside it", total, share, most, []body{{a, 96}, {b, 96}}, body{c, 64}, http.StatusOK},
		{"and have the quarter past the total", total, share, most, []body{{a, 96}, {b, 96}, {c, 64}}, body{d, 64}, http.StatusOK},
		{"the platform's key keeps half of the total", total, share, most, []body{{backend, 100}}, body{backend, 28}, http.StatusOK},
		{"and gets no more", total, share, most, []body{{backend, 100}}, body{backend, 29}, http.StatusServiceUnavailable},
		{"or the maximum where that is more", 160, 40, most, []body{{backend, 90}}, body{backend, 6}, http.StatusOK},
		{"but not past it", 160, 40, most, []body{{backend, 90}}, body{backend, 7}, http.StatusServiceUnavailable},
		{"no authentication, no maximum", total, share, most, []body{{noAuth, 96}}, body{noAuth, 160}, http.StatusOK},
		{"a license token, no maximum", total, share, most, []body{{license, 96}}, body{license, 160}, http.StatusOK},
		{"no share for each organization, no maximum", total, 0, most, []body{{a, 96}}, body{a, 160}, http.StatusOK},
		{"and nobody goes past the total", total, 0, 0, []body{{a, 200}}, body{b, 100}, http.StatusServiceUnavailable},
		{"no maximum set", total, share, 0, []body{{a, 96}}, body{a, 160}, http.StatusOK},
		{"without a total it is the only limit", 0, 40, 40, []body{{a, 40}, {b, 40}, {c, 40}}, body{d, 40}, http.StatusOK},
		{"for an organization", 0, 40, 40, []body{{a, 40}}, body{a, 1}, http.StatusServiceUnavailable},
		{"for the platform's key", 0, 40, 40, []body{{backend, 40}}, body{backend, 1}, http.StatusServiceUnavailable},
		{"not for a license token", 0, 40, 40, []body{{license, 40}}, body{license, 100}, http.StatusOK},
		{"and not without authentication", 0, 40, 40, []body{{noAuth, 40}}, body{noAuth, 100}, http.StatusOK},
	} {
		t.Run(tc.name, func(t *testing.T) {
			// Each body sends the next one from inside its handler.
			var h http.Handler
			send := append(tc.held, tc.next)
			i, codes := 0, make([]int, len(send))
			call := func() {
				n := i
				i++
				r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", http.NoBody)
				r.ContentLength = send[n].size
				rec := httptest.NewRecorder()
				h.ServeHTTP(rec, r.WithContext(send[n].from(r.Context())))
				codes[n] = rec.Code
			}
			h = MaxInFlightBodyBytes(tc.total, tc.share, tc.most, 0, 0)(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
				if i < len(send) {
					call()
				}
			}))
			call()
			for n, code := range codes[:len(tc.held)] {
				if code != http.StatusOK {
					t.Errorf("held body %d = %d", n, code)
				}
			}
			if got := codes[len(tc.held)]; got != tc.want {
				t.Errorf("next body = %d, want %d", got, tc.want)
			}
		})
	}
}

// untilWaiting returns when n bodies wait in b.
func untilWaiting(t *testing.T, b *bodyBudgetTracker, n int) {
	t.Helper()
	for start := time.Now(); ; time.Sleep(time.Millisecond) {
		b.mu.Lock()
		waiting := len(b.waiting)
		b.mu.Unlock()
		if waiting == n {
			return
		}
		if time.Since(start) > 5*time.Second {
			t.Fatalf("%d bodies wait, want %d", waiting, n)
		}
	}
}

// A body that waits for its own organization at the front of the line does not
// hold up one that waits behind it and fits.
func TestMaxInFlightBodyBytesOrgAtItsMaximumDoesNotBlockTheLine(t *testing.T) {
	defer func(d time.Duration) { bodyBudgetWait = d }(bodyBudgetWait)
	bodyBudgetWait = time.Minute
	b := &bodyBudgetTracker{totalLimit: 256, perOrgLimit: 64, orgMax: 96, byOrg: map[string]int64{}, places: 8}
	one, other, filler := bodyTenant{key: "one", hasKey: true}, bodyTenant{key: "other", hasKey: true}, bodyTenant{key: "filler", hasKey: true}
	b.add(t.Context(), one, 90, 0)
	b.add(t.Context(), filler, 166, 0) // the total is full
	in := make(chan string, 2)
	wait := func(org bodyTenant, n int64, place int) {
		go func() {
			if _, ok := b.add(t.Context(), org, n, 0); ok {
				in <- org.key
			}
		}()
		untilWaiting(t, b, place)
	}
	wait(one, 50, 1)
	wait(other, 70, 2) // more than its share, so it needs the total
	ended := func(org bodyTenant, n int64, starts string, left int) {
		t.Helper()
		b.release(org, n)
		select {
		case got := <-in:
			if got != starts {
				t.Fatalf("the end of %s let %s in, want %s", org.key, got, starts)
			}
		case <-time.After(5 * time.Second):
			t.Fatalf("the end of %s did not let %s in", org.key, starts)
		}
		untilWaiting(t, b, left)
	}
	ended(filler, 166, "other", 1)
	ended(one, 90, "one", 0)
}

// The caller of a chunked body hangs up, and the next body of its organization
// gets the room.
func TestMaxInFlightBodyBytesHangUpLetsTheOwnOrgIn(t *testing.T) {
	defer func(d time.Duration) { bodyBudgetWait = d }(bodyBudgetWait)
	bodyBudgetWait = time.Minute
	full := make(chan struct{})
	h := MaxInFlightBodyBytes(256, 64, 96, 0, 0)(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
		if r.ContentLength < 0 {
			if _, err := io.ReadFull(r.Body, make([]byte, 96)); err != nil {
				t.Errorf("the chunked body: %v", err)
			}
			close(full)
			_, _ = io.ReadAll(r.Body)
		}
	}))
	send := func(body io.Reader, length int64) chan int {
		code := make(chan int, 1)
		r := withOrgIdentity(httptest.NewRequest(http.MethodPost, "/v1/chat/completions", body), "one")
		r.ContentLength = length
		go func() {
			rec := httptest.NewRecorder()
			h.ServeHTTP(rec, r)
			code <- rec.Code
		}()
		return code
	}
	body, sender := io.Pipe()
	send(body, -1)
	_, _ = sender.Write(make([]byte, 96))
	<-full
	second := send(http.NoBody, 50)
	select {
	case code := <-second:
		t.Fatalf("the second body = %d beside a full maximum, want it to wait", code)
	case <-time.After(50 * time.Millisecond):
	}
	_ = sender.CloseWithError(io.ErrUnexpectedEOF)
	select {
	case code := <-second:
		if code != http.StatusOK {
			t.Errorf("the second body = %d after the hang-up, want 200", code)
		}
	case <-time.After(5 * time.Second):
		t.Error("the second body still waits after the hang-up")
	}
}

// A body past its organization's maximum waits for that organization's own
// bodies, and holds up nobody behind it. One that is half read does not wait.
func TestMaxInFlightBodyBytesWaitsForItsOwnOrg(t *testing.T) {
	defer func(d time.Duration) { bodyBudgetWait = d }(bodyBudgetWait)
	bodyBudgetWait = time.Minute
	b := &bodyBudgetTracker{totalLimit: 256, perOrgLimit: 64, orgMax: 96, byOrg: map[string]int64{}, places: 8}
	one, other := bodyTenant{key: "one", hasKey: true}, bodyTenant{key: "other", hasKey: true}
	now := func(org bodyTenant, n, own int64, want bool) {
		t.Helper()
		ctx := t.Context()
		if own > 0 {
			ctx = WithBodyAlreadyRead(ctx) // as inFlightBodyReader does
		}
		if waited, ok := b.add(ctx, org, n, own); waited || ok != want {
			t.Fatalf("%d bytes of %s: waited %v, room %v, want room %v at once", n, org.key, waited, ok, want)
		}
	}
	now(one, 40, 0, true)
	now(one, 50, 40, true) // a chunked body alone grows up to the maximum
	now(one, 60, 90, true) // and past it
	b.release(one, 90)
	in := make(chan bool, 1)
	go func() {
		waited, ok := b.add(t.Context(), one, 50, 0)
		in <- waited && ok
	}()
	untilWaiting(t, b, 1)
	now(one, 40, 10, false) // a chunked body beside another one
	now(other, 90, 0, true)
	b.release(other, 90)
	select {
	case <-in:
		t.Fatal("the end of another organization's body let it in")
	case <-time.After(50 * time.Millisecond):
	}
	b.release(one, 60)
	select {
	case ok := <-in:
		if !ok {
			t.Fatal("it was refused when its own organization's body ended")
		}
	case <-time.After(5 * time.Second):
		t.Fatal("it still waits after its own organization's body ended")
	}
}
