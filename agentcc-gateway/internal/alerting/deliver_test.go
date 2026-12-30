package alerting

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestWebhookSigningAndRetry(t *testing.T) {
	var attempts int
	var signature, timestamp, alertID string
	var received []byte
	ts := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		received, _ = io.ReadAll(r.Body)
		attempts++
		signature = r.Header.Get("X-Signature-256")
		timestamp = r.Header.Get("X-Signature-Timestamp")
		alertID = r.Header.Get("X-Alert-ID")
		if attempts < 3 {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		w.WriteHeader(http.StatusNoContent)
	}))
	defer ts.Close()
	secret := "signing-test-secret"
	ch := NewWebhookChannelWithClientAndSecret(ts.Client(), ts.URL, nil, secret)
	if _, err := ch.Deliver(TestAlert(time.Now())); err != nil {
		t.Fatalf("Deliver = %v, want success after retries", err)
	}
	if attempts != 3 || timestamp == "" || signature == "" || alertID == "" {
		t.Fatalf("attempts=%d timestamp=%q signature=%q alertID=%q", attempts, timestamp, signature, alertID)
	}
	mac := hmac.New(sha256.New, []byte(secret))
	_, _ = mac.Write([]byte(alertID + "." + timestamp + "."))
	_, _ = mac.Write(received)
	want := "sha256=" + hex.EncodeToString(mac.Sum(nil))
	if signature != want {
		t.Fatalf("signature = %q, want %q", signature, want)
	}
}

func TestGoogleChatAndPagerDutyPayloads(t *testing.T) {
	var bodies []string
	ts := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		bodies = append(bodies, string(body))
		w.WriteHeader(http.StatusOK)
	}))
	defer ts.Close()
	alert := TestAlert(time.Now())
	if err := NewGoogleChatChannelWithClient(ts.Client(), ts.URL).Send(alert); err != nil {
		t.Fatal(err)
	}
	if err := NewPagerDutyChannelWithClient(ts.Client(), ts.URL, "routing-key").Send(alert); err != nil {
		t.Fatal(err)
	}
	if len(bodies) != 2 || !strings.Contains(bodies[0], "cardsV2") ||
		!strings.Contains(bodies[1], "event_action") ||
		strings.Contains(bodies[1], "routing-key") == false {
		t.Fatalf("unexpected preset payloads: %v", bodies)
	}
}

func TestDeliverReportsStatusAndBody(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusForbidden)
		_, _ = w.Write([]byte("invalid_token\n\x00more"))
	}))
	defer ts.Close()

	status, err := Deliver(NewWebhookChannel(ts.URL, nil), TestAlert(time.Now()))
	if status != http.StatusForbidden {
		t.Fatalf("status = %d, want 403", status)
	}
	var se *StatusError
	if !errors.As(err, &se) || se.Error() != "webhook returned 403" {
		t.Fatalf("err = %v, want a StatusError worded as before", err)
	}
	if se.Body != "invalid_token  more" {
		t.Fatalf("body = %q, want the answer with control characters replaced", se.Body)
	}
}

func TestDeliverSlackTestMessage(t *testing.T) {
	var text string
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var payload map[string]string
		body, _ := io.ReadAll(r.Body)
		_ = json.Unmarshal(body, &payload)
		text = payload["text"]
	}))
	defer ts.Close()

	status, err := Deliver(NewSlackChannel(ts.URL), TestAlert(time.Now()))
	if err != nil || status != http.StatusOK {
		t.Fatalf("Deliver = %d, %v; want 200", status, err)
	}
	if !strings.Contains(text, "Test notification") || !strings.Contains(text, "No alert rule fired") {
		t.Fatalf("slack text %q does not say it is a test", text)
	}
}

func TestDeliverErrorOmitsURL(t *testing.T) {
	// Nothing listens on this port; the error must not repeat the URL, whose
	// path holds the channel's secret.
	ch := NewWebhookChannel("http://127.0.0.1:1/hooks/very-secret-token-value", nil)
	_, err := Deliver(ch, TestAlert(time.Now()))
	if err == nil {
		t.Fatal("Deliver to a closed port succeeded")
	}
	if strings.Contains(err.Error(), "very-secret-token-value") {
		t.Fatalf("error %q repeats the URL", err)
	}
}

func TestDeliverTeamsAdaptiveCardAndAccepted(t *testing.T) {
	var payload map[string]interface{}
	ts := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		_ = json.Unmarshal(body, &payload)
		w.WriteHeader(http.StatusAccepted)
	}))
	defer ts.Close()

	alert := TestAlert(time.Date(2026, 1, 2, 3, 4, 5, 0, time.UTC))
	status, err := Deliver(NewTeamsChannelWithClient(ts.Client(), ts.URL), alert)
	if err != nil || status != http.StatusAccepted {
		t.Fatalf("Deliver = %d, %v; want 202", status, err)
	}
	if payload["type"] != "message" {
		t.Fatalf("envelope type = %v, want message", payload["type"])
	}
	attachments, ok := payload["attachments"].([]interface{})
	if !ok || len(attachments) != 1 {
		t.Fatalf("attachments = %#v, want one attachment", payload["attachments"])
	}
	attachment := attachments[0].(map[string]interface{})
	if attachment["contentType"] != "application/vnd.microsoft.card.adaptive" {
		t.Fatalf("content type = %v, want Adaptive Card", attachment["contentType"])
	}
	content := attachment["content"].(map[string]interface{})
	if content["type"] != "AdaptiveCard" {
		t.Fatalf("card type = %v, want AdaptiveCard", content["type"])
	}
	body, ok := content["body"].([]interface{})
	if !ok || len(body) < 2 {
		t.Fatalf("card body = %#v, want title and facts", content["body"])
	}
}

func TestTeamsURLValidation(t *testing.T) {
	for _, raw := range []string{"http://teams.example/hook", "teams.example/hook", "https://"} {
		if err := validateTeamsURL(raw); err == nil {
			t.Errorf("validateTeamsURL(%q) succeeded", raw)
		}
	}
	if err := validateTeamsURL("https://teams.example/hook"); err != nil {
		t.Fatalf("validateTeamsURL(https) = %v", err)
	}
}

func TestDeliverLogChannel(t *testing.T) {
	status, err := Deliver(&LogChannel{}, TestAlert(time.Now()))
	if status != 0 || err != nil {
		t.Fatalf("log Deliver = %d, %v; want 0, nil", status, err)
	}
}

func TestNewOrgChannelTypes(t *testing.T) {
	client := &http.Client{}
	for kind, want := range map[string]bool{
		"webhook":     true,
		"slack":       true,
		"teams":       true,
		"google_chat": true,
		"pagerduty":   true,
		"log":         true,
		"unknown":     false,
	} {
		_, ok := NewOrgChannel(client, kind, "https://example.com", nil)
		if ok != want {
			t.Errorf("NewOrgChannel(%q) ok = %v, want %v", kind, ok, want)
		}
	}
}

func TestRealAlertPayloadHasNoTestField(t *testing.T) {
	body, _ := json.Marshal(Alert{Name: "x"})
	if strings.Contains(string(body), `"test"`) {
		t.Fatalf("a real alert carries the test field: %s", body)
	}
}
