package connectortriggers

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

type top30WebhookResolver struct {
	bindings map[string]Binding
}

func (r *top30WebhookResolver) Resolve(_ context.Context, scope Scope, connector, event, id string) (Binding, error) {
	b, ok := r.bindings[connector+":"+event]
	if !ok {
		return Binding{}, notFound
	}
	b.Endpoint.Org = scope.Org
	b.Endpoint.ConnectorID = connector
	b.Endpoint.Event = event
	b.Agent = scope.Agent
	b.SecretRef = "secret-" + connector + "-" + id
	return b, nil
}

func signHMACSHA256Hex(key, payload []byte) string {
	mac := hmac.New(sha256.New, key)
	_, _ = mac.Write(payload)
	return hex.EncodeToString(mac.Sum(nil))
}

func makeCitedTriggerEvent(ev manifest.TriggerEvent, url string) manifest.TriggerEvent {
	facts := []string{"event", "description", "delivery", "signature.scheme", "payload.eventIdPointer", "payload.eventTypePointer"}
	if ev.Signature.Scheme == "hmac-sha256" {
		facts = append(facts, "signature.header", "signature.prefix", "signature.format")
	}
	if ev.Payload.IdentitySource != "" {
		facts = append(facts, "payload.identitySource")
	}
	for _, f := range facts {
		ev.Sources = append(ev.Sources, manifest.Source{Fact: f, URL: url, FetchedAt: "2026-12-18"})
	}
	return ev
}

// TestTop30TriggersEndToEndDelivery verifies end-to-end trigger verification,
// replay deduplication, durable queueing, and signed webhook delivery for
// Gmail new_email (poll), Slack new_message (slack-v0), GitHub new_issue
// (github-headers + sha256=), and Jira issue_created (X-Hub-Signature sha256=).
func TestTop30TriggersEndToEndDelivery(t *testing.T) {
	now := time.Date(2026, 12, 18, 15, 0, 0, 0, time.UTC)
	store := &subscriptionMemory{rows: map[string][]byte{}}
	scope := Scope{Org: "org-top30", Agent: "agent-top30", Actor: "user-top30"}

	slackPrefix := "v0="
	sha256Prefix := "sha256="

	gmailEv := makeCitedTriggerEvent(manifest.TriggerEvent{
		Event:       "new_email",
		Description: "A new email message arrived in the connected Gmail mailbox.",
		Delivery:    "poll",
		Signature:   manifest.TriggerSignature{Scheme: "none"},
		Payload:     manifest.TriggerPayload{EventIDPointer: "/id", EventTypePointer: "/type", IdentitySource: "payload"},
	}, "https://developers.google.com/workspace/gmail/api/guides/sync")

	slackEv := makeCitedTriggerEvent(manifest.TriggerEvent{
		Event:       "message",
		Description: "A new message was posted in a Slack channel.",
		Delivery:    "webhook",
		Signature:   manifest.TriggerSignature{Scheme: "hmac-sha256", Header: "X-Slack-Signature", Prefix: &slackPrefix, Format: "slack-v0"},
		Payload:     manifest.TriggerPayload{EventIDPointer: "/event_id", EventTypePointer: "/event/type", IdentitySource: "payload"},
	}, "https://api.slack.com/events/message")

	githubEv := makeCitedTriggerEvent(manifest.TriggerEvent{
		Event:       "issues",
		Description: "An issue was opened or updated in a GitHub repository.",
		Delivery:    "webhook",
		Signature:   manifest.TriggerSignature{Scheme: "hmac-sha256", Header: "X-Hub-Signature-256", Prefix: &sha256Prefix, Format: "raw"},
		Payload:     manifest.TriggerPayload{EventIDPointer: "/id", EventTypePointer: "/type", IdentitySource: "github-headers"},
	}, "https://docs.github.com/en/webhooks/webhook-events-and-payloads")

	jiraEv := makeCitedTriggerEvent(manifest.TriggerEvent{
		Event:       "issue_created",
		Description: "A new issue was created in a Jira project.",
		Delivery:    "webhook",
		Signature:   manifest.TriggerSignature{Scheme: "hmac-sha256", Header: "X-Hub-Signature", Prefix: &sha256Prefix, Format: "raw"},
		Payload:     manifest.TriggerPayload{EventIDPointer: "/issue/id", EventTypePointer: "/webhookEvent", IdentitySource: "payload"},
	}, "https://developer.atlassian.com/cloud/jira/platform/webhooks/")

	resolver := &top30WebhookResolver{
		bindings: map[string]Binding{
			"conn-gmail:new_email": {
				Endpoint:          Endpoint{Org: scope.Org, Account: "acct-gmail", ConnectorID: "conn-gmail", ProviderID: "gmail", ID: "ep-gmail", KeyEpoch: "ep-1", Event: "new_email"},
				Active:            true,
				Destination:       "https://receiver.example/gmail",
				App:               &manifest.App{ID: "gmail", Vendor: manifest.Vendor{Domains: []string{"google.com", "gmail.googleapis.com"}}},
				Provider:          &manifest.Provider{App: "gmail", ID: "futureagi-rest", Triggers: &manifest.Triggers{Events: []manifest.TriggerEvent{gmailEv}}},
				AdapterAuthorized: func(e manifest.TriggerEvent) bool { return e.Delivery == "poll" },
			},
			"conn-slack:message": {
				Endpoint:          Endpoint{Org: scope.Org, Account: "acct-slack", ConnectorID: "conn-slack", ProviderID: "slack", ID: "ep-slack", KeyEpoch: "ep-1", Event: "message"},
				Active:            true,
				Destination:       "https://receiver.example/slack",
				App:               &manifest.App{ID: "slack", Vendor: manifest.Vendor{Domains: []string{"slack.com"}}},
				Provider:          &manifest.Provider{App: "slack", ID: "mcp", Triggers: &manifest.Triggers{Events: []manifest.TriggerEvent{slackEv}}},
				AdapterAuthorized: func(e manifest.TriggerEvent) bool { return e.Delivery == "webhook" },
			},
			"conn-github:issues": {
				Endpoint:          Endpoint{Org: scope.Org, Account: "acct-github", ConnectorID: "conn-github", ProviderID: "github", ID: "ep-github", KeyEpoch: "ep-1", Event: "issues"},
				Active:            true,
				Destination:       "https://receiver.example/github",
				App:               &manifest.App{ID: "github", Vendor: manifest.Vendor{Domains: []string{"github.com"}}},
				Provider:          &manifest.Provider{App: "github", ID: "remote-pat", Triggers: &manifest.Triggers{Events: []manifest.TriggerEvent{githubEv}}},
				AdapterAuthorized: func(e manifest.TriggerEvent) bool { return e.Delivery == "webhook" },
			},
			"conn-jira:issue_created": {
				Endpoint:          Endpoint{Org: scope.Org, Account: "acct-jira", ConnectorID: "conn-jira", ProviderID: "jira", ID: "ep-jira", KeyEpoch: "ep-1", Event: "issue_created"},
				Active:            true,
				Destination:       "https://receiver.example/jira",
				App:               &manifest.App{ID: "jira", Vendor: manifest.Vendor{Domains: []string{"atlassian.com", "atlassian.net"}}},
				Provider:          &manifest.Provider{App: "jira", ID: "futureagi-rest", Triggers: &manifest.Triggers{Events: []manifest.TriggerEvent{jiraEv}}},
				AdapterAuthorized: func(e manifest.TriggerEvent) bool { return e.Delivery == "webhook" },
			},
		},
	}

	svc := &Service{
		Store:    store,
		Resolver: resolver,
		Codec:    &subscriptionCodec{},
		Now:      func() time.Time { return now },
	}

	type receivedDelivery struct {
		URL       string
		Signature string
		Body      map[string]any
	}
	var mu sync.Mutex
	received := map[string]receivedDelivery{}
	sender := &Sender{client: &http.Client{Transport: triggerTransport(func(r *http.Request) (*http.Response, error) {
		raw, _ := io.ReadAll(r.Body)
		var parsed map[string]any
		_ = json.Unmarshal(raw, &parsed)
		mu.Lock()
		received[r.URL.String()] = receivedDelivery{
			URL:       r.URL.String(),
			Signature: r.Header.Get("X-Omega-Trigger-Signature"),
			Body:      parsed,
		}
		mu.Unlock()
		return &http.Response{
			StatusCode: http.StatusAccepted,
			Body:       io.NopCloser(strings.NewReader(`{"runId":"run-e2e-ok"}`)),
			Header:     http.Header{},
		}, nil
	})}}
	worker := &Worker{Service: svc, Sender: sender, Keys: &workerKeys{}}
	ctx := context.Background()

	// Create all 4 subscriptions.
	subGmail, err := svc.Create(ctx, scope, []byte(`{"connectorId":"conn-gmail","event":"new_email"}`))
	if err != nil {
		t.Fatalf("create gmail sub: %v", err)
	}
	subSlack, err := svc.Create(ctx, scope, []byte(`{"connectorId":"conn-slack","event":"message"}`))
	if err != nil {
		t.Fatalf("create slack sub: %v", err)
	}
	subGitHub, err := svc.Create(ctx, scope, []byte(`{"connectorId":"conn-github","event":"issues"}`))
	if err != nil {
		t.Fatalf("create github sub: %v", err)
	}
	subJira, err := svc.Create(ctx, scope, []byte(`{"connectorId":"conn-jira","event":"issue_created"}`))
	if err != nil {
		t.Fatalf("create jira sub: %v", err)
	}

	// 1. Gmail new_email (poll runtime)
	gmailSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/gmail/v1/users/me/profile":
			_, _ = w.Write([]byte(`{"emailAddress":"ops@example.test","historyId":"700"}`))
		case "/gmail/v1/users/me/history":
			_, _ = w.Write([]byte(`{"history":[{"id":"701","messagesAdded":[{"message":{"id":"gmail-msg-e2e","threadId":"thr-e2e"}}]}],"historyId":"701"}`))
		case "/gmail/v1/users/me/messages/gmail-msg-e2e":
			_, _ = w.Write([]byte(`{"id":"gmail-msg-e2e","threadId":"thr-e2e","payload":{"headers":[{"name":"Subject","value":"E2E Gmail Trigger"}]}}`))
		}
	}))
	defer gmailSrv.Close()
	gmailAdapter := &GmailPollAdapter{
		Tokens:        staticGmailTokens{token: "ya29.e2e-gmail-token"},
		Client:        gmailSrv.Client(),
		BaseURL:       gmailSrv.URL,
		FetchMetadata: true,
		Now:           func() time.Time { return now },
	}
	poller := &Poller{
		Service:  svc,
		Adapters: map[string]PollAdapter{"gmail/new_email": gmailAdapter},
		Interval: 30 * time.Second,
		Now:      func() time.Time { return now },
	}
	gmailTarget := PollTarget{Endpoint: resolver.bindings["conn-gmail:new_email"].Endpoint, Delivery: "poll"}
	if _, err := poller.PollOnce(ctx, gmailTarget); err != nil {
		t.Fatalf("gmail seed: %v", err)
	}
	now = now.Add(31 * time.Second)
	resGmail, err := poller.PollOnce(ctx, gmailTarget)
	if err != nil || resGmail.Accepted != 1 {
		t.Fatalf("gmail incremental poll: %+v %v", resGmail, err)
	}

	// 2. Slack new_message (slack-v0 HMAC-SHA256)
	slackKey := []byte("slack-signing-secret-0123456789abcdef")
	slackBody := []byte(`{"event_id":"EvSlackMsg01","type":"event_callback","event":{"type":"message","channel":"C01OPS","user":"U01BOT","text":"Deploy started"}}`)
	slackTS := strconv.FormatInt(now.Unix(), 10)
	slackSig := "v0=" + signHMACSHA256Hex(slackKey, append([]byte("v0:"+slackTS+":"), slackBody...))
	slackReq := httptest.NewRequest(http.MethodPost, "/v1/connectors/triggers/ep-slack", bytes.NewReader(slackBody))
	slackReq.Header.Set("Content-Type", "application/json")
	slackReq.Header.Set("X-Slack-Request-Timestamp", slackTS)
	slackReq.Header.Set("X-Slack-Signature", slackSig)
	slackVendor := Vendor{Scheme: "hmac-sha256", Header: "X-Slack-Signature", Prefix: "v0=", Format: "slack-v0", Event: "message", IdentitySource: "payload", EventIDPointer: "/event_id", EventTypePointer: "/event/type"}
	slackVerified, err := ReadVerifiedEvent(httptest.NewRecorder(), slackReq, slackVendor, slackKey, "conn-slack", func() time.Time { return now })
	if err != nil {
		t.Fatalf("slack ReadVerifiedEvent: %v", err)
	}
	if ids, dup, err := svc.Accept(ctx, resolver.bindings["conn-slack:message"].Endpoint, slackVerified); err != nil || dup || len(ids) != 1 {
		t.Fatalf("slack Accept: ids=%v dup=%v err=%v", ids, dup, err)
	}
	if _, dup, err := svc.Accept(ctx, resolver.bindings["conn-slack:message"].Endpoint, slackVerified); err != nil || !dup {
		t.Fatalf("slack replay dedup failed: dup=%v err=%v", dup, err)
	}

	// 3. GitHub new_issue (issues opened via X-Hub-Signature-256 + github-headers)
	ghKey := []byte("github-webhook-secret-0123456789abcdef")
	ghBody := []byte(`{"action":"opened","issue":{"id":9001,"number":42,"title":"Track trigger E2E"},"repository":{"full_name":"acme/gateway"}}`)
	ghReq := httptest.NewRequest(http.MethodPost, "/v1/connectors/triggers/ep-github", bytes.NewReader(ghBody))
	ghReq.Header.Set("Content-Type", "application/json")
	ghReq.Header.Set("X-GitHub-Delivery", "gh-delivery-001")
	ghReq.Header.Set("X-GitHub-Event", "issues")
	ghReq.Header.Set("X-Hub-Signature-256", "sha256="+signHMACSHA256Hex(ghKey, ghBody))
	ghVendor := Vendor{Scheme: "hmac-sha256", Header: "X-Hub-Signature-256", Prefix: "sha256=", Format: "raw", Event: "issues", IdentitySource: "github-headers", EventIDPointer: "/id", EventTypePointer: "/type"}
	ghVerified, err := ReadVerifiedEvent(httptest.NewRecorder(), ghReq, ghVendor, ghKey, "conn-github", func() time.Time { return now })
	if err != nil {
		t.Fatalf("github ReadVerifiedEvent: %v", err)
	}
	if ids, dup, err := svc.Accept(ctx, resolver.bindings["conn-github:issues"].Endpoint, ghVerified); err != nil || dup || len(ids) != 1 {
		t.Fatalf("github Accept: ids=%v dup=%v err=%v", ids, dup, err)
	}
	if _, dup, err := svc.Accept(ctx, resolver.bindings["conn-github:issues"].Endpoint, ghVerified); err != nil || !dup {
		t.Fatalf("github replay dedup failed: dup=%v err=%v", dup, err)
	}

	// 4. Jira issue_created (X-Hub-Signature sha256= + /issue/id + /webhookEvent)
	jiraKey := []byte("jira-webhook-secret-0123456789abcdef")
	jiraBody := []byte(`{"webhookEvent":"issue_created","issue":{"id":"10099","key":"ENG-99","fields":{"summary":"Verify Jira trigger"}}}`)
	jiraReq := httptest.NewRequest(http.MethodPost, "/v1/connectors/triggers/ep-jira", bytes.NewReader(jiraBody))
	jiraReq.Header.Set("Content-Type", "application/json")
	jiraReq.Header.Set("X-Hub-Signature", "sha256="+signHMACSHA256Hex(jiraKey, jiraBody))
	jiraVendor := Vendor{Scheme: "hmac-sha256", Header: "X-Hub-Signature", Prefix: "sha256=", Format: "raw", Event: "issue_created", IdentitySource: "payload", EventIDPointer: "/issue/id", EventTypePointer: "/webhookEvent"}
	jiraVerified, err := ReadVerifiedEvent(httptest.NewRecorder(), jiraReq, jiraVendor, jiraKey, "conn-jira", func() time.Time { return now })
	if err != nil {
		t.Fatalf("jira ReadVerifiedEvent: %v", err)
	}
	if ids, dup, err := svc.Accept(ctx, resolver.bindings["conn-jira:issue_created"].Endpoint, jiraVerified); err != nil || dup || len(ids) != 1 {
		t.Fatalf("jira Accept: ids=%v dup=%v err=%v", ids, dup, err)
	}
	if _, dup, err := svc.Accept(ctx, resolver.bindings["conn-jira:issue_created"].Endpoint, jiraVerified); err != nil || !dup {
		t.Fatalf("jira replay dedup failed: dup=%v err=%v", dup, err)
	}

	// Drain all 4 queued deliveries via Worker -> Sender.
	for i := 0; i < 4; i++ {
		workerStep(t, worker, scope.Org, true)
	}
	workerStep(t, worker, scope.Org, false)

	// Assert all 4 destinations received signed envelopes and durable "delivered" receipts.
	for _, tc := range []struct {
		name  string
		dest  string
		event string
		subID string
	}{
		{"gmail", "https://receiver.example/gmail", "new_email", subGmail.ID},
		{"slack", "https://receiver.example/slack", "message", subSlack.ID},
		{"github", "https://receiver.example/github", "issues", subGitHub.ID},
		{"jira", "https://receiver.example/jira", "issue_created", subJira.ID},
	} {
		del, ok := received[tc.dest]
		if !ok {
			t.Fatalf("%s trigger was not delivered to %s", tc.name, tc.dest)
		}
		if del.Signature == "" {
			t.Fatalf("%s trigger delivery missing HMAC signature", tc.name)
		}
		if del.Body["event"] != tc.event {
			t.Fatalf("%s trigger event = %v, want %s", tc.name, del.Body["event"], tc.event)
		}
		page, err := svc.Deliveries(ctx, scope, tc.subID, "", 0)
		if err != nil || len(page.Items) != 1 || page.Items[0].Status != "delivered" || page.Items[0].RunID != "run-e2e-ok" {
			t.Fatalf("%s trigger receipt invalid: %+v err=%v", tc.name, page, err)
		}
	}
}
