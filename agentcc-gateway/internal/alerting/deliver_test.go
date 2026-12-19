package alerting

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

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

func TestDeliverLogChannel(t *testing.T) {
	status, err := Deliver(&LogChannel{}, TestAlert(time.Now()))
	if status != 0 || err != nil {
		t.Fatalf("log Deliver = %d, %v; want 0, nil", status, err)
	}
}

func TestNewOrgChannelTypes(t *testing.T) {
	client := &http.Client{}
	for kind, want := range map[string]bool{"webhook": true, "slack": true, "log": true, "teams": false} {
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
