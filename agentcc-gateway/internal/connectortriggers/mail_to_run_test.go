package connectortriggers

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// From the list of an org's apps to the run: a trigger is made for the listed
// Gmail connection, a mail arrives at a stand-in for Google, and the receiver is
// told of it. A mail from before the trigger starts nothing.
func TestMailOfAListedConnectionReachesTheReceiver(t *testing.T) {
	ctx := context.Background()
	cp, _, _, _, adminToken, _ := controlPlaneFixture(t)
	admin := httptest.NewRequest(http.MethodGet, "/", nil)
	admin.Header.Set("Authorization", "Bearer "+adminToken)
	apps, err := cp.ConnectedApps(ctx, admin, "org-a")
	if err != nil {
		t.Fatal(err)
	}
	var connector, event string
	for _, app := range apps {
		for _, e := range app.Events {
			if e.Delivery == "poll" {
				connector, event = app.ConnectorID, e.Event
			}
		}
	}
	if connector != "gmail-shared" || event != "new_email" {
		t.Fatalf("no polled event in the list: %+v", apps)
	}

	now := time.Date(2026, 12, 19, 10, 0, 0, 0, time.UTC)
	clock := func() time.Time { return now }
	svc := &Service{Store: &subscriptionMemory{rows: map[string][]byte{}}, Codec: &subscriptionCodec{}, Resolver: cp, Now: clock}
	body, _ := json.Marshal(map[string]string{"connectorId": connector, "event": event})
	sub, err := svc.Create(ctx, Scope{Org: "org-a", Agent: "agent-a"}, body)
	if err != nil {
		t.Fatalf("create: %v", err)
	}

	google := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer synthetic-mail-token" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		var reply any
		switch r.URL.Path {
		case "/gmail/v1/users/me/profile":
			reply = map[string]any{"emailAddress": "team@example.com", "historyId": "100"}
		case "/gmail/v1/users/me/history":
			if r.URL.Query().Get("startHistoryId") != "100" {
				t.Errorf("history asked from %q", r.URL.Query().Get("startHistoryId"))
			}
			reply = map[string]any{"historyId": "101", "history": []any{map[string]any{"id": "101", "messagesAdded": []any{map[string]any{"message": map[string]any{"id": "mail-1", "threadId": "thread-1"}}}}}}
		case "/gmail/v1/users/me/messages/mail-1":
			reply = map[string]any{"id": "mail-1", "threadId": "thread-1", "payload": map[string]any{"headers": []any{map[string]any{"name": "Subject", "value": "An invoice"}}}}
		default:
			w.WriteHeader(http.StatusNotFound)
			return
		}
		_ = json.NewEncoder(w).Encode(reply)
	}))
	defer google.Close()

	// As the control plane names the shared mailbox of this connection.
	target := PollTarget{
		Endpoint:  Endpoint{Org: "org-a", Account: "42", ConnectorID: connector, ProviderID: "gmail", ID: "poll-gmail-42", KeyEpoch: "cred-42", Event: event},
		Delivery:  "poll",
		CursorKey: "poll-gmail-42",
	}
	poller := &Poller{Service: svc, Now: clock, Adapters: map[string]PollAdapter{
		"gmail/new_email": &GmailPollAdapter{Tokens: staticGmailTokens{token: "synthetic-mail-token"}, Client: google.Client(), BaseURL: google.URL, FetchMetadata: true, Now: clock},
	}}
	if res, err := poller.PollOnce(ctx, target); err != nil || !res.Seeded || res.SkippedUnbound || res.Accepted != 0 {
		t.Fatalf("first look = %+v, %v", res, err)
	}
	now = now.Add(time.Minute)
	if res, err := poller.PollOnce(ctx, target); err != nil || res.Accepted != 1 {
		t.Fatalf("look after the mail = %+v, %v", res, err)
	}

	var told []string
	worker := &Worker{Service: svc, Keys: cp, Sender: &Sender{client: &http.Client{Transport: triggerTransport(func(r *http.Request) (*http.Response, error) {
		raw, err := io.ReadAll(r.Body)
		if err != nil {
			return nil, err
		}
		told = append(told, r.URL.String()+" "+string(raw))
		return &http.Response{StatusCode: http.StatusAccepted, Header: http.Header{"Content-Type": []string{"application/json"}}, Body: io.NopCloser(strings.NewReader(`{"runId":"run-1"}`))}, nil
	})}}}
	for range 2 { // The second step finds nothing more to send.
		if _, err := worker.Step(ctx, "org-a"); err != nil {
			t.Fatal(err)
		}
	}
	if len(told) != 1 || !strings.HasPrefix(told[0], "https://control-plane.example.com/agentcc/internal/connector-triggers/deliveries/org-a/agent-a ") || !strings.Contains(told[0], `"subject":"An invoice"`) {
		t.Fatalf("the receiver was told: %q", told)
	}
	page, err := svc.Deliveries(ctx, Scope{Org: "org-a", Agent: "agent-a"}, sub.ID, "", 0)
	if err != nil || len(page.Items) != 1 || page.Items[0].Status != "delivered" || page.Items[0].RunID != "run-1" {
		t.Fatalf("deliveries = %+v, %v", page, err)
	}
}
