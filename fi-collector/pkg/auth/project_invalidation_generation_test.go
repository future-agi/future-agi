package auth

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
)

type blockingProjectLookupResolver struct {
	entered map[string]chan struct{}
	release map[string]chan struct{}
	calls   map[string]*atomic.Int64
}

func newBlockingProjectLookupResolver(orgs ...string) *blockingProjectLookupResolver {
	r := &blockingProjectLookupResolver{
		entered: make(map[string]chan struct{}, len(orgs)),
		release: make(map[string]chan struct{}, len(orgs)),
		calls:   make(map[string]*atomic.Int64, len(orgs)),
	}
	for _, org := range orgs {
		r.entered[org] = make(chan struct{})
		r.release[org] = make(chan struct{})
		r.calls[org] = &atomic.Int64{}
	}
	return r
}

func (r *blockingProjectLookupResolver) ResolveProjects(ctx context.Context, orgID, _ string, names []string) (map[string]string, error) {
	if c, ok := r.calls[orgID]; ok && c.Add(1) == 1 {
		close(r.entered[orgID])
		select {
		case <-r.release[orgID]:
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}
	out := make(map[string]string, len(names))
	for _, name := range names {
		out[name] = orgID + ":" + name + ":id"
	}
	return out, nil
}

func (r *blockingProjectLookupResolver) GetOrCreateProject(_ context.Context, orgID, _, name, _ string) (string, error) {
	return orgID + ":" + name + ":created", nil
}

func TestPerOrgProjectInvalidationIsolatesOtherOrgsAndRetriesOwnOrg(t *testing.T) {
	resolver := newBlockingProjectLookupResolver("org-a", "org-b")
	a := &Authenticator{
		projects: resolver,
		cache:    newCache(5*time.Minute, 1*time.Hour),
		log:      slog.Default(),
	}
	resA := &ResolveResult{OrgID: "org-a", WorkspaceID: "ws-a"}
	resB := &ResolveResult{OrgID: "org-b", WorkspaceID: "ws-b"}
	a.cache.putPositive("ck-a", resA)
	a.cache.putPositive("ck-b", resB)

	epochBBefore := a.cache.projectEpoch("org-b")
	epochABefore := a.cache.projectEpoch("org-a")

	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()

	var releaseOnce sync.Once
	releaseAll := func() {
		releaseOnce.Do(func() {
			close(resolver.release["org-a"])
			close(resolver.release["org-b"])
		})
	}
	defer releaseAll()

	doneA := make(chan error, 1)
	doneB := make(chan error, 1)
	go func() { doneA <- a.ResolveProjectsForKey(ctx, "ck-a", resA, []string{"proj-a"}) }()
	go func() { doneB <- a.ResolveProjectsForKey(ctx, "ck-b", resB, []string{"proj-b"}) }()

	for _, org := range []string{"org-a", "org-b"} {
		select {
		case <-resolver.entered[org]:
		case <-ctx.Done():
			t.Fatalf("%s lookup did not start", org)
		}
	}

	// Invalidate a project belonging to org-a while both org-a and org-b lookups are in flight.
	a.invalidateProjects("org-a", []string{"org-a:proj-a:id"})

	if got := a.cache.projectEpoch("org-b"); got != epochBBefore {
		t.Fatalf("org-a invalidation bumped org-b epoch: before=%+v after=%+v", epochBBefore, got)
	}
	if got := a.cache.projectEpoch("org-a"); got.org != epochABefore.org+1 {
		t.Fatalf("org-a epoch did not advance: before=%+v after=%+v", epochABefore, got)
	}

	releaseAll()

	errA := <-doneA
	errB := <-doneB

	var changed *ProjectAuthChangedError
	if !errors.As(errA, &changed) || !errors.Is(errA, ErrProjectResolutionUnavailable) {
		t.Fatalf("org-a in-flight lookup must retry with ProjectAuthChangedError, got %v", errA)
	}
	if _, ok := resA.GetProject("proj-a"); ok {
		t.Fatal("stale org-a project was cached after org-a invalidation")
	}

	if errB != nil {
		t.Fatalf("org-b in-flight lookup should succeed untouched, got %v", errB)
	}
	if id, ok := resB.GetProject("proj-b"); !ok || id != "org-b:proj-b:id" {
		t.Fatalf("org-b project not cached as expected: id=%q ok=%v", id, ok)
	}

	// A retry in org-a after the invalidation now succeeds and caches cleanly.
	if err := a.ResolveProjectsForKey(ctx, "ck-a", resA, []string{"proj-a"}); err != nil {
		t.Fatalf("org-a retry failed: %v", err)
	}
	if id, ok := resA.GetProject("proj-a"); !ok || id != "org-a:proj-a:id" {
		t.Fatalf("org-a retry did not cache project: id=%q ok=%v", id, ok)
	}
}

func TestWatchProjectInvalidationBatchedPayloadEvictsOrgAndInvokesCallback(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { rdb.Close() })

	var mu sync.Mutex
	var callbackIDs []string

	a := &Authenticator{
		cache: newCache(5*time.Minute, 1*time.Hour),
		rdb:   rdb,
		log:   slog.Default(),
	}
	a.OnProjectInvalidate(func(id string) {
		mu.Lock()
		callbackIDs = append(callbackIDs, id)
		mu.Unlock()
	})
	a.cache.putPositive("ck-a", &ResolveResult{
		OrgID:       "org-a",
		WorkspaceID: "ws-a",
		Projects:    map[string]string{"one": "P1", "two": "P2", "keep": "P3"},
	})
	a.cache.putPositive("ck-b", &ResolveResult{
		OrgID:       "org-b",
		WorkspaceID: "ws-b",
		Projects:    map[string]string{"other": "P9"},
	})

	epochBBefore := a.cache.projectEpoch("org-b")

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go a.WatchRevocations(ctx)
	time.Sleep(100 * time.Millisecond)

	payload, err := json.Marshal(map[string]any{
		"project_ids":     []string{"P1", "P2"},
		"organization_id": "org-a",
		"workspace_id":    "ws-a",
	})
	if err != nil {
		t.Fatalf("marshal payload: %v", err)
	}
	if err := rdb.Publish(ctx, projectInvalidateChannel, string(payload)).Err(); err != nil {
		t.Fatalf("publish failed: %v", err)
	}

	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		ea, _ := a.cache.get("ck-a")
		_, ok1 := ea.result.GetProject("one")
		_, ok2 := ea.result.GetProject("two")
		mu.Lock()
		gotCallbacks := len(callbackIDs)
		mu.Unlock()
		if !ok1 && !ok2 && gotCallbacks == 2 {
			if id, ok := ea.result.GetProject("keep"); !ok || id != "P3" {
				t.Fatalf("unrelated project in org-a evicted: id=%q ok=%v", id, ok)
			}
			eb, _ := a.cache.get("ck-b")
			if id, ok := eb.result.GetProject("other"); !ok || id != "P9" {
				t.Fatalf("org-b project evicted: id=%q ok=%v", id, ok)
			}
			if got := a.cache.projectEpoch("org-b"); got != epochBBefore {
				t.Fatalf("org-b epoch bumped by org-a batched delete: before=%+v after=%+v", epochBBefore, got)
			}
			return
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatal("batched project invalidation did not evict P1 and P2")
}

func TestPerOrgProjectInvalidationFencesInFlightAutoCreate(t *testing.T) {
	r := &generationProjectResolver{entered: make(chan struct{}), release: make(chan struct{})}
	a, resA := projectTestAuth(r)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()

	var releaseOnce sync.Once
	defer releaseOnce.Do(func() { close(r.release) })

	oldDone := make(chan error, 1)
	go func() { oldDone <- a.ResolveProjectsForKey(ctx, "key", resA, []string{"new"}) }()
	select {
	case <-r.entered:
	case <-ctx.Done():
		t.Fatal("old create did not start")
	}

	// Invalidate this org while the create is in flight.
	a.invalidateProjects(resA.OrgID, []string{"old-id"})

	// A post-invalidation request for the same name must not join the stale singleflight.
	newDone := make(chan error, 1)
	go func() { newDone <- a.ResolveProjectsForKey(ctx, "key", resA, []string{"new"}) }()
	select {
	case err := <-newDone:
		if err != nil {
			t.Fatalf("post-invalidation create failed: %v", err)
		}
	case <-time.After(time.Second):
		t.Fatal("post-invalidation request joined stale in-flight create")
	}

	releaseOnce.Do(func() { close(r.release) })
	var changed *ProjectAuthChangedError
	if err := <-oldDone; !errors.As(err, &changed) {
		t.Fatalf("stale in-flight create must fail with ProjectAuthChangedError, got %v", err)
	}
	if id, ok := resA.GetProject("new"); !ok || id != "new-id" {
		t.Fatalf("cache should hold post-invalidation project id: got (%q, %v)", id, ok)
	}
}

func TestParseProjectInvalidationPayloads(t *testing.T) {
	org, ws, ids, ok := parseProjectInvalidation(`{"project_ids":["p1","p2","p1"],"organization_id":"org-1","workspace_id":"ws-1"}`)
	if !ok || org != "org-1" || ws != "ws-1" || len(ids) != 2 || ids[0] != "p1" || ids[1] != "p2" {
		t.Fatalf("batched json parse mismatch: org=%q ws=%q ids=%v ok=%v", org, ws, ids, ok)
	}
	org, ws, ids, ok = parseProjectInvalidation("legacy-project-id")
	if !ok || org != "" || ws != "" || len(ids) != 1 || ids[0] != "legacy-project-id" {
		t.Fatalf("legacy string parse mismatch: org=%q ws=%q ids=%v ok=%v", org, ws, ids, ok)
	}
	if _, _, _, ok := parseProjectInvalidation("{malformed"); ok {
		t.Fatal("malformed json should be rejected")
	}
	if _, _, _, ok := parseProjectInvalidation("   "); ok {
		t.Fatal("blank payload should be rejected")
	}
}
