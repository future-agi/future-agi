package alerting

import (
	"context"
	"fmt"
	"io"
	"net"
	"os"
	"strconv"
	"sync"
	"testing"
	"time"

	alertpkg "github.com/futureagi/agentcc-gateway/internal/alerting"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const testSharedInterval = 200 * time.Millisecond

// gateways are several gateways of one install, on the test Redis
// (TEST_REDIS_ADDR, TEST_REDIS_DB). Every request is of org-a.
type gateways struct {
	t      *testing.T
	prefix string
	hook   *bodyRecorder
	all    []*gateway
}

type gateway struct {
	*Plugin
	store *tenant.Store
	t     *testing.T
	g     *gateways
}

func testRedis(t *testing.T, addr string) *redisstate.Client {
	t.Helper()
	db, _ := strconv.Atoi(os.Getenv("TEST_REDIS_DB"))
	client, err := redisstate.NewClient(redisstate.Config{Address: addr, DB: db, Timeout: 2 * time.Second})
	if err != nil {
		t.Fatalf("test Redis: %v", err)
	}
	t.Cleanup(func() { client.Close() })
	return client
}

func newGateways(t *testing.T) *gateways {
	t.Helper()
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	g := &gateways{t: t, prefix: fmt.Sprintf("test:alerts:%d:", time.Now().UnixNano()), hook: newBodyRecorder(t)}
	rdb := testRedis(t, addr).Redis()
	t.Cleanup(func() {
		ctx := context.Background()
		for iter := rdb.Scan(ctx, 0, g.prefix+"*", 1000).Iterator(); iter.Next(ctx); {
			rdb.Del(ctx, iter.Val())
		}
	})
	return g
}

func (g *gateways) startAt(addr, rule string) *gateway {
	g.t.Helper()
	client := testRedis(g.t, addr)
	client.SetCooldown(testSharedInterval)
	store := tenant.NewStore()
	gw := &gateway{store: store, t: g.t, g: g, Plugin: New(nil, false, store, egressGuard(g.t, g.hook.hostPort()))}
	gw.push(rule, true)
	gw.WatchShared(redisstate.NewAlertCounts(client, g.prefix, testSharedInterval))
	g.all = append(g.all, gw)
	return gw
}

func (g *gateways) start(rule string) *gateway { return g.startAt(os.Getenv("TEST_REDIS_ADDR"), rule) }

// alerts is how many alerts were sent: the rule has one channel.
func (g *gateways) alerts() int { return len(g.hook.Bodies()) }

func (g *gateways) stop() {
	g.t.Helper()
	for _, gw := range g.all {
		settle(g.t, gw.Plugin)
	}
}

func (g *gateways) none(what string) {
	g.t.Helper()
	if n := g.alerts(); n != 0 {
		g.t.Fatalf("%d alerts %s: %v", n, what, g.hook.Bodies())
	}
}

func (gw *gateway) push(rule string, enabled bool) {
	cfg := r7OrgAlerting(gw.t, rule, gw.g.hook.srv.URL, gw.g.hook.srv.URL)
	cfg.Alerting.Rules[0].Channels = []string{"hook"}
	cfg.Alerting.Enabled = enabled
	gw.store.Set("org-a", cfg)
	gw.InvalidateOrg("org-a")
}

func (gw *gateway) begin() *models.RequestContext {
	rc := newTestRC()
	rc.Metadata[tenant.MetadataKeyOrgID] = "org-a"
	gw.ProcessRequest(gw.t.Context(), rc)
	return rc
}

func (gw *gateway) request() { gw.ProcessResponse(gw.t.Context(), gw.begin()) }

// serve sends a request to gw every 50 ms for as long as d.
func (gw *gateway) serve(d time.Duration) {
	for end := time.Now().Add(d); time.Now().Before(end); time.Sleep(50 * time.Millisecond) {
		gw.request()
	}
}

func quietRule(condition string, threshold int, window, cooldown string) string {
	return fmt.Sprintf(`{"name":"too little","metric":"request_count","condition":%q,"threshold":%d,"window":%q,"cooldown":%q}`,
		condition, threshold, window, cooldown)
}

var noneIn2s = quietRule("<", 1, "2s", "1h")

func TestSharedStoppedTrafficIsReportedOnceByOneGateway(t *testing.T) {
	g := newGateways(t)
	started := time.Now()
	a, b := g.start(noneIn2s), g.start(noneIn2s)
	g.start(noneIn2s)
	waitFor(t, "the alert", func() bool { return g.alerts() > 0 })
	if waited := time.Since(started); waited < 2*time.Second {
		t.Fatalf("alerted after %v, before a whole window was counted", waited)
	}
	// A saved setting rebuilds the rules, and the pause goes on.
	a.push(noneIn2s, true)
	time.Sleep(3 * time.Second)
	b.request() // ends the pause
	time.Sleep(time.Second)
	g.stop()
	if n := g.alerts(); n != 1 {
		t.Fatalf("three gateways sent %d alerts for one pause, want 1", n)
	}
}

func TestSharedAnIdleGatewayDoesNotReportWhileAnotherWorks(t *testing.T) {
	g := newGateways(t)
	g.start(noneIn2s)
	busy := g.start(noneIn2s)
	busy.serve(6 * time.Second)
	g.none("while one of two gateways had traffic")
	waitFor(t, "the alert after the traffic stopped", func() bool { return g.alerts() == 1 })
	g.stop()
}

func TestSharedCountsOfAllGatewaysAddUp(t *testing.T) {
	g := newGateways(t)
	// 60 requests in 3 s go to each gateway, about 120 to both.
	rule := quietRule("<", 75, "3s", "1h")
	a, b := g.start(rule), g.start(rule)
	var wg sync.WaitGroup
	for _, gw := range []*gateway{a, b} {
		wg.Go(func() { gw.serve(8 * time.Second) })
	}
	wg.Wait()
	g.none("though both gateways together had enough requests")
	a.serve(5 * time.Second)
	waitFor(t, "the alert after half of the traffic stopped", func() bool { return g.alerts() == 1 })
	g.stop()
}

func TestSharedARequestInProgressOnAnotherGatewayIsTraffic(t *testing.T) {
	g := newGateways(t)
	g.start(noneIn2s)
	busy := g.start(noneIn2s)
	rc := busy.begin()
	time.Sleep(5 * time.Second)
	g.none("while a request was running")
	busy.ProcessResponse(t.Context(), rc)
	waitFor(t, "the alert after the request", func() bool { return g.alerts() == 1 })
	g.stop()
}

func TestSharedWithoutACooldownOncePerWindow(t *testing.T) {
	g := newGateways(t)
	rule := quietRule("<", 1, "1s", "0s")
	started := time.Now()
	g.start(rule)
	g.start(rule)
	waitFor(t, "three alerts", func() bool { return g.alerts() >= 3 })
	g.stop()
	if n, windows := g.alerts(), int(time.Since(started)/time.Second); n > windows {
		t.Fatalf("%d alerts in %d windows", n, windows)
	}
}

func TestSharedCountsStartAnewAfterAlertingWasOff(t *testing.T) {
	g := newGateways(t)
	rule := quietRule("<", 1, "4s", "1h")
	a, b := g.start(rule), g.start(rule)
	a.serve(3 * time.Second)
	for _, gw := range g.all {
		gw.push(rule, false)
	}
	b.serve(3 * time.Second)
	for _, gw := range g.all {
		gw.push(rule, true)
	}
	on := time.Now()
	waitFor(t, "the alert", func() bool { return g.alerts() == 1 })
	if waited := time.Since(on); waited < 4*time.Second {
		t.Fatalf("alerted %v after alerting was switched on, before a whole window was counted", waited)
	}
	g.stop()
}

// A rule that starts to count anew keeps its cooldown.
func TestSharedCooldownOutlivesTheCounts(t *testing.T) {
	for _, c := range []struct{ name, before, after string }{
		{"alerting off and on", "2s", "2s"},
		{"another window", "3s", "2s"},
	} {
		t.Run(c.name, func(t *testing.T) {
			t.Parallel()
			g := newGateways(t)
			started := time.Now()
			gw := g.start(quietRule("<", 1, c.before, "1h"))
			waitFor(t, "the alert", func() bool { return g.alerts() == 1 })
			first := time.Since(started)
			if c.before == c.after {
				gw.push(quietRule("<", 1, c.before, "1h"), false)
				time.Sleep(time.Second)
			}
			gw.push(quietRule("<", 1, c.after, "1h"), true)
			time.Sleep(2 * first)
			g.stop()
			if n := g.alerts(); n != 1 {
				t.Fatalf("%d alerts inside one cooldown, want 1", n)
			}
		})
	}
}

// The operator's rules, from the config file, count the requests of every org.
func TestSharedOperatorRules(t *testing.T) {
	g := newGateways(t)
	var all []*Plugin
	for range 2 {
		manager := alertpkg.NewManager(config.AlertingConfig{
			Channels: []config.AlertChannelConfig{{Name: "hook", Type: "webhook", URL: g.hook.srv.URL}},
			Rules: []config.AlertRuleConfig{
				{Name: "none", Metric: "request_count", Condition: "<", Threshold: 1, Window: 2 * time.Second, Cooldown: time.Hour, Channels: []string{"hook"}},
				{Name: "some", Metric: "request_count", Condition: ">=", Threshold: 1, Window: 2 * time.Second, Cooldown: time.Hour, Channels: []string{"other"}},
			},
		})
		p := New(manager, true, tenant.NewStore(), nil)
		p.WatchShared(redisstate.NewAlertCounts(testRedis(t, os.Getenv("TEST_REDIS_ADDR")), g.prefix, testSharedInterval))
		all = append(all, p)
	}
	for end := time.Now().Add(5 * time.Second); time.Now().Before(end); time.Sleep(50 * time.Millisecond) {
		rc := newTestRC()
		all[0].ProcessRequest(t.Context(), rc)
		all[0].ProcessResponse(t.Context(), rc)
	}
	g.none("while one of two gateways had traffic")
	waitFor(t, "the alert", func() bool { return g.alerts() > 0 })
	time.Sleep(2 * time.Second)
	for _, p := range all {
		settle(t, p)
	}
	if n := g.alerts(); n != 1 {
		t.Fatalf("two gateways sent %d alerts, want 1", n)
	}
}

func TestSharedAStoppingGatewayReportsNoPause(t *testing.T) {
	g := newGateways(t)
	gw := g.start(noneIn2s)
	rc := gw.begin()
	gw.StopQuiet()
	gw.ProcessResponse(t.Context(), rc)
	time.Sleep(4 * time.Second)
	g.stop()
	g.none("from a gateway that is stopping")
	next := g.start(noneIn2s)
	waitFor(t, "the alert of the next gateway", func() bool { return g.alerts() == 1 })
	settle(t, next.Plugin)
}

// cutProxy is a way to the test Redis that can be closed.
type cutProxy struct {
	net.Listener
	mu    sync.Mutex
	cut   bool
	conns []net.Conn
}

func newCutProxy(t *testing.T) *cutProxy {
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	p := &cutProxy{Listener: l}
	t.Cleanup(func() { l.Close(); p.set(true) })
	go func() {
		for {
			in, err := l.Accept()
			if err != nil {
				return
			}
			out, err := net.Dial("tcp", os.Getenv("TEST_REDIS_ADDR"))
			p.mu.Lock()
			if err != nil || p.cut {
				in.Close()
				if out != nil {
					out.Close()
				}
			} else {
				p.conns = append(p.conns, in, out)
				go io.Copy(in, out)
				go io.Copy(out, in)
			}
			p.mu.Unlock()
		}
	}()
	return p
}

func (p *cutProxy) set(cut bool) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.cut = cut
	if cut {
		for _, c := range p.conns {
			c.Close()
		}
		p.conns = nil
	}
}

// The gateway with all the traffic loses Redis for a moment: the other one must
// not take the missing counts for silence.
func TestSharedCountsWaitForAGatewayThatLostRedis(t *testing.T) {
	g := newGateways(t)
	rule := quietRule("<", 15, "2s", "1h") // 40 requests come in 2 s
	proxy := newCutProxy(t)
	g.start(rule)
	busy := g.startAt(proxy.Addr().String(), rule)
	busy.serve(5 * time.Second)
	proxy.set(true)
	busy.serve(700 * time.Millisecond)
	proxy.set(false)
	busy.serve(4 * time.Second)
	g.none("while one gateway had no Redis for less than a second")
	waitFor(t, "the alert after the traffic stopped", func() bool { return g.alerts() == 1 })
	g.stop()
}

func TestSharedRulesAreSilentWithoutRedis(t *testing.T) {
	g := newGateways(t)
	proxy := newCutProxy(t)
	gw := g.startAt(proxy.Addr().String(), noneIn2s)
	gw.request()
	proxy.set(true)
	time.Sleep(4 * time.Second)
	started := time.Now()
	gw.request()
	if took := time.Since(started); took > time.Second {
		t.Errorf("a request waited %v for the alert counts", took)
	}
	g.none("without Redis")
	proxy.set(false)
	waitFor(t, "the alert once Redis is back", func() bool { return g.alerts() == 1 })
	g.stop()
}
