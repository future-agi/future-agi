package connectortriggers

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

type staticGmailTokens struct {
	token string
	err   error
}

func (s staticGmailTokens) GmailAccessToken(_ context.Context, _ PollTarget) (string, error) {
	return s.token, s.err
}

type staticPollTargets struct {
	mu      sync.Mutex
	targets []PollTarget
}

func (s *staticPollTargets) PollTargets(_ context.Context) ([]PollTarget, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]PollTarget(nil), s.targets...), nil
}

type gmailPollResolver struct {
	endpoint Endpoint
}

func (r *gmailPollResolver) Resolve(_ context.Context, scope Scope, connector, event, id string) (Binding, error) {
	ev := manifest.TriggerEvent{
		Event:       "new_email",
		Description: "A new email message arrived in Gmail.",
		Delivery:    "poll",
		Signature:   manifest.TriggerSignature{Scheme: "none"},
		Payload: manifest.TriggerPayload{
			EventIDPointer:   "/id",
			EventTypePointer: "/type",
			IdentitySource:   "payload",
		},
	}
	for _, fact := range []string{"event", "description", "delivery", "signature.scheme", "payload.eventIdPointer", "payload.eventTypePointer", "payload.identitySource"} {
		ev.Sources = append(ev.Sources, manifest.Source{Fact: fact, URL: "https://developers.google.com/workspace/gmail/api/guides/sync", FetchedAt: "2026-12-18"})
	}
	ep := r.endpoint
	ep.Org = scope.Org
	ep.ConnectorID = connector
	ep.Event = event
	return Binding{
		Endpoint:          ep,
		Agent:             scope.Agent,
		Active:            true,
		Destination:       "https://receiver.example/run",
		SecretRef:         "gmail-ref-" + id,
		App:               &manifest.App{ID: "gmail", Vendor: manifest.Vendor{Domains: []string{"google.com", "gmail.googleapis.com"}}},
		Provider:          &manifest.Provider{App: "gmail", ID: "futureagi-rest", Triggers: &manifest.Triggers{Events: []manifest.TriggerEvent{ev}}},
		AdapterAuthorized: func(e manifest.TriggerEvent) bool { return e.Delivery == "poll" },
	}, nil
}

func newGmailPollHarness(t *testing.T, gmailHandler http.HandlerFunc) (*Poller, *Worker, *Service, Scope, Subscription, PollTarget, *time.Time, *[]map[string]any, *[]http.Header) {
	t.Helper()
	now := time.Date(2026, 12, 18, 12, 0, 0, 0, time.UTC)
	store := &subscriptionMemory{rows: map[string][]byte{}}
	ep := Endpoint{
		Org:         "org-gmail",
		Account:     "acct-gmail-1",
		ConnectorID: "conn-gmail-1",
		ProviderID:  "gmail",
		ID:          "ep-gmail-poll-1",
		KeyEpoch:    "epoch-1",
		Event:       "new_email",
	}
	resolver := &gmailPollResolver{endpoint: ep}
	svc := &Service{
		Store:    store,
		Resolver: resolver,
		Codec:    &subscriptionCodec{},
		Now:      func() time.Time { return now },
	}
	scope := Scope{Org: ep.Org, Agent: "agent-gmail", Actor: "user-gmail"}
	sub, err := svc.Create(context.Background(), scope, []byte(`{"connectorId":"conn-gmail-1","event":"new_email"}`))
	if err != nil {
		t.Fatalf("Create gmail poll subscription: %v", err)
	}

	gmailSrv := httptest.NewServer(gmailHandler)
	t.Cleanup(gmailSrv.Close)

	var deliveredMu sync.Mutex
	deliveredBodies := []map[string]any{}
	deliveredHeaders := []http.Header{}
	sender := &Sender{client: &http.Client{Transport: triggerTransport(func(r *http.Request) (*http.Response, error) {
		raw, _ := io.ReadAll(r.Body)
		var parsed map[string]any
		_ = json.Unmarshal(raw, &parsed)
		deliveredMu.Lock()
		deliveredBodies = append(deliveredBodies, parsed)
		deliveredHeaders = append(deliveredHeaders, r.Header.Clone())
		deliveredMu.Unlock()
		return &http.Response{
			StatusCode: http.StatusAccepted,
			Body:       io.NopCloser(strings.NewReader(`{"runId":"run-gmail-ok"}`)),
			Header:     http.Header{},
		}, nil
	})}}

	worker := &Worker{Service: svc, Sender: sender, Keys: &workerKeys{}}
	adapter := &GmailPollAdapter{
		Tokens:        staticGmailTokens{token: "ya29.fake-gmail-poll-secret-token-9999"},
		Client:        gmailSrv.Client(),
		BaseURL:       gmailSrv.URL,
		FetchMetadata: true,
		Now:           func() time.Time { return now },
	}
	poller := &Poller{
		Service: svc,
		Adapters: map[string]PollAdapter{
			"gmail/new_email": adapter,
			"gmail":           adapter,
		},
		Interval:   30 * time.Second,
		MaxBackoff: 10 * time.Minute,
		Now:        func() time.Time { return now },
	}
	target := PollTarget{
		Endpoint:     ep,
		Delivery:     "poll",
		PollInterval: 30 * time.Second,
		Metadata:     map[string]string{"labelId": "INBOX"},
	}
	return poller, worker, svc, scope, sub, target, &now, &deliveredBodies, &deliveredHeaders
}

func TestGmailPollTriggerSeedAdvanceDeliverAndDedup(t *testing.T) {
	var mu sync.Mutex
	historyCalls := 0
	poller, worker, svc, scope, sub, target, now, bodies, headers := newGmailPollHarness(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer ya29.fake-gmail-poll-secret-token-9999" {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/gmail/v1/users/me/profile":
			_, _ = w.Write([]byte(`{"emailAddress":"ops@example.test","historyId":"1000"}`))
		case "/gmail/v1/users/me/history":
			mu.Lock()
			historyCalls++
			callNum := historyCalls
			mu.Unlock()
			start := r.URL.Query().Get("startHistoryId")
			pageToken := r.URL.Query().Get("pageToken")
			if r.URL.Query().Get("historyTypes") != "messageAdded" || r.URL.Query().Get("labelId") != "INBOX" {
				http.Error(w, "missing query params", http.StatusBadRequest)
				return
			}
			switch {
			case start == "1000" && pageToken == "":
				// Page 1 returns msg-1 twice (intra-batch duplicate) + nextPageToken.
				_, _ = w.Write([]byte(`{
					"history":[
						{"id":"1010","messagesAdded":[{"message":{"id":"msg-1","threadId":"thr-1","labelIds":["INBOX","UNREAD"]}}]},
						{"id":"1011","messagesAdded":[{"message":{"id":"msg-1","threadId":"thr-1","labelIds":["INBOX"]}}]}
					],
					"nextPageToken":"page-2",
					"historyId":"1020"
				}`))
			case start == "1000" && pageToken == "page-2":
				_, _ = w.Write([]byte(`{
					"history":[
						{"id":"1040","messagesAdded":[{"message":{"id":"msg-2","threadId":"thr-2","labelIds":["INBOX","UNREAD"]}}]}
					],
					"historyId":"1050"
				}`))
			case start == "1050" && callNum >= 3:
				// Replays already-delivered msg-2 to verify cross-poll dedup.
				_, _ = w.Write([]byte(`{
					"history":[
						{"id":"1055","messagesAdded":[{"message":{"id":"msg-2","threadId":"thr-2","labelIds":["INBOX"]}}]}
					],
					"historyId":"1060"
				}`))
			default:
				_, _ = w.Write([]byte(`{"historyId":"` + start + `"}`))
			}
		case "/gmail/v1/users/me/messages/msg-1":
			_, _ = w.Write([]byte(`{
				"id":"msg-1","threadId":"thr-1","historyId":"1010","internalDate":"1766059200000",
				"snippet":"Invoice #42 attached","labelIds":["INBOX","UNREAD"],
				"payload":{"headers":[{"name":"From","value":"billing@vendor.test"},{"name":"To","value":"ops@example.test"},{"name":"Subject","value":"Invoice #42"}]}
			}`))
		case "/gmail/v1/users/me/messages/msg-2":
			_, _ = w.Write([]byte(`{
				"id":"msg-2","threadId":"thr-2","historyId":"1040","internalDate":"1766059260000",
				"snippet":"Prod deploy green","labelIds":["INBOX","UNREAD"],
				"payload":{"headers":[{"name":"From","value":"ci@vendor.test"},{"name":"To","value":"ops@example.test"},{"name":"Subject","value":"Deploy succeeded"}]}
			}`))
		default:
			http.NotFound(w, r)
		}
	})

	ctx := context.Background()

	// Tick 1: initial seed from users/me/profile (no historical flood).
	res1, err := poller.PollOnce(ctx, target)
	if err != nil {
		t.Fatalf("seed PollOnce: %v", err)
	}
	if !res1.Seeded || res1.Accepted != 0 || res1.NextCursor != "1000" {
		t.Fatalf("unexpected seed result: %+v", res1)
	}

	// Immediate second tick before interval is skipped.
	resNotDue, err := poller.PollOnce(ctx, target)
	if err != nil || !resNotDue.SkippedNotDue {
		t.Fatalf("expected SkippedNotDue before interval, got %+v err=%v", resNotDue, err)
	}

	// Tick 2: advance 31s -> paginated history.list from 1000 -> 2 distinct emails accepted.
	*now = now.Add(31 * time.Second)
	res2, err := poller.PollOnce(ctx, target)
	if err != nil {
		t.Fatalf("incremental PollOnce: %v", err)
	}
	if res2.Accepted != 2 || res2.Duplicates != 0 || res2.NextCursor != "1050" {
		t.Fatalf("unexpected incremental result: %+v", res2)
	}

	// Drain both jobs through Worker -> Sender.
	workerStep(t, worker, scope.Org, true)
	workerStep(t, worker, scope.Org, true)
	workerStep(t, worker, scope.Org, false)

	if len(*bodies) != 2 {
		t.Fatalf("delivered bodies = %d, want 2", len(*bodies))
	}
	for i, body := range *bodies {
		if body["event"] != "new_email" || body["connectorId"] != "conn-gmail-1" {
			t.Fatalf("delivery %d bad envelope: %+v", i, body)
		}
		if (*headers)[i].Get("X-Omega-Trigger-Signature") == "" || (*headers)[i].Get("X-Omega-Signature") == "" {
			t.Fatalf("delivery %d missing signed headers: %+v", i, (*headers)[i])
		}
	}
	data0, _ := (*bodies)[0]["data"].(map[string]any)
	data1, _ := (*bodies)[1]["data"].(map[string]any)
	subjects := map[string]bool{
		data0["subject"].(string): true,
		data1["subject"].(string): true,
	}
	if !subjects["Invoice #42"] || !subjects["Deploy succeeded"] {
		t.Fatalf("unexpected delivered subjects: %+v", subjects)
	}

	// Tick 3: advance 31s -> replayed msg-2 is ignored as duplicate; cursor advances to 1060.
	*now = now.Add(31 * time.Second)
	res3, err := poller.PollOnce(ctx, target)
	if err != nil {
		t.Fatalf("dedup PollOnce: %v", err)
	}
	if res3.Accepted != 0 || res3.Duplicates != 1 || res3.NextCursor != "1060" {
		t.Fatalf("expected 1 duplicate and 0 accepted, got %+v", res3)
	}
	workerStep(t, worker, scope.Org, false)

	page, err := svc.Deliveries(ctx, scope, sub.ID, "", 0)
	if err != nil || len(page.Items) != 2 || page.Items[0].Status != "delivered" || page.Items[1].Status != "delivered" {
		t.Fatalf("unexpected delivery receipts: %+v err=%v", page, err)
	}
}

func TestGmailPollTrigger404HistoryExpiredReseed(t *testing.T) {
	profileCalls := 0
	poller, worker, svc, scope, _, target, now, bodies, _ := newGmailPollHarness(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/gmail/v1/users/me/profile":
			profileCalls++
			if profileCalls == 1 {
				_, _ = w.Write([]byte(`{"emailAddress":"ops@example.test","historyId":"1000"}`))
			} else {
				_, _ = w.Write([]byte(`{"emailAddress":"ops@example.test","historyId":"9000"}`))
			}
		case "/gmail/v1/users/me/history":
			if r.URL.Query().Get("startHistoryId") == "1000" {
				http.Error(w, `{"error":{"code":404,"message":"Requested entity was not found."}}`, http.StatusNotFound)
				return
			}
			if r.URL.Query().Get("startHistoryId") == "9000" {
				_, _ = w.Write([]byte(`{
					"history":[{"id":"9005","messagesAdded":[{"message":{"id":"msg-after-reseed","threadId":"thr-9"}}]}],
					"historyId":"9005"
				}`))
				return
			}
			http.NotFound(w, r)
		case "/gmail/v1/users/me/messages/msg-after-reseed":
			_, _ = w.Write([]byte(`{
				"id":"msg-after-reseed","threadId":"thr-9","historyId":"9005","snippet":"Recovered cleanly",
				"payload":{"headers":[{"name":"Subject","value":"Post-reseed email"}]}
			}`))
		default:
			http.NotFound(w, r)
		}
	})

	ctx := context.Background()
	resSeed, err := poller.PollOnce(ctx, target)
	if err != nil || !resSeed.Seeded || resSeed.NextCursor != "1000" {
		t.Fatalf("initial seed failed: %+v %v", resSeed, err)
	}

	// History 1000 returns 404 -> re-seed via users/me/profile to 9000.
	*now = now.Add(31 * time.Second)
	resReseed, err := poller.PollOnce(ctx, target)
	if err != nil {
		t.Fatalf("404 re-seed PollOnce returned error: %v", err)
	}
	if !resReseed.Reseeded || !resReseed.Seeded || resReseed.NextCursor != "9000" || resReseed.Accepted != 0 {
		t.Fatalf("unexpected 404 re-seed result: %+v", resReseed)
	}
	cur, ok, err := svc.GetPollCursor(ctx, scope.Org, target.cursorKey())
	if err != nil || !ok || cur.Cursor != "9000" || cur.ConsecutiveFailures != 0 {
		t.Fatalf("persisted re-seeded cursor invalid: %+v ok=%v err=%v", cur, ok, err)
	}

	// Next tick polls from 9000 and delivers the new email end-to-end.
	*now = now.Add(31 * time.Second)
	resNext, err := poller.PollOnce(ctx, target)
	if err != nil || resNext.Accepted != 1 || resNext.NextCursor != "9005" {
		t.Fatalf("post-reseed poll failed: %+v err=%v", resNext, err)
	}
	workerStep(t, worker, scope.Org, true)
	if len(*bodies) != 1 {
		t.Fatalf("expected 1 delivered email after reseed, got %d", len(*bodies))
	}
	data := (*bodies)[0]["data"].(map[string]any)
	if data["id"] != "msg-after-reseed" || data["subject"] != "Post-reseed email" {
		t.Fatalf("unexpected post-reseed payload: %+v", data)
	}
}

func TestGmailPollTrigger429BackoffAnd401NoTokenLeak(t *testing.T) {
	mode := "seed"
	poller, _, svc, scope, _, target, now, _, _ := newGmailPollHarness(t, func(w http.ResponseWriter, r *http.Request) {
		switch mode {
		case "seed":
			_, _ = w.Write([]byte(`{"emailAddress":"ops@example.test","historyId":"2000"}`))
		case "429":
			w.Header().Set("Retry-After", "120")
			http.Error(w, `{"error":{"code":429,"message":"Rate Limit Exceeded"}}`, http.StatusTooManyRequests)
		case "401":
			http.Error(w, `{"error":{"code":401,"message":"Invalid Credentials"}}`, http.StatusUnauthorized)
		case "ok":
			_, _ = w.Write([]byte(`{"historyId":"2010"}`))
		}
	})

	ctx := context.Background()
	if _, err := poller.PollOnce(ctx, target); err != nil {
		t.Fatalf("seed failed: %v", err)
	}

	// Trigger HTTP 429 with Retry-After: 120.
	mode = "429"
	*now = now.Add(31 * time.Second)
	_, err := poller.PollOnce(ctx, target)
	if err == nil {
		t.Fatal("expected 429 poll error")
	}
	cur, ok, _ := svc.GetPollCursor(ctx, scope.Org, target.cursorKey())
	if !ok || cur.Cursor != "2000" || cur.ConsecutiveFailures != 1 || cur.LastError != "gmail_rate_limited" {
		t.Fatalf("429 cursor state invalid: %+v", cur)
	}
	if cur.NextPollAt.Sub(*now) != 120*time.Second {
		t.Fatalf("expected Retry-After 120s backoff, got %v", cur.NextPollAt.Sub(*now))
	}

	// Before Retry-After elapses, PollOnce skips cleanly.
	*now = now.Add(60 * time.Second)
	skipRes, err := poller.PollOnce(ctx, target)
	if err != nil || !skipRes.SkippedNotDue {
		t.Fatalf("expected SkippedNotDue during Retry-After backoff, got %+v err=%v", skipRes, err)
	}

	// Trigger HTTP 401 -> must preserve cursor and never leak bearer token.
	mode = "401"
	*now = now.Add(61 * time.Second)
	_, err401 := poller.PollOnce(ctx, target)
	if err401 == nil {
		t.Fatal("expected 401 poll error")
	}
	if strings.Contains(err401.Error(), "ya29.fake-gmail-poll-secret-token-9999") {
		t.Fatalf("401 error leaked bearer token: %v", err401)
	}
	cur, _, _ = svc.GetPollCursor(ctx, scope.Org, target.cursorKey())
	if cur.Cursor != "2000" || cur.ConsecutiveFailures != 2 || cur.LastError != "gmail_unauthorized" {
		t.Fatalf("401 cursor state invalid: %+v", cur)
	}

	// Recover after backoff expires.
	mode = "ok"
	*now = cur.NextPollAt.Add(time.Second)
	resOK, err := poller.PollOnce(ctx, target)
	if err != nil || resOK.NextCursor != "2010" {
		t.Fatalf("recovery poll failed: %+v err=%v", resOK, err)
	}
	cur, _, _ = svc.GetPollCursor(ctx, scope.Org, target.cursorKey())
	if cur.ConsecutiveFailures != 0 || cur.LastError != "" || cur.Cursor != "2010" {
		t.Fatalf("recovered cursor did not reset failures: %+v", cur)
	}
}

func TestGmailPollTriggerDeletedMessageSkippedAndPubSubPushWakeup(t *testing.T) {
	poller, worker, _, scope, _, target, now, bodies, _ := newGmailPollHarness(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/gmail/v1/users/me/profile":
			_, _ = w.Write([]byte(`{"emailAddress":"ops@example.test","historyId":"3000"}`))
		case "/gmail/v1/users/me/history":
			_, _ = w.Write([]byte(`{
				"history":[
					{"id":"3001","messagesAdded":[
						{"message":{"id":"msg-deleted","threadId":"thr-del"}},
						{"message":{"id":"msg-live","threadId":"thr-live"}}
					]}
				],
				"historyId":"3005"
			}`))
		case "/gmail/v1/users/me/messages/msg-deleted":
			http.NotFound(w, r)
		case "/gmail/v1/users/me/messages/msg-live":
			_, _ = w.Write([]byte(`{
				"id":"msg-live","threadId":"thr-live","historyId":"3005","snippet":"Push wakeup email",
				"payload":{"headers":[{"name":"Subject","value":"PubSub accelerated"}]}
			}`))
		default:
			http.NotFound(w, r)
		}
	})

	ctx := context.Background()
	if _, err := poller.PollOnce(ctx, target); err != nil {
		t.Fatalf("seed failed: %v", err)
	}

	// Immediately receive Gmail Pub/Sub watch push BEFORE PollInterval elapses.
	encoded := base64.StdEncoding.EncodeToString([]byte(`{"emailAddress":"ops@example.test","historyId":3005}`))
	pushBody := []byte(`{"message":{"data":"` + encoded + `","messageId":"pubsub-msg-1"},"subscription":"projects/p/subscriptions/gmail-watch"}`)
	notif, res, err := poller.HandleGmailPush(ctx, target, pushBody)
	if err != nil {
		t.Fatalf("HandleGmailPush: %v", err)
	}
	if notif.EmailAddress != "ops@example.test" || notif.HistoryID != "3005" {
		t.Fatalf("unexpected decoded push notification: %+v", notif)
	}
	if res.Accepted != 1 || res.NextCursor != "3005" {
		t.Fatalf("HandleGmailPush should skip deleted msg and accept 1 live msg: %+v", res)
	}
	_ = now
	workerStep(t, worker, scope.Org, true)
	if len(*bodies) != 1 || (*bodies)[0]["data"].(map[string]any)["subject"] != "PubSub accelerated" {
		t.Fatalf("unexpected delivered push email: %+v", *bodies)
	}
}

func TestPollerRunBackgroundLoopAndShutdown(t *testing.T) {
	var mu sync.Mutex
	calls := 0
	poller, worker, _, scope, _, target, _, bodies, _ := newGmailPollHarness(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		mu.Lock()
		calls++
		mu.Unlock()
		switch r.URL.Path {
		case "/gmail/v1/users/me/profile":
			_, _ = w.Write([]byte(`{"emailAddress":"ops@example.test","historyId":"5000"}`))
		case "/gmail/v1/users/me/history":
			_, _ = w.Write([]byte(`{
				"history":[{"id":"5001","messagesAdded":[{"message":{"id":"msg-bg-1","threadId":"thr-bg"}}]}],
				"historyId":"5001"
			}`))
		case "/gmail/v1/users/me/messages/msg-bg-1":
			_, _ = w.Write([]byte(`{"id":"msg-bg-1","threadId":"thr-bg","payload":{"headers":[{"name":"Subject","value":"Background loop"}]}}`))
		}
	})
	target.PollInterval = 5 * time.Millisecond
	poller.Interval = 5 * time.Millisecond
	poller.TickInterval = 5 * time.Millisecond
	poller.Now = time.Now
	poller.Targets = &staticPollTargets{targets: []PollTarget{target}}

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		poller.Run(ctx)
		close(done)
	}()

	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		stepped, err := worker.Step(context.Background(), scope.Org)
		if err == nil && stepped {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	cancel()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("Poller.Run did not shut down after context cancellation")
	}
	if len(*bodies) != 1 || (*bodies)[0]["data"].(map[string]any)["subject"] != "Background loop" {
		t.Fatalf("expected background poller to deliver 1 email, got %+v", *bodies)
	}
}
