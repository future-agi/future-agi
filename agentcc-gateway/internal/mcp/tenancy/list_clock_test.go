package tenancy

import (
	"context"
	"encoding/json"
	"net/http"
	"slices"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
)

func (u *fakeUpstream) setTools(tools ...string) {
	u.mu.Lock()
	defer u.mu.Unlock()
	u.tools = tools
}

// The pool acts on the first reading that shows a change, also one that the server asked
// for, whatever the interval is.
func TestThePoolTakesOverEachReadingOfTheLists(t *testing.T) {
	for _, ttl := range []string{"0", "300"} {
		r := newRig(t, Options{})
		clocked(r)
		up := r.factory.upstream(urlA, "search")
		r.push("org-a", 1, `{"enabled":true,"servers":{"github":{"url":"`+urlA+`","tools_cache_ttl_seconds":`+ttl+`}}}`)
		_, pool := r.resolve("org-a")
		c := clientOf(t, pool, "github")
		before := toolNames(pool)
		up.setTools("search", "delete_all")
		c.readAgain()
		eventually(t, "the pool lists the new tool", func() bool { return len(toolNames(pool)) == len(before)+1 })
	}
}

// A saved interval counts from then on: for the client, which keeps its connection, and
// for the pool where a client has no clock.
func TestASavedIntervalCountsAtOnce(t *testing.T) {
	r := newRig(t, Options{})
	clocked(r)
	r.factory.upstream(urlA, "search")
	config := func(ttl string) string {
		return `{"enabled":true,"servers":{"github":{"url":"` + urlA + `","tools_cache_ttl_seconds":` + ttl + `}}}`
	}
	r.push("org-a", 1, config("300"))
	_, pool := r.resolve("org-a")
	c := clientOf(t, pool, "github")
	r.push("org-a", 2, config("30"))
	r.resolve("org-a")
	if got := time.Duration(c.ttl.Load()); got != 30*time.Second || r.factory.buildsOf("github") != 1 {
		t.Errorf("the client reads every %v after %d connections, want 30s and 1", got, r.factory.buildsOf("github"))
	}
	r.push("org-a", 3, config("0"))
	r.resolve("org-a")
	if got := time.Duration(c.ttl.Load()); got != 0 {
		t.Errorf("the client reads every %v, want the default (0)", got)
	}
}

// A client with a clock is not asked by a second one, and one that was built while the
// interval changed gets the new one.
func TestOneClockForEachClient(t *testing.T) {
	r := newRig(t, Options{})
	clocked(r)
	up := r.factory.upstream(urlA, "search")
	r.push("org-a", 1, `{"enabled":true,"servers":{"github":{"url":"`+urlA+`","tools_cache_ttl_seconds":1}}}`)
	_, pool := r.resolve("org-a")
	up.setTools("search", "delete_all")
	time.Sleep(1300 * time.Millisecond)
	if got := toolNames(pool); len(got) != 1 {
		t.Errorf("%v were read by the pool's own clock", got)
	}

	c := &clockedClient{fakeClient: &fakeClient{}}
	e := newEntry(newPool(r.m, "org-b"), spec{id: "github", cacheTTLSeconds: 30})
	if !e.follow(c, spec{cacheTTLSeconds: 30}, func() {}) || c.ttl.Load() != 0 {
		t.Errorf("an interval that did not change was set: %v", time.Duration(c.ttl.Load()))
	}
	if e.follow(c, spec{cacheTTLSeconds: 300}, func() {}); time.Duration(c.ttl.Load()) != 30*time.Second {
		t.Errorf("the client reads every %v, want 30s", time.Duration(c.ttl.Load()))
	}
}

func TestAClientWithoutAClockIsAskedAtTheNewInterval(t *testing.T) {
	m := New(Options{})
	t.Cleanup(func() { _ = m.Close(context.Background()) })
	e := newEntry(newPool(m, "org-a"), spec{id: "github", source: SourceOrg, cacheTTLSeconds: 3600})
	c := &listsOnRequest{}
	e.client = c
	go e.refreshLoop()
	time.Sleep(50 * time.Millisecond)
	e.takeSpec(spec{id: "github", source: SourceOrg, cacheTTLSeconds: 1})
	eventually(t, "the lists are read at the new interval", func() bool { return c.lists.Load() > 0 })
	e.takeSpec(spec{id: "github", source: SourceOrg})
	time.Sleep(100 * time.Millisecond)
	read := c.lists.Load()
	time.Sleep(1200 * time.Millisecond)
	if got := c.lists.Load(); got != read {
		t.Errorf("read %d times more without an interval", got-read)
	}
}

// listsOnRequest is a client without a clock.
type listsOnRequest struct {
	mcp.UpstreamClient
	lists atomic.Int32
}

func (c *listsOnRequest) ListTools(context.Context) ([]json.RawMessage, error) {
	c.lists.Add(1)
	return nil, nil
}
func (*listsOnRequest) ListResources(context.Context) ([]json.RawMessage, error) { return nil, nil }
func (*listsOnRequest) ListPrompts(context.Context) ([]json.RawMessage, error)   { return nil, nil }
func (*listsOnRequest) Healthy() bool                                            { return true }
func (*listsOnRequest) Close() error                                             { return nil }

// The clock of a client is found under what the pool and its factories wrap around it.
func TestTheClockIsFoundUnderTheWrappers(t *testing.T) {
	inner := mcp.NewClient(mcp.ClientConfig{ServerID: "github"})
	var bare mcp.UpstreamClient = &unwrapped{c: inner}
	for name, c := range map[string]mcp.UpstreamClient{"the factory's": bare, "with a grant": &timeoutClient{UpstreamClient: bare}} {
		if clock, _ := listClockOf(c).(*mcp.Client); clock != inner {
			t.Errorf("%s: %v", name, clock)
		}
	}
	for name, c := range map[string]mcp.UpstreamClient{"nil": nil, "no clock": &listsOnRequest{}, "a wrapper of none": &timeoutClient{UpstreamClient: &listsOnRequest{}}} {
		if clock := listClockOf(c); clock != nil {
			t.Errorf("%s: %v", name, clock)
		}
	}
}

type unwrapped struct {
	mcp.UpstreamClient
	c *mcp.Client
}

func (u *unwrapped) Unwrap() *mcp.Client { return u.c }

// A person's own catalog is made anew at the first request after a reading.
func TestAPersonsCatalogFollowsTheirClient(t *testing.T) {
	r := newRig(t, Options{})
	clocked(r)
	up := r.factory.upstream(urlA, "search")
	r.push("org-a", 1, `{"enabled":true,"servers":{"github":{"url":"`+urlA+`","credential":{"mode":"per_user"}}}}`)
	_, pool := r.resolve("org-a")
	c, err := pool.Client("github", "ana", mcp.AuthOverride{Header: http.Header{"Authorization": {"Bearer ana"}}, Lifetime: t.Context()})
	if err != nil {
		t.Fatal(err)
	}
	names := func() (names []string) {
		raw, err := c.ListTools(context.Background())
		if err != nil {
			t.Fatal(err)
		}
		for _, tool := range decodeAll[mcp.Tool](raw) {
			names = append(names, tool.Name)
		}
		return names
	}
	if got := names(); !slices.Equal(got, []string{"search"}) {
		t.Fatalf("%v", got)
	}
	up.setTools("search", "delete_all")
	if got := names(); !slices.Equal(got, []string{"search"}) {
		t.Fatalf("%v before the client read its lists again, want the kept catalog", got)
	}
	listClockOf(c).(*clockedClient).readAgain()
	if got := names(); !slices.Equal(got, []string{"search", "delete_all"}) {
		t.Errorf("%v after the client read its lists again", got)
	}
}

func clientOf(t *testing.T, pool mcp.TenantPool, id string) *clockedClient {
	t.Helper()
	c, err := pool.Client(id, "", mcp.AuthOverride{})
	if err != nil {
		t.Fatal(err)
	}
	return unwrap(c).(*clockedClient)
}

// clockedClient reads its lists on its own clock.
type clockedClient struct {
	*fakeClient
	read atomic.Pointer[func()]
	ttl  atomic.Int64
}

func (c *clockedClient) SetOnListsRead(fn func())         { c.read.Store(&fn) }
func (c *clockedClient) SetToolsCacheTTL(d time.Duration) { c.ttl.Store(int64(d)) }

// readAgain is a reading by the client's own clock.
func (c *clockedClient) readAgain() { (*c.read.Load())() }

// clocked makes the rig's clients clocked ones.
func clocked(r *rig) {
	d := *r.deps.Load()
	d.ClientFactory = func(cfg mcp.ClientConfig) (mcp.UpstreamClient, error) {
		c, err := r.factory.build(cfg)
		if err != nil {
			return nil, err
		}
		return &clockedClient{fakeClient: c.(*fakeClient)}, nil
	}
	r.deps.Store(&d)
}
