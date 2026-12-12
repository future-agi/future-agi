package connectortriggers

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

type subscriptionMemory struct {
	mu               sync.Mutex
	rows             map[string][]byte
	fail, failCommit bool
}

func (m *subscriptionMemory) Load(_ context.Context, org string) ([]byte, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.fail {
		return nil, errors.New("synthetic store failure")
	}
	return bytes.Clone(m.rows[org]), nil
}
func (m *subscriptionMemory) CompareSwap(_ context.Context, org string, old, next []byte) (bool, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.fail || m.failCommit {
		return false, errors.New("synthetic store failure")
	}
	if !bytes.Equal(m.rows[org], old) {
		return false, nil
	}
	m.rows[org] = bytes.Clone(next)
	return true, nil
}

type subscriptionCodec struct{ fail bool }

func (c *subscriptionCodec) Seal(purpose string, raw []byte, ttl time.Duration) (string, error) {
	if c.fail || purpose != "connector_trigger" || ttl <= 0 {
		return "", errors.New("synthetic sealing failure")
	}
	// An intentionally transparent test double, NOT production encryption.
	return string(raw), nil
}
func (c *subscriptionCodec) Open(purpose, token string) ([]byte, error) {
	if c.fail || purpose != "connector_trigger" {
		return nil, errors.New("synthetic opening failure")
	}
	return []byte(token), nil
}

type subscriptionResolver struct {
	active, personal bool
	owner            string
	err              error
	uncited          bool
}

func (r *subscriptionResolver) Resolve(_ context.Context, scope Scope, connector, event, id string) (Binding, error) {
	if r.err != nil {
		return Binding{}, r.err
	}
	prefix := ""
	e := manifest.TriggerEvent{Event: "issue.created", Description: "Synthetic event", Delivery: "webhook",
		Signature:    manifest.TriggerSignature{Scheme: "hmac-sha256", Header: "X-Fixture", Prefix: &prefix, Format: "raw"},
		Payload:      manifest.TriggerPayload{EventIDPointer: "/id", EventTypePointer: "/type"},
		FilterSchema: json.RawMessage(`{"type":"object","properties":{"/team":{"type":"string","enum":["alpha","beta"]},"/count":{"type":"integer"},"/nullable":{"type":"null"}},"additionalProperties":false}`)}
	for _, fact := range []string{"event", "description", "delivery", "signature.scheme", "signature.header", "signature.prefix", "signature.format", "payload.eventIdPointer", "payload.eventTypePointer", "filterSchema"} {
		e.Sources = append(e.Sources, manifest.Source{Fact: fact, URL: "https://fixture.example/webhooks", FetchedAt: "2026-01-01"})
	}
	if r.uncited {
		e.Sources = nil
	}
	return Binding{Endpoint: Endpoint{Org: scope.Org, Account: "account", ConnectorID: connector, ProviderID: "fixture", ID: "endpoint", KeyEpoch: "epoch", Event: event},
		Agent: scope.Agent, Owner: r.owner, Personal: r.personal, Active: r.active,
		Destination: "https://receiver.example/run", SecretRef: "fixture-ref-" + id,
		App:               &manifest.App{ID: "fixture", Vendor: manifest.Vendor{Domains: []string{"fixture.example"}}},
		Provider:          &manifest.Provider{App: "fixture", ID: "fixture", Triggers: &manifest.Triggers{Events: []manifest.TriggerEvent{e}}},
		AdapterAuthorized: func(e manifest.TriggerEvent) bool { return e.Delivery == "webhook" }}, nil
}

func subscriptionFixture() (*Service, *subscriptionMemory, *subscriptionResolver, *subscriptionCodec, Scope) {
	store := &subscriptionMemory{rows: map[string][]byte{}}
	resolver, codec := &subscriptionResolver{active: true}, &subscriptionCodec{}
	service := &Service{Store: store, Resolver: resolver, Codec: codec, Now: func() time.Time { return time.Date(2026, 1, 2, 3, 4, 5, 0, time.UTC) }}
	return service, store, resolver, codec, Scope{Org: "org-a", Agent: "agent-a", Actor: "user-a"}
}
func subscriptionError(t *testing.T, err error, status int, code string) {
	t.Helper()
	var e *Error
	if !errors.As(err, &e) || e.Status != status || e.Code != code {
		t.Fatalf("error=%v, want %d %s", err, status, code)
	}
}
func createSubscription(t *testing.T, service *Service, scope Scope, filter string) Subscription {
	t.Helper()
	body := `{"connectorId":"connection","event":"issue.created"`
	if filter != "" {
		body += `,"filter":` + filter
	}
	sub, err := service.Create(context.Background(), scope, []byte(body+`}`))
	if err != nil {
		t.Fatal(err)
	}
	return sub
}
func fixtureVerified(id, data string) VerifiedEvent {
	digest := sha256.Sum256([]byte(data))
	return VerifiedEvent{ID: id, Digest: hex.EncodeToString(digest[:]), Envelope: []byte(`{"event":"issue.created","connectorId":"connection","occurredAt":"2026-01-02T03:04:05Z","data":` + data + `}`)}
}
func fixtureEndpoint(scope Scope) Endpoint {
	return Endpoint{Org: scope.Org, Account: "account", ConnectorID: "connection", ProviderID: "fixture", ID: "endpoint", KeyEpoch: "epoch", Event: "issue.created"}
}

func TestTriggerWorkspaceContract(t *testing.T) {
	s, _, _, _, scope := subscriptionFixture()
	ctx := context.Background()
	rows, err := s.List(ctx, scope)
	if err != nil || rows == nil || len(rows) != 0 {
		t.Fatalf("empty collection=%v %v", rows, err)
	}
	sub := createSubscription(t, s, scope, `{"/team":"alpha"}`)
	raw, _ := json.Marshal(sub)
	var dto map[string]any
	if err := json.Unmarshal(raw, &dto); err != nil {
		t.Fatal(err)
	}
	if len(dto) != 6 || dto["enabled"] != true || dto["connectorId"] != "connection" || dto["event"] != "issue.created" || dto["id"] == "" || dto["createdAt"] != "2026-01-02T03:04:05Z" {
		t.Fatalf("unexpected DTO: %s", raw)
	}
	for _, key := range []string{"org", "agent", "secretRef", "destination", "version", "binding"} {
		if _, exists := dto[key]; exists {
			t.Fatalf("internal field exposed: %s", raw)
		}
	}
	updated, err := s.Patch(ctx, scope, sub.ID, []byte(`{"enabled":false,"filter":{}}`))
	if err != nil || updated.Enabled || len(updated.Filter) != 0 {
		t.Fatalf("patch=%+v %v", updated, err)
	}
	rows, err = s.List(ctx, scope)
	if err != nil || len(rows) != 1 || rows[0].Enabled || len(rows[0].Filter) != 0 {
		t.Fatalf("persisted patch=%+v %v", rows, err)
	}
	if err := s.Delete(ctx, scope, sub.ID); err != nil {
		t.Fatal(err)
	}
	_, err = s.Get(ctx, scope, sub.ID)
	subscriptionError(t, err, 404, "trigger_not_found")
}

func TestTriggerSubscriptionValidation(t *testing.T) {
	ctx := context.Background()
	for _, body := range []string{`null`, `{}`, `{"connectorId":"connection","event":"issue.created","org":"other"}`, `{"connectorId":null,"event":"issue.created"}`, `{"connectorId":"connection","event":"issue.created","filter":null}`, `{"connectorId":"connection","event":"issue.created"} {}`} {
		s, _, _, _, scope := subscriptionFixture()
		if _, err := s.Create(ctx, scope, []byte(body)); err == nil {
			t.Fatalf("accepted invalid body %s", body)
		}
	}
	for _, filter := range []string{`[]`, `{"/unknown":1}`, `{"/team":"gamma"}`, `{"/count":1.5}`, `{"/team":{}}`, `{"/count":1e99999999}`} {
		s, _, _, _, scope := subscriptionFixture()
		_, err := s.Create(ctx, scope, []byte(`{"connectorId":"connection","event":"issue.created","filter":`+filter+`}`))
		subscriptionError(t, err, 400, "filter_invalid")
	}
	s, _, resolver, _, scope := subscriptionFixture()
	sub := createSubscription(t, s, scope, `{"/count":9007199254740993}`)
	for _, patch := range []string{`{}`, `null`, `{"enabled":null}`, `{"enabled":"false"}`, `{"enabled|filter":true}`, `{"enabled":null,"enabled":true}`, `{"enabled":false,"enabled":true}`, `{"filter":null}`, `{"destination":"https://other.example"}`, `{"filter":{"/team":"gamma"},"enabled":false}`} {
		if _, err := s.Patch(ctx, scope, sub.ID, []byte(patch)); err == nil {
			t.Fatalf("accepted patch %s", patch)
		}
		got, err := s.Get(ctx, scope, sub.ID)
		if err != nil || !got.Enabled || fmt.Sprint(got.Filter["/count"]) != "9007199254740993" {
			t.Fatalf("failed patch mutated subscription: %+v %v", got, err)
		}
	}
	resolver.active = false
	_, err := s.Create(ctx, scope, []byte(`{"connectorId":"connection","event":"issue.created"}`))
	subscriptionError(t, err, 409, "connector_not_connected")
	// Disabling and deleting must remain possible after connection revocation.
	if _, err := s.Patch(ctx, scope, sub.ID, []byte(`{"enabled":false}`)); err != nil {
		t.Fatal(err)
	}
	resolver.active = true
	_, err = s.Create(ctx, scope, []byte(`{"connectorId":"connection","event":"unknown"}`))
	subscriptionError(t, err, 400, "event_unknown")
	resolver.uncited = true
	_, err = s.Create(ctx, scope, []byte(`{"connectorId":"connection","event":"issue.created"}`))
	subscriptionError(t, err, 400, "event_unknown")
	resolver.err = errors.New("synthetic resolver outage")
	_, err = s.Create(ctx, scope, []byte(`{"connectorId":"connection","event":"issue.created"}`))
	subscriptionError(t, err, 503, "trigger_unavailable")
}

func TestTriggerSubscriptionQuotas(t *testing.T) {
	s, _, _, _, scope := subscriptionFixture()
	ctx := context.Background()
	for agent := 0; agent < 5; agent++ {
		scope.Agent = fmt.Sprintf("agent-%d", agent)
		for range 20 {
			createSubscription(t, s, scope, "")
		}
		_, err := s.Create(ctx, scope, []byte(`{"connectorId":"connection","event":"issue.created"}`))
		subscriptionError(t, err, 429, "trigger_limit_reached")
	}
	scope.Agent = "agent-6"
	_, err := s.Create(ctx, scope, []byte(`{"connectorId":"connection","event":"issue.created"}`))
	subscriptionError(t, err, 429, "trigger_limit_reached")
	scope.Org = "org-b"
	createSubscription(t, s, scope, "")
}

func TestTriggerSubscriptionConcurrentQuota(t *testing.T) {
	s, _, _, _, scope := subscriptionFixture()
	for i := range 90 {
		initial := scope
		initial.Agent = fmt.Sprintf("seed-agent-%d", i/18)
		createSubscription(t, s, initial, "")
	}
	var wg sync.WaitGroup
	var mu sync.Mutex
	accepted, limited := 0, 0
	for i := range 32 {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			actor := scope
			actor.Agent = fmt.Sprintf("new-agent-%d", i)
			_, err := s.Create(context.Background(), actor, []byte(`{"connectorId":"connection","event":"issue.created"}`))
			mu.Lock()
			defer mu.Unlock()
			if err == nil {
				accepted++
				return
			}
			var e *Error
			if errors.As(err, &e) && e.Status == 429 && e.Code == "trigger_limit_reached" {
				limited++
			} else {
				t.Errorf("unexpected concurrent result: %v", err)
			}
		}(i)
	}
	wg.Wait()
	if accepted != 10 || limited != 22 {
		t.Fatalf("accepted=%d limited=%d, want 10/22", accepted, limited)
	}
	state, err := s.Snapshot(context.Background(), scope.Org)
	if err != nil {
		t.Fatal(err)
	}
	if len(state.Subscriptions) != 100 {
		t.Fatalf("org quota not atomic: %d", len(state.Subscriptions))
	}
}

func TestTriggerSubscriptionIsolation(t *testing.T) {
	s, _, resolver, _, scope := subscriptionFixture()
	resolver.personal, resolver.owner = true, scope.Actor
	sub := createSubscription(t, s, scope, "")
	for _, foreign := range []Scope{{Org: "org-b", Agent: scope.Agent, Actor: scope.Actor}, {Org: scope.Org, Agent: "agent-b", Actor: scope.Actor}, {Org: scope.Org, Agent: scope.Agent, Actor: "user-b"}} {
		ctx := context.Background()
		_, err := s.Get(ctx, foreign, sub.ID)
		subscriptionError(t, err, 404, "trigger_not_found")
		_, err = s.Patch(ctx, foreign, sub.ID, []byte(`{"enabled":false}`))
		subscriptionError(t, err, 404, "trigger_not_found")
		err = s.Delete(ctx, foreign, sub.ID)
		subscriptionError(t, err, 404, "trigger_not_found")
		_, err = s.Deliveries(ctx, foreign, sub.ID, "", 50)
		subscriptionError(t, err, 404, "trigger_not_found")
		rows, err := s.List(ctx, foreign)
		if err != nil || len(rows) != 0 {
			t.Fatalf("foreign list=%+v %v", rows, err)
		}
	}
	scope.Actor = "user-b"
	_, err := s.Create(context.Background(), scope, []byte(`{"connectorId":"connection","event":"issue.created"}`))
	subscriptionError(t, err, 404, "trigger_not_found")
}

func TestTriggerAcceptFilteringAndSealedIdentity(t *testing.T) {
	s, _, _, codec, scope := subscriptionFixture()
	ctx := context.Background()
	matching := createSubscription(t, s, scope, `{"/count":9007199254740993}`)
	createSubscription(t, s, scope, `{"/count":9007199254740992}`)
	disabled := createSubscription(t, s, scope, "")
	if _, err := s.Patch(ctx, scope, disabled.ID, []byte(`{"enabled":false}`)); err != nil {
		t.Fatal(err)
	}
	createSubscription(t, s, scope, `{"/nullable":null}`)
	other := scope
	other.Org = "org-b"
	createSubscription(t, s, other, "")
	event := fixtureVerified("event-1", `{"count":9007199254740993,"org":"org-b","agent":"elsewhere","destination":"https://untrusted.example"}`)
	event.Envelope = append([]byte(" \n"), event.Envelope...) // Sealing must preserve exact envelope bytes.
	ids, duplicate, err := s.Accept(ctx, fixtureEndpoint(scope), event)
	if err != nil || duplicate || len(ids) != 1 {
		t.Fatalf("fanout=%v duplicate=%v err=%v", ids, duplicate, err)
	}
	state, err := s.Snapshot(ctx, scope.Org)
	if err != nil {
		t.Fatal(err)
	}
	job := state.Jobs[ids[0]]
	if job.SubscriptionID != matching.ID || job.Org != scope.Org || job.Agent != scope.Agent || job.Version != 1 {
		t.Fatalf("incorrect job binding: %+v", job)
	}
	raw, err := s.OpenJob(job)
	if err != nil || !bytes.Equal(raw, event.Envelope) {
		t.Fatalf("opened payload=%s %v", raw, err)
	}
	job.ID = "different-delivery"
	if _, err := s.OpenJob(job); err == nil {
		t.Fatal("opened payload under swapped delivery identity")
	}
	ids, duplicate, err = s.Accept(ctx, fixtureEndpoint(scope), event)
	if err != nil || !duplicate || len(ids) != 0 {
		t.Fatalf("duplicate=%v %v %v", ids, duplicate, err)
	}
	_, _, err = s.Accept(ctx, fixtureEndpoint(scope), fixtureVerified("event-1", `{"count":0}`))
	subscriptionError(t, err, 409, "event_conflict")
	codec.fail = true
	_, _, err = s.Accept(ctx, fixtureEndpoint(scope), fixtureVerified("event-2", `{"count":9007199254740993}`))
	subscriptionError(t, err, 503, "trigger_unavailable")
	codec.fail = false
	ids, duplicate, err = s.Accept(ctx, fixtureEndpoint(scope), fixtureVerified("event-2", `{"count":9007199254740993}`))
	if err != nil || duplicate || len(ids) != 1 {
		t.Fatalf("sealing failure consumed event: %v %v %v", ids, duplicate, err)
	}
}

func TestTriggerDeliveryReceiptsAndCursor(t *testing.T) {
	s, _, _, _, scope := subscriptionFixture()
	ctx := context.Background()
	sub := createSubscription(t, s, scope, "")
	var deliveries []string
	for i := range 4 {
		ids, _, err := s.Accept(ctx, fixtureEndpoint(scope), fixtureVerified(fmt.Sprint(i), fmt.Sprintf(`{"i":%d}`, i)))
		if err != nil || len(ids) != 1 {
			t.Fatalf("accept=%v %v", ids, err)
		}
		deliveries = append(deliveries, ids[0])
	}
	page, err := s.Deliveries(ctx, scope, sub.ID, "", 0)
	if err != nil || page.Items == nil || len(page.Items) != 0 {
		t.Fatalf("pending jobs leaked: %+v %v", page, err)
	}
	for i, id := range deliveries[:3] {
		if err := s.Update(ctx, scope.Org, func(state *State) error {
			job := state.Jobs[id]
			job.Lease, job.LeaseUntil = "lease", s.Now().Add(time.Minute)
			state.Jobs[id] = job
			return nil
		}); err != nil {
			t.Fatal(err)
		}
		status := []string{"delivered", "failed", "rejected"}[i]
		if err := s.Complete(ctx, scope.Org, id, "stale", Delivery{Status: status}); err == nil {
			t.Fatal("stale lease completed job")
		}
		if err := s.Complete(ctx, scope.Org, id, "lease", Delivery{Status: status, RunID: "run-id"}); err != nil {
			t.Fatal(err)
		}
		if err := s.Complete(ctx, scope.Org, id, "lease", Delivery{Status: status}); err == nil {
			t.Fatal("terminal receipt was mutable")
		}
	}
	page, err = s.Deliveries(ctx, scope, sub.ID, "", 2)
	if err != nil || len(page.Items) != 2 || page.NextCursor == "" || page.Items[0].ID <= page.Items[1].ID {
		t.Fatalf("tied-time page=%+v %v", page, err)
	}
	next, err := s.Deliveries(ctx, scope, sub.ID, page.NextCursor, 2)
	if err != nil || len(next.Items) != 1 || next.NextCursor != "" || next.Items[0].ID >= page.Items[1].ID {
		t.Fatalf("next page=%+v %v", next, err)
	}
	anchor := page.Items[len(page.Items)-1].ID
	if err := s.Update(ctx, scope.Org, func(state *State) error {
		kept := []Delivery{}
		for _, row := range state.Receipts[sub.ID] {
			if row.ID != anchor {
				kept = append(kept, row)
			}
		}
		state.Receipts[sub.ID] = kept
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	afterDelete, err := s.Deliveries(ctx, scope, sub.ID, page.NextCursor, 2)
	if err != nil || len(afterDelete.Items) != 1 || afterDelete.Items[0].ID != next.Items[0].ID {
		t.Fatalf("deleted anchor skipped a receipt: %+v %v", afterDelete, err)
	}
	other := createSubscription(t, s, scope, "")
	_, err = s.Deliveries(ctx, scope, other.ID, page.NextCursor, 2)
	subscriptionError(t, err, 400, "cursor_invalid")
	_, err = s.Deliveries(ctx, scope, sub.ID, "not a cursor", 2)
	subscriptionError(t, err, 400, "cursor_invalid")
	_, err = s.Deliveries(ctx, scope, sub.ID, "", 51)
	subscriptionError(t, err, 400, "cursor_invalid")
	got, err := s.Get(ctx, scope, sub.ID)
	if err != nil || got.LastStatus != "rejected" || got.LastFiredAt == nil {
		t.Fatalf("last delivery not reflected: %+v %v", got, err)
	}
	raw, _ := json.Marshal(page)
	if strings.Contains(string(raw), "SubscriptionID") || strings.Contains(string(raw), "Lease") {
		t.Fatalf("internal state leaked: %s", raw)
	}
	at := s.Now()
	s.Now = func() time.Time { return at.Add(7 * 24 * time.Hour) }
	next, err = s.Deliveries(ctx, scope, sub.ID, "", 50)
	if err != nil || len(next.Items) != 0 {
		t.Fatalf("expired receipts visible: %+v %v", next, err)
	}
	_, duplicate, err := s.Accept(ctx, fixtureEndpoint(scope), fixtureVerified("0", `{"i":0}`))
	if err != nil || !duplicate {
		t.Fatalf("receipt retention removed replay protection: %v %v", duplicate, err)
	}
}

func TestTriggerCorruptStateFailsClosed(t *testing.T) {
	for _, raw := range []string{`{}`, `null`, ``, `{"Subscriptions":{},"Endpoints":{},"Replays":{},"Jobs":{},"Receipts":null}`} {
		s, store, _, _, scope := subscriptionFixture()
		store.rows[scope.Org] = []byte(raw)
		_, err := s.List(context.Background(), scope)
		subscriptionError(t, err, 503, "trigger_unavailable")
		_, err = s.Create(context.Background(), scope, []byte(`{"connectorId":"connection","event":"issue.created"}`))
		subscriptionError(t, err, 503, "trigger_unavailable")
		if string(store.rows[scope.Org]) != raw {
			t.Fatal("corrupt state silently replaced")
		}
	}
}

func TestTriggerAcceptCommitFailureIsRetryable(t *testing.T) {
	s, store, _, _, scope := subscriptionFixture()
	createSubscription(t, s, scope, "")
	createSubscription(t, s, scope, "")
	before := bytes.Clone(store.rows[scope.Org])
	store.failCommit = true
	ids, duplicate, err := s.Accept(context.Background(), fixtureEndpoint(scope), fixtureVerified("retry-me", `{}`))
	subscriptionError(t, err, 503, "trigger_unavailable")
	if len(ids) != 0 || duplicate || !bytes.Equal(before, store.rows[scope.Org]) {
		t.Fatal("failed commit consumed state or returned delivery IDs")
	}
	store.failCommit = false
	ids, duplicate, err = s.Accept(context.Background(), fixtureEndpoint(scope), fixtureVerified("retry-me", `{}`))
	if err != nil || duplicate || len(ids) != 2 {
		t.Fatalf("retry did not fan out exactly once: %v %v %v", ids, duplicate, err)
	}
}

func TestTriggerEventDiscoveryAndFilterRules(t *testing.T) {
	s, _, resolver, _, scope := subscriptionFixture()
	events, err := s.Events(context.Background(), scope, "connection")
	if err != nil || len(events) != 1 || events[0].Event != "issue.created" || len(events[0].FilterSchema) == 0 {
		t.Fatalf("discovery=%+v %v", events, err)
	}
	raw, _ := json.Marshal(events[0])
	var dto map[string]any
	if err := json.Unmarshal(raw, &dto); err != nil || len(dto) != 3 {
		t.Fatalf("event DTO=%s %v", raw, err)
	}
	resolver.uncited = true
	events, err = s.Events(context.Background(), scope, "connection")
	if err != nil || events == nil || len(events) != 0 {
		t.Fatalf("uncited event advertised: %+v %v", events, err)
	}
	for _, tc := range []struct {
		schema, filter string
		valid          bool
	}{
		{"", `{}`, true}, {"", `{"/a":1}`, false},
		{`{"properties":{"/a":{"const":9007199254740993}}}`, `{"/a":9007199254740993}`, true},
		{`{"properties":{"/a":{"const":9007199254740993}}}`, `{"/a":9007199254740992}`, false},
		{`{"properties":{"/a":{"type":"integer","enum":[1,2]}}}`, `{"/a":1.0}`, true},
		{`{"properties":{"/a":{"type":"boolean","enum":[true]}}}`, `{"/a":false}`, false},
	} {
		_, err := subscriptionFilter(json.RawMessage(tc.filter), []manifest.TriggerEvent{{Event: "fixture", FilterSchema: json.RawMessage(tc.schema)}}, "fixture")
		if (err == nil) != tc.valid {
			t.Fatalf("filter=%s schema=%s err=%v", tc.filter, tc.schema, err)
		}
	}
	if filterMatches(map[string]any{}, map[string]any{"/a": nil}) {
		t.Fatal("missing field matched a null predicate")
	}
	if !filterMatches(map[string]any{"a": nil}, map[string]any{"/a": nil}) {
		t.Fatal("present null failed equality")
	}
}

func TestTriggerDigestDuplicateReservesEventID(t *testing.T) {
	s, store, _, _, scope := subscriptionFixture()
	ctx, ep := context.Background(), fixtureEndpoint(scope)
	createSubscription(t, s, scope, "")
	event := fixtureVerified("original", `{"team":"alpha"}`)
	event.DigestReplay = true
	if ids, duplicate, err := s.Accept(ctx, ep, event); err != nil || duplicate || len(ids) != 1 {
		t.Fatalf("first acceptance=%v %v %v", ids, duplicate, err)
	}
	event.ID = "digest-alias"
	if ids, duplicate, err := s.Accept(ctx, ep, event); err != nil || !duplicate || len(ids) != 0 {
		t.Fatalf("digest duplicate=%v %v %v", ids, duplicate, err)
	}
	// Reopen the service over persisted bytes, not an in-memory reservation.
	reopened := &Service{Store: store, Codec: s.Codec, Now: s.Now}
	state, err := reopened.Snapshot(ctx, scope.Org)
	if err != nil {
		t.Fatal(err)
	}
	if len(state.Jobs) != 1 || len(state.Replays) != 3 || state.Replays[replayKey("id", ep, event.ID)] != event.Digest {
		t.Fatalf("alias was not reserved without fanout: %+v", state)
	}
	before := bytes.Clone(store.rows[scope.Org])
	if ids, duplicate, err := reopened.Accept(ctx, ep, event); err != nil || !duplicate || len(ids) != 0 {
		t.Fatalf("alias retry=%v %v %v", ids, duplicate, err)
	}
	for _, digestReplay := range []bool{false, true} {
		conflict := fixtureVerified(event.ID, `{"team":"beta"}`)
		conflict.DigestReplay = digestReplay
		ids, duplicate, err := reopened.Accept(ctx, ep, conflict)
		subscriptionError(t, err, 409, "event_conflict")
		if len(ids) != 0 || duplicate || !bytes.Equal(before, store.rows[scope.Org]) {
			t.Fatal("conflicting alias changed persisted state or was acknowledged")
		}
	}
}

func TestTriggerDigestAliasCommitFailureIsRetryable(t *testing.T) {
	s, store, _, _, scope := subscriptionFixture()
	ctx, ep := context.Background(), fixtureEndpoint(scope)
	createSubscription(t, s, scope, "")
	event := fixtureVerified("original", `{}`)
	event.DigestReplay = true
	if _, _, err := s.Accept(ctx, ep, event); err != nil {
		t.Fatal(err)
	}
	event.ID = "retry-alias"
	before := bytes.Clone(store.rows[scope.Org])
	store.failCommit = true
	ids, duplicate, err := s.Accept(ctx, ep, event)
	subscriptionError(t, err, 503, "trigger_unavailable")
	if len(ids) != 0 || duplicate || !bytes.Equal(before, store.rows[scope.Org]) {
		t.Fatal("failed alias commit was acknowledged or changed state")
	}
	store.failCommit = false
	ids, duplicate, err = s.Accept(ctx, ep, event)
	if err != nil || !duplicate || len(ids) != 0 {
		t.Fatalf("alias retry=%v %v %v", ids, duplicate, err)
	}
	_, _, err = s.Accept(ctx, ep, fixtureVerified(event.ID, `{"changed":true}`))
	subscriptionError(t, err, 409, "event_conflict")
}

func TestTriggerDigestAliasesRespectReplayLimit(t *testing.T) {
	s, store, _, _, scope := subscriptionFixture()
	ctx, ep := context.Background(), fixtureEndpoint(scope)
	createSubscription(t, s, scope, "")
	event := fixtureVerified("original", `{}`)
	event.DigestReplay = true
	if _, _, err := s.Accept(ctx, ep, event); err != nil {
		t.Fatal(err)
	}
	if err := s.Update(ctx, scope.Org, func(state *State) error {
		for len(state.Replays) < 10000 {
			state.Replays[fmt.Sprintf("fixture-%d", len(state.Replays))] = event.Digest
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	before := bytes.Clone(store.rows[scope.Org])
	event.ID = "over-limit-alias"
	ids, duplicate, err := s.Accept(ctx, ep, event)
	subscriptionError(t, err, 503, "trigger_queue_full")
	if len(ids) != 0 || duplicate || !bytes.Equal(before, store.rows[scope.Org]) {
		t.Fatal("alias escaped the replay bound or partially committed")
	}
	event.ID = "original"
	if ids, duplicate, err := s.Accept(ctx, ep, event); err != nil || !duplicate || len(ids) != 0 {
		t.Fatalf("existing reservation should still acknowledge at capacity: %v %v %v", ids, duplicate, err)
	}
}

func TestTriggerSubscriptionStoreFailureIsUnavailable(t *testing.T) {
	s, store, _, _, scope := subscriptionFixture()
	store.fail = true
	_, err := s.List(context.Background(), scope)
	subscriptionError(t, err, 503, "trigger_unavailable")
	_, err = s.Create(context.Background(), scope, []byte(`{"connectorId":"connection","event":"issue.created"}`))
	subscriptionError(t, err, 503, "trigger_unavailable")
	if len(store.rows) != 0 {
		t.Fatal("store failure committed subscription")
	}
}
