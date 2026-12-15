package connectortriggers

import (
	"bytes"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func TestReadVerifiedEvent_HMACReplayWindowAndTamperRejection(t *testing.T) {
	now := time.Date(2026, 12, 5, 14, 0, 0, 0, time.UTC)
	secret := []byte("super-secret-webhook-signing-key-32b")
	body := []byte(`{"id":"evt_123","type":"invoice.paid","data":{"amount":100}}`)

	stripeVendor := Vendor{
		Scheme:           "hmac-sha256",
		Header:           "Stripe-Signature",
		Format:           "stripe-v1",
		Prefix:           "v1=",
		Event:            "invoice.paid",
		EventIDPointer:   "/id",
		EventTypePointer: "/type",
	}

	signStripe := func(ts int64, payload []byte) string {
		mac := hmac.New(sha256.New, secret)
		mac.Write([]byte(fmt.Sprintf("%d.", ts)))
		mac.Write(payload)
		return fmt.Sprintf("t=%d,v1=%s", ts, hex.EncodeToString(mac.Sum(nil)))
	}

	cases := []struct {
		name       string
		ts         int64
		sigBody    []byte
		wantStatus int
	}{
		{"fresh within window (-299s)", now.Unix() - 299, body, 0},
		{"fresh within window (+299s)", now.Unix() + 299, body, 0},
		{"expired replay (-301s)", now.Unix() - 301, body, 401},
		{"future skew (+301s)", now.Unix() + 301, body, 401},
		{"tampered body", now.Unix(), []byte(`{"id":"evt_123","type":"invoice.paid","data":{"amount":999}}`), 401},
	}

	for _, tc := range cases {
		t.Run("stripe_"+tc.name, func(t *testing.T) {
			req := httptest.NewRequest(http.MethodPost, "/webhooks/stripe", bytes.NewReader(body))
			req.Header.Set("Stripe-Signature", signStripe(tc.ts, tc.sigBody))
			rec := httptest.NewRecorder()
			ev, err := ReadVerifiedEvent(rec, req, stripeVendor, secret, "stripe", func() time.Time { return now })
			if tc.wantStatus == 0 {
				if err != nil {
					t.Fatalf("unexpected error: %v", err)
				}
				if ev.ID != "evt_123" || ev.Digest == "" {
					t.Fatalf("unexpected verified event: %+v", ev)
				}
				return
			}
			var trigErr *Error
			if err == nil {
				t.Fatalf("expected error status %d, got nil", tc.wantStatus)
			}
			if e, ok := err.(*Error); ok {
				trigErr = e
			}
			if trigErr == nil || trigErr.Status != tc.wantStatus {
				t.Fatalf("err = %v, want status %d", err, tc.wantStatus)
			}
		})
	}

	// Slack-v0 replay window check.
	slackVendor := Vendor{
		Scheme:           "hmac-sha256",
		Header:           "X-Slack-Signature",
		Format:           "slack-v0",
		Prefix:           "v0=",
		Event:            "app_mention",
		EventIDPointer:   "/event_id",
		EventTypePointer: "/event/type",
	}
	slackBody := []byte(`{"event_id":"Ev01","event":{"type":"app_mention"}}`)
	signSlack := func(ts int64) string {
		mac := hmac.New(sha256.New, secret)
		mac.Write([]byte(fmt.Sprintf("v0:%d:", ts)))
		mac.Write(slackBody)
		return "v0=" + hex.EncodeToString(mac.Sum(nil))
	}

	staleReq := httptest.NewRequest(http.MethodPost, "/webhooks/slack", bytes.NewReader(slackBody))
	staleTS := now.Unix() - 305
	staleReq.Header.Set("X-Slack-Request-Timestamp", fmt.Sprintf("%d", staleTS))
	staleReq.Header.Set("X-Slack-Signature", signSlack(staleTS))
	if _, err := ReadVerifiedEvent(httptest.NewRecorder(), staleReq, slackVendor, secret, "slack", func() time.Time { return now }); err == nil {
		t.Fatal("expected stale Slack webhook to be rejected outside 300s replay window")
	}
}
