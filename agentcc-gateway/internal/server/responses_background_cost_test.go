package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"maps"
	"math"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	ks "github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	keyscopeplugin "github.com/futureagi/agentcc-gateway/internal/plugins/keyscope"
	loggingplugin "github.com/futureagi/agentcc-gateway/internal/plugins/logging"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	costPrompt   = "a-prompt-that-is-kept-nowhere"
	costUsage    = `{"input_tokens":1000,"output_tokens":500,"total_tokens":1500}`
	costOfAnswer = 0.0075                                                             // costUsage at gpt-4o's prices
	costRequest  = `{"model":"gpt-4o","input":"` + costPrompt + `","user":"end-user"` // without its end
)

// costAnswer is a response as the provider gives it. Usage is null when empty.
func costAnswer(id, status, text, usage string) string {
	if usage == "" {
		usage = "null"
	}
	return `{"id":"` + id + `","object":"response","status":"` + status + `","model":"gpt-4o","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"` + text + `"}]}],"usage":` + usage + `}`
}

// costUpstream answers a background request "queued", or streams it to its
// end, and gives each poll the answer that is set. Other requests are answered
// at once, with the same usage.
type costUpstream struct {
	*httptest.Server
	mu     sync.Mutex
	answer string
	onPoll func()
	omit   string // left out of every answer
	atOnce bool   // has no work in the background: such a request gets its answer
}

func newCostUpstream(t *testing.T) *costUpstream {
	t.Helper()
	u := &costUpstream{answer: costAnswer("resp_bg", "completed", "the answer", costUsage)}
	u.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		w.Header().Set("Content-Type", "application/json")
		u.mu.Lock()
		omit, atOnce := u.omit, u.atOnce
		u.mu.Unlock()
		write := func(s string) { _, _ = io.WriteString(w, strings.ReplaceAll(s, omit, "")) }
		switch has := func(s string) bool { return strings.Contains(string(body), s) }; {
		case r.Method == http.MethodGet && !strings.HasPrefix(r.URL.Path, "/v1/responses/"):
			write(`{"data":[]}`)
		case r.Method == http.MethodGet:
			u.mu.Lock()
			answer, onPoll := u.answer, u.onPoll
			u.mu.Unlock()
			if onPoll != nil {
				onPoll()
			}
			write(answer)
		case has(`"background":true`) && has(`"stream":true`):
			w.Header().Set("Content-Type", "text/event-stream")
			write("event: response.created\ndata: {\"type\":\"response.created\",\"response\":" + costAnswer("resp_bg", "queued", "", "") + "}\n\n" +
				"event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":" + costAnswer("resp_bg", "completed", "the answer", costUsage) + "}\n\n")
		case has(`"background":true`) && atOnce:
			write(costAnswer("resp_bg", "completed", "the answer", costUsage))
		case has(`"background":true`):
			write(costAnswer("resp_bg", "queued", "", ""))
		default:
			write(costAnswer("resp_now", "completed", "the answer", costUsage))
		}
	}))
	t.Cleanup(u.Close)
	return u
}

func (u *costUpstream) set(answer string, onPoll func()) {
	u.mu.Lock()
	defer u.mu.Unlock()
	u.answer, u.onPoll = answer, onPoll
}

// costGateways are two gateways on one Redis, or one gateway twice without it,
// with every plugin that prices, counts or logs a request. They share what is
// counted, so that a second booking on either one shows.
type costGateways struct {
	t        *testing.T
	up       *costUpstream
	a, b     *Server
	payer    map[*Server]string // the token of the key that creates
	reader   map[*Server]string // the token of another key of the org
	keys     *auth.KeyStore     // the keys of a, the gateway that creates
	payerKey string             // the ID of the key that creates on a
	tracker  *budgetpkg.Tracker
	spend    *ks.Spend
	logs     *capcoreLogSink
	flusher  *loggingplugin.LogFlusher
	redis    redis.UniversalClient
	prefix   string // of all they store in redis
}

var costHeaders = map[string]string{"Content-Type": "application/json", "X-AgentCC-Metadata": `{"tag:env":"prod"}`}

var costKeyBudget = map[string]string{"budget_limit_usd": "1000", "budget_period": "monthly"}

func newCostGateways(t *testing.T, store string, org *tenant.OrgConfig) *costGateways {
	t.Helper()
	g := &costGateways{t: t, up: newCostUpstream(t), payer: map[*Server]string{}, reader: map[*Server]string{}, spend: ks.NewSpend(nil), logs: startCapcoreLogSink(t)}
	g.flusher = loggingplugin.NewLogFlusher(g.logs.URL, "", time.Hour, 100)
	level := config.BudgetLevelConfig{Limit: 1000}
	g.tracker = budgetpkg.NewTracker(config.BudgetsConfig{
		Enabled: true, Org: &level,
		Teams: map[string]config.BudgetLevelConfig{"core": level},
		Users: map[string]config.BudgetLevelConfig{"end-user": level},
		Keys:  map[string]config.BudgetLevelConfig{"payer": level},
		Tags:  map[string]config.BudgetLevelConfig{"env:prod": level},
	})
	var client *redisstate.Client
	prefix := "test:cost:"
	if store == "redis" {
		addr := os.Getenv("TEST_REDIS_ADDR")
		if addr == "" {
			t.Skip("TEST_REDIS_ADDR not set")
		}
		client, prefix = batchtest.RedisNamespace(t, addr)
		g.redis, g.prefix = client.Redis(), prefix
	}
	gateway := func() *Server {
		s, _ := newSharedStoreReplica(t, g.up.URL, client, prefix)
		if store == "folder" {
			root, err := statedir.Open(t.TempDir(), 1<<30)
			if err != nil {
				t.Fatal(err)
			}
			if err := s.UseStateDir(root); err != nil {
				t.Fatal(err)
			}
		}
		meta := map[string]string{"org_id": "alpha", "team": "core", "access_groups": "all"}
		for k, v := range costKeyBudget {
			meta[k] = v
		}
		key, token := s.keyStore.Create("payer", "owner", nil, nil, meta)
		if g.keys == nil {
			g.keys, g.payerKey = s.keyStore, key.ID
		}
		g.payer[s] = token
		_, g.reader[s] = s.keyStore.Create("reader", "reader", nil, nil, map[string]string{"org_id": "alpha"})
		s.TenantStore.Set("alpha", org)
		g.plugins(s)
		return s
	}
	g.a = gateway()
	g.b = g.a
	if store == "redis" {
		g.b = gateway()
	}
	return g
}

// plugins gives s the plugins of a shipped gateway, and more.
func (g *costGateways) plugins(s *Server, more ...pipeline.Plugin) {
	logger := loggingplugin.New(config.RequestLoggingConfig{Enabled: true}, s.TenantStore)
	logger.SetFlusher(g.flusher)
	s.handlers.engine = pipeline.NewEngine(append(more, authplugin.New(s.keyStore, true),
		costplugin.New(true, testModelDBPtr().Load, s.TenantStore, map[string]float64{"mine": 2}),
		budgetplugin.New(g.tracker, nil, true, s.TenantStore), keyscopeplugin.New(g.keys, g.spend), logger)...)
}

func (g *costGateways) create(s *Server, more string) *httptest.ResponseRecorder {
	g.t.Helper()
	w := doReplicaHTTP(s, "POST", "/v1/responses", g.payer[s], strings.NewReader(costRequest+more+`}`), costHeaders)
	if w.Code != http.StatusOK {
		g.t.Fatalf("create: %d %s", w.Code, w.Body)
	}
	return w
}

func (g *costGateways) get(s *Server, code int, contains string) {
	g.t.Helper()
	w := doReplicaHTTP(s, "GET", backgroundPath, g.reader[s], nil, nil)
	if w.Code != code || !strings.Contains(w.Body.String(), contains) {
		g.t.Fatalf("GET: %d %.300s, want %d with %q", w.Code, w.Body, code, contains)
	}
}

// wantBooked checks that every budget counted n answers.
func (g *costGateways) wantBooked(when string, n int) {
	g.t.Helper()
	want := float64(n) * costOfAnswer
	for level, key := range map[string]string{"org": "", "team": "core", "user": "end-user", "key": "payer", "tag": "env:prod"} {
		if got, _ := g.tracker.GetSpend(level, key); math.Abs(got-want) > 1e-9 {
			g.t.Errorf("%s: the %s budget %q counted %v, want %v", when, level, key, got, want)
		}
	}
	b, _ := ks.ParseBudget(costKeyBudget)
	if got := g.spend.Spent("alpha", g.payerKey, b, time.Now()); got != int64(math.Round(want*1e6)) {
		g.t.Errorf("%s: the key spent %d micros, want %v", when, got, want*1e6)
	}
}

// logged ends the log and returns its entries.
func (g *costGateways) logged() []map[string]any {
	g.t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	g.flusher.Close(ctx)
	g.logs.mu.Lock()
	defer g.logs.mu.Unlock()
	return append([]map[string]any(nil), g.logs.entries...)
}

func forEachCostStore(t *testing.T, test func(t *testing.T, store string)) {
	for _, store := range []string{"memory", "folder", "redis"} {
		t.Run(store, func(t *testing.T) { test(t, store) })
	}
}

func TestBackgroundCost_FirstReadOfTheAnswerBooksIt(t *testing.T) {
	forEachCostStore(t, func(t *testing.T, store string) {
		g := newCostGateways(t, store, ownProvider(backgroundOrgKey, nil))
		g.up.set(costAnswer("resp_bg", "in_progress", "", ""), nil)
		created := g.create(g.a, `,"background":true`)
		g.get(g.b, 200, "in_progress")
		g.wantBooked("while it runs", 0)
		g.up.set(costAnswer("resp_bg", "completed", "the answer", costUsage), nil)
		g.get(g.b, 200, "the answer")
		g.wantBooked("after the first GET", 1)
		g.get(g.a, 200, "the answer")
		g.get(g.b, 200, "the answer")
		g.wantBooked("after three GETs", 1)

		entries := g.logged()
		if len(entries) != 2 {
			t.Fatalf("%d log entries, want the request and its cost: %v", len(entries), entries)
		}
		first, late := entries[0], entries[1]
		if first["settles_request"] != nil || first["cost"] != 0.0 || first["cost_source"] != "unpriced" || first["cost_upstream"] != nil {
			t.Errorf("the request is logged as %v", first)
		}
		if late["settles_request"] != true || late["cost"] != costOfAnswer || late["total_tokens"] != 1500.0 || late["auth_key_id"] != g.payerKey {
			t.Errorf("the cost is logged as %v", late)
		}
		if first["timestamp"] != late["timestamp"] {
			t.Errorf("the cost is logged at %v, the request at %v", late["timestamp"], first["timestamp"])
		}
		if id := created.Header().Get("X-AgentCC-Request-Id"); id == "" || first["request_id"] != id || late["request_id"] != id {
			t.Errorf("logged under %v and %v, want %q", first["request_id"], late["request_id"], id)
		}
	})
}

// A background answer costs what the same answer costs at once.
func TestBackgroundCost_IsThePriceOfTheSameAnswerAtOnce(t *testing.T) {
	priced := ownProvider(backgroundOrgKey, nil)
	priced.CostTracking = &tenant.CostTrackingConfig{Enabled: true, CustomPricing: map[string]*tenant.CustomPricing{"gpt-4o": {InputPerMTok: 40, OutputPerMTok: 80}}}
	for name, tc := range map[string]struct {
		org   *tenant.OrgConfig
		model string
		omit  string
		cost  float64
	}{
		"list price":                    {ownProvider(backgroundOrgKey, nil), "gpt-4o", "", costOfAnswer},
		"the org's own price":           {priced, "gpt-4o", "", 0.08},
		"the price of an alias":         {ownProvider(backgroundOrgKey, nil), "mine", "", 2 * costOfAnswer},
		"an answer that names no model": {ownProvider(backgroundOrgKey, nil), "mine", `"model":"gpt-4o",`, 2 * costOfAnswer},
	} {
		t.Run(name, func(t *testing.T) {
			g := newCostGateways(t, "memory", tc.org)
			g.up.mu.Lock()
			g.up.omit = tc.omit
			g.up.mu.Unlock()
			g.a.handlers.accessGroupChecker = routing.NewAccessGroupChecker(config.AccessGroupsConfig{"all": {Models: []string{"gpt-4o"}, Aliases: map[string]string{"mine": "gpt-4o"}}})
			for _, more := range []string{"", `,"background":true`} {
				body := strings.Replace(costRequest, `"gpt-4o"`, `"`+tc.model+`"`, 1) + more + `}`
				if w := doReplicaHTTP(g.a, "POST", "/v1/responses", g.payer[g.a], strings.NewReader(body), costHeaders); w.Code != 200 {
					t.Fatalf("create: %d %s", w.Code, w.Body)
				}
			}
			g.get(g.a, 200, "the answer")
			entries := g.logged()
			if len(entries) != 3 {
				t.Fatalf("%d log entries, want 3", len(entries))
			}
			atOnce, late := entries[0], entries[2]
			if math.Abs(atOnce["cost"].(float64)-tc.cost) > 1e-9 {
				t.Errorf("control: the answer at once cost %v, want %v", atOnce["cost"], tc.cost)
			}
			for _, field := range []string{"cost", "cost_source", "model", "resolved_model", "provider", "prompt_tokens", "completion_tokens", "total_tokens", "auth_key_id", "user_id", "billing_mode", "credential_type", "status_code"} {
				if atOnce[field] != late[field] {
					t.Errorf("%s = %v, at once %v", field, late[field], atOnce[field])
				}
			}
		})
	}
}

// Only an internal key reads the gateway's own routes, and its requests are not
// logged, so the budgets show the price and the model.
func TestBackgroundCost_RoutedModelIsCountedLikeTheAnswerAtOnce(t *testing.T) {
	g := newCostGateways(t, "memory", ownProvider(backgroundOrgKey, nil))
	router, err := routing.NewConditionalRouter([]config.ConditionalRouteConfig{{
		Name: "mini", Condition: config.ConditionConfig{Field: "model", Op: "$eq", Value: "gpt-4o-mini"},
		Action: config.RouteActionConfig{Provider: "openai", ModelOverride: "gpt-4o"},
	}})
	if err != nil {
		t.Fatal(err)
	}
	g.a.handlers.conditionalRouter.Store(router)
	g.payer[g.a] = replicaOwnerToken
	send := func(more string) {
		t.Helper()
		w := doReplicaHTTP(g.a, "POST", "/v1/responses", replicaOwnerToken, strings.NewReader(strings.Replace(costRequest, "gpt-4o", "gpt-4o-mini", 1)+more+`}`), costHeaders)
		if w.Code != http.StatusOK {
			t.Fatalf("create: %d %s", w.Code, w.Body)
		}
	}
	send("")
	total, models := g.tracker.GetSpend("org", "")
	if total == 0 || models["gpt-4o"] != total {
		t.Fatalf("control: the answer at once counted %v, %v", total, models)
	}
	send(`,"background":true`)
	g.get(g.a, 200, "the answer")
	if both, models := g.tracker.GetSpend("org", ""); both != 2*total || models["gpt-4o"] != both {
		t.Errorf("both answers counted %v, %v, want twice %v", both, models, total)
	}
}

func TestBackgroundCost_LargeAnswerIsBookedOnce(t *testing.T) {
	g := newCostGateways(t, "redis", ownProvider(backgroundOrgKey, nil))
	large := strings.Repeat("A", 5<<20)
	g.up.set(costAnswer("resp_bg", "completed", large, costUsage), nil)
	g.create(g.a, `,"background":true`)
	for _, s := range []*Server{g.b, g.a, g.b} {
		g.get(s, 200, large)
	}
	g.wantBooked("after three GETs", 1)
	if n := len(g.logged()); n != 2 {
		t.Errorf("%d log entries, want 2", n)
	}
}

func TestBackgroundCost_ReadsAtTheSameTimeBookItOnce(t *testing.T) {
	forEachCostStore(t, func(t *testing.T, store string) {
		g := newCostGateways(t, store, ownProvider(backgroundOrgKey, nil))
		g.create(g.a, `,"background":true`)
		var polled, done sync.WaitGroup
		polled.Add(8)
		g.up.set(costAnswer("resp_bg", "completed", "the answer", costUsage), func() { polled.Done(); polled.Wait() })
		for i := range 8 {
			s := []*Server{g.a, g.b}[i%2]
			done.Go(func() {
				if w := doReplicaHTTP(s, "GET", backgroundPath, g.reader[s], nil, nil); w.Code != 200 || !strings.Contains(w.Body.String(), "the answer") {
					t.Errorf("GET: %d %s", w.Code, w.Body)
				}
			})
		}
		done.Wait()
		g.wantBooked("after eight GETs", 1)
	})
}

func TestBackgroundCost_EveryAnswerWithUsageIsBooked(t *testing.T) {
	for _, tc := range []struct {
		status, usage string
		booked        int
	}{{"failed", costUsage, 1}, {"cancelled", costUsage, 1}, {"incomplete", costUsage, 1}, {"failed", "", 0}} {
		t.Run(tc.status+" "+tc.usage, func(t *testing.T) {
			g := newCostGateways(t, "memory", ownProvider(backgroundOrgKey, nil))
			g.up.set(costAnswer("resp_bg", tc.status, "", tc.usage), nil)
			g.create(g.a, `,"background":true`)
			g.get(g.a, 200, tc.status)
			g.get(g.a, 200, tc.status)
			g.wantBooked("after the GETs", tc.booked)
		})
	}
}

func TestBackgroundCost_RefusedAnswerIsBookedOnce(t *testing.T) {
	g := newCostGateways(t, "memory", ownProvider(backgroundOrgKey, nil))
	g.create(g.a, `,"background":true`)
	g.plugins(g.a, blockingOutputCheck{})
	g.get(g.a, 403, "content_blocked")
	g.get(g.a, 403, "content_blocked")
	g.wantBooked("after two refused GETs", 1)
	g.plugins(g.a)
	g.get(g.a, 200, "the answer")
	g.wantBooked("after the answer", 1)
}

func TestBackgroundCost_CallerThatLeavesDoesNotStopTheBooking(t *testing.T) {
	forEachCostStore(t, func(t *testing.T, store string) {
		g := newCostGateways(t, store, ownProvider(backgroundOrgKey, nil))
		g.create(g.a, `,"background":true`)
		ctx, leave := context.WithCancel(t.Context())
		stored, err := g.b.handlers.responsesStore.GetErr("resp_bg", "alpha")
		if err != nil {
			t.Fatal(err)
		}
		leave()
		if err := g.b.handlers.bookBackgroundAnswer(ctx, stored, []byte(costAnswer("resp_bg", "completed", "the answer", costUsage))); err != nil {
			t.Fatal(err)
		}
		g.wantBooked("after the caller left", 1)
		g.get(g.a, 200, "the answer")
		g.wantBooked("after a GET", 1)
	})

	g := newCostGateways(t, "memory", ownProvider(backgroundOrgKey, nil))
	g.create(g.a, `,"background":true`)
	var booking context.Context
	g.a.handlers.engine = pipeline.NewEngine(failingBooking{during: func(ctx context.Context, _ *models.RequestContext) {
		if booking = ctx; ctx.Err() != nil {
			t.Errorf("the booking ran with a context that ended: %v", ctx.Err())
		}
	}})
	ctx, leave := context.WithCancel(t.Context())
	leave()
	if err := g.a.handlers.bookBackgroundAnswer(ctx, g.a.handlers.responsesStore.Get("resp_bg", "alpha"), []byte(costAnswer("resp_bg", "completed", "the answer", costUsage))); err != nil {
		t.Fatal(err)
	}
	if booking == nil {
		t.Fatal("nothing was booked")
	}
	if _, limited := booking.Deadline(); !limited {
		t.Error("the booking has no time limit")
	}
}

// failingBooking stands for a plugin whose store fails while a cost is booked.
type failingBooking struct {
	during func(context.Context, *models.RequestContext)
}

func (failingBooking) Name() string  { return "cost" }
func (failingBooking) Priority() int { return 1 }
func (failingBooking) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (p failingBooking) ProcessResponse(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if p.during != nil {
		p.during(ctx, rc)
	}
	return pipeline.ResultError(models.ErrInternal("the booking failed"))
}

func TestBackgroundCost_OnlyTheTakeCanHoldBackTheAnswer(t *testing.T) {
	g := newCostGateways(t, "redis", ownProvider(backgroundOrgKey, nil))
	created := g.create(g.a, `,"background":true`)
	keys, err := g.redis.Keys(t.Context(), g.prefix+"*{alpha:resp_bg}:resp").Result()
	if err != nil || len(keys) != 1 {
		t.Fatalf("records: %v, err=%v", keys, err)
	}
	record, aside := keys[0], keys[0]+":aside"
	answer := costAnswer("resp_bg", "completed", "the answer", costUsage)
	g.up.set(answer, func() { // from now on Redis answers each call for the record with an error
		if err := errors.Join(g.redis.Rename(t.Context(), record, aside).Err(), g.redis.Set(t.Context(), record, "text", time.Minute).Err()); err != nil {
			t.Error(err)
		}
	})
	g.get(g.b, 503, "error")
	g.wantBooked("after the take failed", 0)
	if err := g.redis.Rename(t.Context(), aside, record).Err(); err != nil {
		t.Fatal(err)
	}
	g.up.set(answer, nil)
	payer := g.redis.HGet(t.Context(), record, "payer").Val()

	logs, old := &largeLog{}, slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, nil)))
	t.Cleanup(func() { slog.SetDefault(old) })
	g.b.handlers.engine = pipeline.NewEngine(authplugin.New(g.b.keyStore, true), failingBooking{})
	g.get(g.b, 200, "the answer")
	logs.mu.Lock()
	defer logs.mu.Unlock()
	if text := logs.buf.String(); !strings.Contains(text, "level=ERROR") || !strings.Contains(text, created.Header().Get("X-AgentCC-Request-Id")) {
		t.Errorf("the failed booking is logged as %q", text)
	}
	if payer == "" || g.redis.HExists(t.Context(), record, "payer").Val() {
		t.Errorf("the payer was %q, and must be taken by the GET", payer)
	}
}

// A cost that the answer states is believed or not by whose provider served it.
func TestBackgroundCost_BookingKnowsWhoseProviderServed(t *testing.T) {
	for name, tc := range map[string]struct {
		org *tenant.OrgConfig
		own bool
	}{"the org's": {ownProvider(backgroundOrgKey, nil), true}, "the operator's": {&tenant.OrgConfig{}, false}} {
		t.Run(name, func(t *testing.T) {
			g := newCostGateways(t, "memory", tc.org)
			g.payer[g.a] = replicaOwnerToken // an internal key may use the operator's
			g.create(g.a, `,"background":true`)
			booked := false
			g.a.handlers.engine = pipeline.NewEngine(authplugin.New(g.a.keyStore, true), failingBooking{during: func(_ context.Context, rc *models.RequestContext) {
				if booked = true; rc.Provider != "openai" || orgInstanceServed(rc) != tc.own {
					t.Errorf("booked for provider %q, the org's own: %v, want %v", rc.Provider, orgInstanceServed(rc), tc.own)
				}
			}})
			g.get(g.a, 200, "the answer")
			if !booked {
				t.Error("nothing was booked")
			}
		})
	}
}

// A provider without work in the background answers at once. That is booked then, and
// not again by a client that polls.
func TestBackgroundCost_AnAnswerAtOnceIsBookedOnce(t *testing.T) {
	forEachCostStore(t, func(t *testing.T, store string) {
		g := newCostGateways(t, store, ownProvider(backgroundOrgKey, nil))
		g.up.mu.Lock()
		g.up.atOnce = true
		g.up.mu.Unlock()
		req := httptest.NewRequest("POST", "/v1/responses", strings.NewReader(costRequest+`,"background":true}`))
		req.Header.Set("Authorization", "Bearer "+g.payer[g.a])
		for k, v := range costHeaders {
			req.Header.Set(k, v)
		}
		w := httptest.NewRecorder()
		g.a.httpServer.Handler.ServeHTTP(w, req)
		if w.Code != http.StatusOK || w.Header().Get("X-AgentCC-Background-Fallback") != "synchronous" {
			t.Fatalf("answer = %d, headers %v", w.Code, w.Header())
		}
		g.wantBooked("after the answer", 1)
		g.get(g.b, 200, "resp_bg")
		g.get(g.b, 200, "resp_bg")
		g.wantBooked("after two GETs", 1)
	})
}

// A stream is priced from its own last event.
func TestBackgroundCost_FinishedStreamIsNotBookedAgain(t *testing.T) {
	streamTo := func(ctx context.Context, g *costGateways, client http.ResponseWriter) {
		req := httptest.NewRequestWithContext(ctx, "POST", "/v1/responses", strings.NewReader(costRequest+`,"background":true,"stream":true}`))
		req.Header.Set("Authorization", "Bearer "+g.payer[g.a])
		for k, v := range costHeaders {
			req.Header.Set(k, v)
		}
		g.a.httpServer.Handler.ServeHTTP(client, req)
	}
	for name, client := range map[string]func(leave context.CancelFunc) http.ResponseWriter{
		"the client stays": func(context.CancelFunc) http.ResponseWriter { return httptest.NewRecorder() },
		"the client leaves after the last event": func(leave context.CancelFunc) http.ResponseWriter {
			return &leavingClient{ResponseRecorder: httptest.NewRecorder(), leave: leave, readsLast: true}
		},
		"the client leaves before the last event": func(leave context.CancelFunc) http.ResponseWriter {
			return &leavingClient{ResponseRecorder: httptest.NewRecorder(), leave: leave}
		},
	} {
		t.Run(name, func(t *testing.T) {
			forEachCostStore(t, func(t *testing.T, store string) {
				g := newCostGateways(t, store, ownProvider(backgroundOrgKey, nil))
				ctx, leave := context.WithCancel(t.Context())
				defer leave()
				streamTo(ctx, g, client(leave))
				g.wantBooked("after the stream", 1)
				g.get(g.b, 200, "resp_bg")
				g.wantBooked("after a GET", 1)
				if n := len(g.logged()); n != 1 {
					t.Errorf("%d log entries, want the request's own", n)
				}
			})
		})
	}
}

func TestBackgroundCost_PrepaidCreditIsNeverCharged(t *testing.T) {
	for field, value := range map[string]string{"billing_mode": "managed", "key_type": "managed"} {
		t.Run(field, func(t *testing.T) {
			g := newCostGateways(t, "memory", ownProvider(backgroundOrgKey, nil))
			payer, _ := json.Marshal(responsePayer{RequestID: "req-managed", Provider: "openai", Model: "gpt-4o",
				Metadata: map[string]string{"org_id": "alpha", tenant.MetadataKeyOrgID: "alpha", "auth_key_id": g.payerKey, "auth_key_name": "payer", field: value}})
			store := g.a.handlers.responsesStore
			if _, err := store.PutBackgroundErr("resp_bg", "alpha", "", "openai", []byte("{}"), payer, func(context.Context) ([]byte, error) { return nil, nil }); err != nil {
				t.Fatal(err)
			}
			logs, old := &largeLog{}, slog.Default()
			slog.SetDefault(slog.New(slog.NewTextHandler(logs, nil)))
			t.Cleanup(func() { slog.SetDefault(old) })
			if err := g.a.handlers.bookBackgroundAnswer(t.Context(), store.Get("resp_bg", "alpha"), []byte(costAnswer("resp_bg", "completed", "the answer", costUsage))); err != nil {
				t.Fatal(err)
			}
			g.wantBooked("after the answer", 0)
			if n := len(g.logged()); n != 0 {
				t.Errorf("%d log entries, want none", n)
			}
			logs.mu.Lock()
			defer logs.mu.Unlock()
			if text := logs.buf.String(); !strings.Contains(text, "level=ERROR") || !strings.Contains(text, "req-managed") {
				t.Errorf("the refusal is logged as %q", text)
			}
		})
	}
}

func TestBackgroundCost_RevokedKeyStillPays(t *testing.T) {
	g := newCostGateways(t, "memory", ownProvider(backgroundOrgKey, nil))
	g.create(g.a, `,"background":true`)
	if !g.keys.Revoke(g.payerKey) {
		t.Fatal("the key was not revoked")
	}
	g.get(g.b, 200, "the answer")
	g.wantBooked("after the answer", 1)
	entries := g.logged()
	if len(entries) != 2 || entries[1]["settles_request"] != true || entries[1]["auth_key_id"] != g.payerKey {
		t.Errorf("log entries = %v, want the request and its cost, for the key that was revoked", entries)
	}
}

func TestBackgroundCost_PayerHoldsNoSecretAndNoPrompt(t *testing.T) {
	g := newCostGateways(t, "redis", ownProvider(backgroundOrgKey, nil))
	w := doReplicaHTTP(g.a, "POST", "/v1/responses", g.payer[g.a], strings.NewReader(costRequest+`,"background":true,"instructions":"`+costPrompt+`","metadata":{"note":"`+costPrompt+`"}}`),
		map[string]string{"Content-Type": "application/json", "X-AgentCC-Metadata": `{"note":"` + costPrompt + `","settles_request":"true"}`})
	if w.Code != 200 {
		t.Fatalf("create: %d %s", w.Code, w.Body)
	}
	keys, err := g.redis.Keys(t.Context(), g.prefix+"*{alpha:resp_bg}:resp").Result()
	if err != nil || len(keys) != 1 {
		t.Fatalf("records: %v, err=%v", keys, err)
	}
	payer := g.redis.HGet(t.Context(), keys[0], "payer").Val()
	if !strings.Contains(payer, g.payerKey) {
		t.Errorf("payer = %s, want the key's ID %s", payer, g.payerKey)
	}
	for what, secret := range map[string]string{"the prompt": costPrompt, "the caller's key": g.payer[g.a], "the provider key": backgroundOrgKey, "a mark the caller sent": "settles"} {
		if bytes.Contains([]byte(payer), []byte(secret)) {
			t.Errorf("the payer holds %s: %s", what, payer)
		}
	}
	if entries := g.logged(); len(entries) != 1 || entries[0]["settles_request"] != nil {
		t.Errorf("the caller's metadata marked its request: %v", entries)
	}
}

func TestBackgroundCost_CountsAgainstTheOrgsBudget(t *testing.T) {
	org := ownProvider(backgroundOrgKey, nil)
	org.Budgets = &tenant.BudgetsConfig{Enabled: true, OrgLimit: costOfAnswer / 2, OrgPeriod: "monthly", HardLimit: true}
	g := newCostGateways(t, "memory", org)
	g.create(g.a, `,"background":true`)
	g.create(g.a, `,"background":true`)
	g.get(g.a, 200, "the answer")
	w := doReplicaHTTP(g.a, "POST", "/v1/responses", g.payer[g.a], strings.NewReader(costRequest+`,"background":true}`), costHeaders)
	if w.Code == 200 || !strings.Contains(w.Body.String(), "budget") {
		t.Errorf("a request after the budget is used up: %d %s", w.Code, w.Body)
	}
}

// maximumProbe sees the requests that the cost plugin sees.
type maximumProbe struct {
	late    atomic.Int32
	maximum atomic.Bool
}

func (*maximumProbe) Name() string  { return "cost" }
func (*maximumProbe) Priority() int { return 900 }
func (*maximumProbe) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (p *maximumProbe) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if rc.Flags.SettlesRequest {
		p.late.Add(1)
	}
	if rc.Billing.Maximum != nil {
		p.maximum.Store(true)
	}
	return pipeline.ResultContinue()
}

// The cost that is booked later has no maximum and takes nothing of a run: only
// chat calls count in one.
func TestBackgroundCost_TakesNothingOfARun(t *testing.T) {
	g := newCostGateways(t, "redis", ownProvider(backgroundOrgKey, nil))
	prefix := "test:cost-run:" + t.Name() + ":"
	store := redisstate.NewAgentBudgetStore(r7AgentRedis(t, prefix), prefix)
	caps := agentbudget.New(agentbudget.Deps{Store: store, Settings: agentbudget.Settings{HoldTTL: time.Minute, ReserveDefaultOutputTokens: 4096}})
	seen := &maximumProbe{}
	for _, s := range []*Server{g.a, g.b} {
		g.plugins(s, caps, seen)
	}
	headers := maps.Clone(costHeaders)
	headers["x-agentcc-run-id"] = "bg"
	w := doReplicaHTTP(g.a, "POST", "/v1/responses", g.payer[g.a], strings.NewReader(costRequest+`,"background":true}`), headers)
	if w.Code != http.StatusOK {
		t.Fatalf("create: %d %s", w.Code, w.Body)
	}
	g.get(g.b, 200, "the answer")
	g.wantBooked("after the GET", 1)
	st, err := store.Peek(context.Background(), "alpha", "bg")
	if err != nil || st.HeldMicros != 0 || st.SpentMicros != 0 {
		t.Errorf("run %+v (%v), want nothing held or spent", st, err)
	}
	if seen.late.Load() != 1 || seen.maximum.Load() {
		t.Errorf("the late cost was seen %d times, with a maximum: %v; want once and none", seen.late.Load(), seen.maximum.Load())
	}
}
