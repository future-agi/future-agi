package auth

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

type coldAuthTestResolver struct {
	started      chan string
	release      chan struct{}
	block        atomic.Bool
	reportStarts atomic.Bool
	calls        atomic.Int32
}

func (r *coldAuthTestResolver) ValidateKey(_ context.Context, apiKey, _ string) (*ResolveResult, error) {
	r.calls.Add(1)
	if r.reportStarts.Load() && r.started != nil {
		r.started <- apiKey
	}
	if r.block.Load() {
		<-r.release
	}
	return &ResolveResult{OrgID: "org-cold-auth"}, nil
}

func (*coldAuthTestResolver) ResolveProjects(context.Context, string, string, []string) (map[string]string, error) {
	return nil, nil
}

func (*coldAuthTestResolver) GetOrCreateProject(context.Context, string, string, string, string) (string, error) {
	return "", nil
}

func newColdAuthTest(t *testing.T, resolver Resolver) *Authenticator {
	t.Helper()
	a, err := NewWithResolver(Config{CacheTTL: time.Minute, WarmTTL: time.Hour}, resolver, nil, slog.New(slog.NewTextHandler(io.Discard, nil)))
	if err != nil {
		t.Fatal(err)
	}
	httpColdAuthSemaphores.Store(a, make(chan struct{}, 1))
	t.Cleanup(func() { httpColdAuthSemaphores.Delete(a) })
	return a
}

func coldAuthRequest(apiKey, secretKey string) *http.Request {
	r := httptest.NewRequest(http.MethodPost, "/v1/traces", nil)
	r.Header.Set("X-Api-Key", apiKey)
	r.Header.Set("X-Secret-Key", secretKey)
	return r
}

func TestHTTPMiddlewareWarmCredentialsBypassColdAuthLimit(t *testing.T) {
	resolver := &coldAuthTestResolver{started: make(chan string, 1), release: make(chan struct{})}
	resolver.block.Store(true)
	resolver.reportStarts.Store(true)
	a := newColdAuthTest(t, resolver)
	handler := a.HTTPMiddleware(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) }))

	coldDone := make(chan *httptest.ResponseRecorder, 1)
	go func() {
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, coldAuthRequest("cold-key", "cold-secret"))
		coldDone <- rec
	}()
	select {
	case got := <-resolver.started:
		if got != "cold-key" {
			t.Fatalf("resolver started for %q, want cold-key", got)
		}
	case <-time.After(time.Second):
		t.Fatal("cold validation did not start")
	}

	warmKey, warmSecret := "warm-key", "warm-secret"
	warmResult := &ResolveResult{OrgID: "org-warm"}
	warmCacheKey := CacheKey(warmKey, warmSecret)
	a.cache.putPositive(warmCacheKey, warmResult)
	entry, _ := a.cache.m.Load(warmCacheKey)
	entry.(*cacheEntry).fetchedAt = time.Now().Add(-2 * time.Minute)

	warmRec := httptest.NewRecorder()
	handler.ServeHTTP(warmRec, coldAuthRequest(warmKey, warmSecret))
	if warmRec.Code != http.StatusOK {
		t.Fatalf("warm status = %d, want 200", warmRec.Code)
	}
	resolver.reportStarts.Store(false)
	resolver.block.Store(false)

	close(resolver.release)
	select {
	case coldRec := <-coldDone:
		if coldRec.Code != http.StatusOK {
			t.Fatalf("cold status = %d, want 200", coldRec.Code)
		}
	case <-time.After(time.Second):
		t.Fatal("cold request did not finish")
	}
}

func TestHTTPMiddlewareRejectsExcessColdAuthImmediately(t *testing.T) {
	resolver := &coldAuthTestResolver{started: make(chan string, 1), release: make(chan struct{})}
	resolver.block.Store(true)
	resolver.reportStarts.Store(true)
	a := newColdAuthTest(t, resolver)
	handler := a.HTTPMiddleware(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) }))

	firstDone := make(chan struct{})
	go func() {
		handler.ServeHTTP(httptest.NewRecorder(), coldAuthRequest("first-key", "first-secret"))
		close(firstDone)
	}()
	select {
	case <-resolver.started:
	case <-time.After(time.Second):
		t.Fatal("first cold validation did not start")
	}

	start := time.Now()
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, coldAuthRequest("second-key", "second-secret"))
	if elapsed := time.Since(start); elapsed > 100*time.Millisecond {
		t.Fatalf("busy cold request took %s, want immediate rejection", elapsed)
	}
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("busy status = %d, want 503", rec.Code)
	}
	if got := rec.Header().Get("Retry-After"); got != "1" {
		t.Fatalf("Retry-After = %q, want 1", got)
	}
	if got := resolver.calls.Load(); got != 1 {
		t.Fatalf("resolver calls = %d, want 1", got)
	}

	close(resolver.release)
	select {
	case <-firstDone:
	case <-time.After(time.Second):
		t.Fatal("first request did not finish")
	}
}

func TestHTTPMiddlewareColdAuthSlotReleasedAfterErrorAndPanic(t *testing.T) {
	errResolver := &coldAuthErrorResolver{err: errors.New("resolver failed")}
	errAuth := newColdAuthTest(t, errResolver)
	errHandler := errAuth.HTTPMiddleware(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) }))
	errRec := httptest.NewRecorder()
	errHandler.ServeHTTP(errRec, coldAuthRequest("error-key", "error-secret"))
	if errRec.Code != http.StatusServiceUnavailable {
		t.Fatalf("error status = %d, want 503", errRec.Code)
	}
	errResolver.mu.Lock()
	errResolver.err = nil
	errResolver.mu.Unlock()
	okRec := httptest.NewRecorder()
	errHandler.ServeHTTP(okRec, coldAuthRequest("next-key", "next-secret"))
	if okRec.Code != http.StatusOK {
		t.Fatalf("post-error status = %d, want 200", okRec.Code)
	}

	resolver := &coldAuthTestResolver{}
	a := newColdAuthTest(t, resolver)
	var panicOnce atomic.Bool
	handler := a.HTTPMiddleware(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		if panicOnce.CompareAndSwap(false, true) {
			panic("handler panic")
		}
		w.WriteHeader(http.StatusOK)
	}))
	func() {
		defer func() {
			if recover() == nil {
				t.Fatal("expected handler panic")
			}
		}()
		handler.ServeHTTP(httptest.NewRecorder(), coldAuthRequest("panic-key", "panic-secret"))
	}()
	postPanic := httptest.NewRecorder()
	handler.ServeHTTP(postPanic, coldAuthRequest("post-panic-key", "post-panic-secret"))
	if postPanic.Code != http.StatusOK {
		t.Fatalf("post-panic status = %d, want 200", postPanic.Code)
	}
}

func TestHTTPMiddlewareColdAuthSlotReleasedBeforeDownstream(t *testing.T) {
	resolver := &coldAuthTestResolver{}
	a := newColdAuthTest(t, resolver)
	downstreamEntered := make(chan struct{})
	releaseDownstream := make(chan struct{})
	var releaseOnce sync.Once
	release := func() { releaseOnce.Do(func() { close(releaseDownstream) }) }
	handler := a.HTTPMiddleware(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Api-Key") == "first-downstream-key" {
			close(downstreamEntered)
			<-releaseDownstream
		}
		w.WriteHeader(http.StatusOK)
	}))
	defer release()

	firstDone := make(chan *httptest.ResponseRecorder, 1)
	go func() {
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, coldAuthRequest("first-downstream-key", "first-downstream-secret"))
		firstDone <- rec
	}()
	select {
	case <-downstreamEntered:
	case <-time.After(time.Second):
		t.Fatal("first request did not reach downstream")
	}

	secondRec := httptest.NewRecorder()
	handler.ServeHTTP(secondRec, coldAuthRequest("second-downstream-key", "second-downstream-secret"))
	if secondRec.Code != http.StatusOK {
		t.Fatalf("second status = %d, want 200", secondRec.Code)
	}

	release()
	select {
	case firstRec := <-firstDone:
		if firstRec.Code != http.StatusOK {
			t.Fatalf("first status = %d, want 200", firstRec.Code)
		}
	case <-time.After(time.Second):
		t.Fatal("first request did not finish after downstream release")
	}
}

func TestHTTPMiddlewareColdAuthSlotReleasedAfterCancel(t *testing.T) {
	resolver := &coldAuthTestResolver{started: make(chan string, 2), release: make(chan struct{})}
	resolver.block.Store(true)
	resolver.reportStarts.Store(true)
	a := newColdAuthTest(t, resolver)
	handler := a.HTTPMiddleware(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) }))

	ctx, cancel := context.WithCancel(context.Background())
	firstReq := coldAuthRequest("cancel-key", "cancel-secret").WithContext(ctx)
	firstDone := make(chan *httptest.ResponseRecorder, 1)
	go func() {
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, firstReq)
		firstDone <- rec
	}()
	select {
	case <-resolver.started:
	case <-time.After(time.Second):
		t.Fatal("cancelled cold validation did not start")
	}
	cancel()
	select {
	case rec := <-firstDone:
		if rec.Code != http.StatusServiceUnavailable {
			t.Fatalf("cancelled status = %d, want 503", rec.Code)
		}
	case <-time.After(time.Second):
		t.Fatal("cancelled request did not finish")
	}

	secondDone := make(chan struct{})
	go func() {
		handler.ServeHTTP(httptest.NewRecorder(), coldAuthRequest("second-cancel-key", "second-cancel-secret"))
		close(secondDone)
	}()
	select {
	case got := <-resolver.started:
		if got != "second-cancel-key" {
			t.Fatalf("second resolver key = %q, want second-cancel-key", got)
		}
	case <-time.After(time.Second):
		t.Fatal("slot was not released after cancellation")
	}
	close(resolver.release)
	select {
	case <-secondDone:
	case <-time.After(time.Second):
		t.Fatal("second request did not finish")
	}
}

type coldAuthErrorResolver struct {
	mu  sync.Mutex
	err error
}

func (r *coldAuthErrorResolver) ValidateKey(context.Context, string, string) (*ResolveResult, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.err != nil {
		return nil, r.err
	}
	return &ResolveResult{OrgID: "org-after-error"}, nil
}

func (*coldAuthErrorResolver) ResolveProjects(context.Context, string, string, []string) (map[string]string, error) {
	return nil, nil
}

func (*coldAuthErrorResolver) GetOrCreateProject(context.Context, string, string, string, string) (string, error) {
	return "", nil
}
