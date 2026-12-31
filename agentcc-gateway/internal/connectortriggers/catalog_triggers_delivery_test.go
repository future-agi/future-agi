package connectortriggers

import (
	"bytes"
	"crypto/hmac"
	"crypto/sha1"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

// setPointer writes value at an RFC6901 pointer; a numeric field is an array index.
func setPointer(root map[string]any, path string, value string) {
	fields := strings.Split(path[1:], "/")
	var set func(node any, i int) any
	set = func(node any, i int) any {
		if i == len(fields) {
			return value
		}
		if n, err := strconv.Atoi(fields[i]); err == nil {
			list, _ := node.([]any)
			for len(list) <= n {
				list = append(list, nil)
			}
			list[n] = set(list[n], i+1)
			return list
		}
		object, _ := node.(map[string]any)
		if object == nil {
			object = map[string]any{}
		}
		object[fields[i]] = set(object[fields[i]], i+1)
		return object
	}
	set(root, 0)
}

// signedDelivery builds the request a vendor following the record would send.
func signedDelivery(t *testing.T, v Vendor, key []byte, id, event string, now time.Time) *http.Request {
	t.Helper()
	const target = "/hook"
	headerIdentity := v.IdentitySource == "headers" || v.IdentitySource == "github-headers"
	payload := map[string]any{"note": "synthetic"}
	if !headerIdentity {
		setPointer(payload, v.EventIDPointer, id)
		setPointer(payload, v.EventTypePointer, event)
	}
	if v.OccurredAtPointer != "" {
		setPointer(payload, v.OccurredAtPointer, now.Format(time.RFC3339))
	}
	body, err := json.Marshal(payload)
	if err != nil {
		t.Fatal(err)
	}
	contentType := "application/json"
	if v.Format == "twilio-sha1" {
		form := url.Values{strings.TrimPrefix(v.EventIDPointer, "/"): {id}, strings.TrimPrefix(v.EventTypePointer, "/"): {event}}
		body, contentType = []byte(form.Encode()), "application/x-www-form-urlencoded"
	}
	r := httptest.NewRequest(http.MethodPost, target, bytes.NewReader(body))
	r.Header.Set("Content-Type", contentType)
	mac := func(message []byte) []byte {
		h := hmac.New(sha256.New, key)
		_, _ = h.Write(message)
		return h.Sum(nil)
	}
	stamp := strconv.FormatInt(now.Unix(), 10)
	switch v.Format {
	case "raw":
		digest := hex.EncodeToString(mac(body))
		if v.Encoding == "base64" {
			digest = base64.StdEncoding.EncodeToString(mac(body))
		}
		r.Header.Set(v.Header, v.Prefix+digest)
	case "stripe-v1":
		r.Header.Set(v.Header, "t="+stamp+",v1="+hex.EncodeToString(mac([]byte(stamp+"."+string(body)))))
	case "slack-v0":
		r.Header.Set("X-Slack-Request-Timestamp", stamp)
		r.Header.Set(v.Header, "v0="+hex.EncodeToString(mac([]byte("v0:"+stamp+":"+string(body)))))
	case "twilio-sha1":
		names := []string{strings.TrimPrefix(v.EventIDPointer, "/"), strings.TrimPrefix(v.EventTypePointer, "/")}
		values := map[string]string{names[0]: id, names[1]: event}
		slices.Sort(names)
		message := v.PublicURL + target
		for _, name := range names {
			message += name + values[name]
		}
		h := hmac.New(sha1.New, key)
		_, _ = h.Write([]byte(message))
		r.Header.Set(v.Header, base64.StdEncoding.EncodeToString(h.Sum(nil)))
	default:
		t.Fatalf("no signer for format %q", v.Format)
	}
	switch v.IdentitySource {
	case "headers":
		r.Header.Set(v.EventIDHeader, id)
		r.Header.Set(v.EventTypeHeader, event)
	case "github-headers":
		r.Header.Set("X-GitHub-Delivery", id)
		r.Header.Set("X-GitHub-Event", event)
	}
	return r
}

// TestCatalogWebhookTriggersVerify sends a delivery signed as each shipped
// record describes through the production ingress. It proves a record can be
// verified by this gateway; that the vendor signs that way is the record's
// citation, not this test's claim.
func TestCatalogWebhookTriggersVerify(t *testing.T) {
	cat, err := manifest.LoadDir(os.DirFS("../../catalog/connectors"))
	if err != nil {
		t.Fatal(err)
	}
	now := time.Date(2026, 12, 31, 12, 0, 0, 0, time.UTC)
	clock := func() time.Time { return now }
	key, wrong := []byte("0123456789abcdef0123456789abcdef"), []byte("fedcba9876543210fedcba9876543210")
	plane := &ControlPlane{}
	apps, events := map[string]bool{}, 0
	refused := func(t *testing.T, what string, r *http.Request, v Vendor, k []byte, status int) {
		t.Helper()
		_, err := ReadVerifiedEvent(httptest.NewRecorder(), r, v, k, "conn", clock)
		var e *Error
		if !errors.As(err, &e) || e.Status != status {
			t.Errorf("%s: got %v, want status %d", what, err, status)
		}
	}
	for _, app := range cat.Apps {
		for _, p := range app.Providers {
			for _, ev := range manifest.TriggerEvents(app, p, plane.adapterAuthorizer(app.ID)) {
				if ev.Delivery != "webhook" {
					continue
				}
				apps[app.ID] = true
				events++
				t.Run(app.ID+"/"+ev.Event, func(t *testing.T) {
					v := vendorFromManifest(ev)
					if v.Format == "twilio-sha1" {
						v.PublicURL = "https://gateway.example"
					}
					got, err := ReadVerifiedEvent(httptest.NewRecorder(), signedDelivery(t, v, key, "evt-1", ev.Event, now), v, key, "conn", clock)
					if err != nil || got.ID != "evt-1" {
						t.Fatalf("signed delivery refused: %+v, %v", got, err)
					}
					refused(t, "another key", signedDelivery(t, v, wrong, "evt-1", ev.Event, now), v, key, 401)
					refused(t, "another event", signedDelivery(t, v, key, "evt-1", ev.Event+"-other", now), v, key, 400)
					unsigned := signedDelivery(t, v, key, "evt-1", ev.Event, now)
					unsigned.Header.Del(v.Header)
					refused(t, "no signature", unsigned, v, key, 401)
					if v.Format == "stripe-v1" || v.Format == "slack-v0" {
						refused(t, "stale signature", signedDelivery(t, v, key, "evt-1", ev.Event, now.Add(-10*time.Minute)), v, key, 401)
					}
				})
			}
		}
	}
	if len(apps) < 66 || events < 148 {
		t.Errorf("verified %d webhook apps and %d events; want at least 66 and 148", len(apps), events)
	}
}

// TestCatalogWebhookTriggersVerifyDocumentedHeaders pins literal headers in the
// shape the vendor documents. The test above builds its header from the record,
// so a record with the wrong prefix would still agree with itself there.
func TestCatalogWebhookTriggersVerifyDocumentedHeaders(t *testing.T) {
	cat, err := manifest.LoadDir(os.DirFS("../../catalog/connectors"))
	if err != nil {
		t.Fatal(err)
	}
	key := []byte("0123456789abcdef0123456789abcdef")
	for _, c := range []struct {
		app, provider, event, id, body string
		headers                        map[string]string
		refused                        string // the same signature in a shape the vendor does not send
	}{
		{
			// https://docs.mollie.com/reference/webhooks-new: "sha256=<hex>".
			app: "mollie", provider: "mcp", event: "payment-link.paid", id: "event_GvJ8WHrp5isUdRub9CJyH",
			body:    `{"resource":"event","id":"event_GvJ8WHrp5isUdRub9CJyH","type":"payment-link.paid"}`,
			headers: map[string]string{"X-Mollie-Signature": "sha256=afd067bb2a860b3767d3b0bd61bbbfb4d6d7a91827238943ad8de4688cbb5f83"},
			refused: "afd067bb2a860b3767d3b0bd61bbbfb4d6d7a91827238943ad8de4688cbb5f83",
		},
		{
			// https://scrapfly.io/docs/crawler-api/webhook: uppercase hex, event id and name in headers.
			app: "scrapfly", provider: "api-key", event: "crawler_finished", id: "7c9e6679-7425-40de-944b-e07fc1f90ae7",
			body: `{"event":"crawler_finished","payload":{"crawler_uuid":"60cf1121-9de4-43fc-a0c6-7dda1721a65b"}}`,
			headers: map[string]string{
				"X-Scrapfly-Webhook-Signature": "7DABA7D730DEBE17087CCBD260A1F3529B1D8833145F29B0E71E2C0E187FC310",
				"X-Scrapfly-Webhook-Job-Id":    "7c9e6679-7425-40de-944b-e07fc1f90ae7",
				"X-Scrapfly-Crawl-Event-Name":  "crawler_finished",
			},
			refused: "sha256=7daba7d730debe17087ccbd260a1f3529b1d8833145f29b0e71e2c0e187fc310",
		},
	} {
		t.Run(c.app, func(t *testing.T) {
			i := slices.IndexFunc(cat.App(c.app).Provider(c.provider).Triggers.Events, func(e manifest.TriggerEvent) bool { return e.Event == c.event })
			if i < 0 {
				t.Fatalf("no event %s", c.event)
			}
			v := vendorFromManifest(cat.App(c.app).Provider(c.provider).Triggers.Events[i])
			send := func(signature string) (VerifiedEvent, error) {
				r := httptest.NewRequest(http.MethodPost, "/hook", strings.NewReader(c.body))
				for name, value := range c.headers {
					r.Header.Set(name, value)
				}
				if signature != "" {
					r.Header.Set(v.Header, signature)
				}
				return ReadVerifiedEvent(httptest.NewRecorder(), r, v, key, "conn", time.Now)
			}
			if got, err := send(""); err != nil || got.ID != c.id {
				t.Errorf("documented header refused: %+v, %v", got, err)
			}
			var e *Error
			if _, err := send(c.refused); !errors.As(err, &e) || e.Status != 401 {
				t.Errorf("undocumented header shape: got %v, want 401", err)
			}
		})
	}
}
