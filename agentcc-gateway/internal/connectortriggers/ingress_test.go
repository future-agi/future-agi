package connectortriggers

import (
	"bytes"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"
	"time"
)

func triggerKey(t *testing.T) []byte {
	t.Helper()
	key := make([]byte, 32)
	if _, err := rand.Read(key); err != nil {
		t.Fatal(err)
	}
	return key
}

func vendorMAC(key, body []byte) string {
	h := hmac.New(sha256.New, key)
	_, _ = h.Write(body)
	return hex.EncodeToString(h.Sum(nil))
}

func rawVendor() Vendor {
	return Vendor{Scheme: "hmac-sha256", Header: "X-Fixture-Signature", Prefix: "sha256=", Format: "raw",
		Event: "fixture.created", EventIDPointer: "/id", EventTypePointer: "/type"}
}

func vendorRequest(body []byte, v Vendor, signature string) *http.Request {
	r := httptest.NewRequest(http.MethodPost, "/v1/connectors/triggers/fixture", bytes.NewReader(body))
	r.Header.Set(v.Header, signature)
	return r
}

func readFixtureEvent(w http.ResponseWriter, r *http.Request, v Vendor, key []byte, connector string, now time.Time) (VerifiedEvent, error) {
	return ReadVerifiedEvent(w, r, v, key, connector, func() time.Time { return now })
}

type clockedFixtureBody struct {
	io.Reader
	after func()
}

func (b clockedFixtureBody) Read(p []byte) (int, error) {
	n, err := b.Reader.Read(p)
	if err == io.EOF {
		b.after()
	}
	return n, err
}
func (clockedFixtureBody) Close() error { return nil }

func TestTriggerClockAfterBodyRead(t *testing.T) {
	v, key := rawVendor(), triggerKey(t)
	v.Format, v.Prefix = "stripe-v1", "v1="
	body := []byte(`{"id":"evt-1","type":"fixture.created"}`)
	now := time.Unix(1_800_000_000, 0)
	timestamp := strconv.FormatInt(now.Unix(), 10)
	signature := "t=" + timestamp + ",v1=" + vendorMAC(key, append([]byte(timestamp+"."), body...))
	r := vendorRequest(body, v, signature)
	r.Body = clockedFixtureBody{Reader: bytes.NewReader(body), after: func() { now = now.Add(301 * time.Second) }}
	_, err := ReadVerifiedEvent(httptest.NewRecorder(), r, v, key, "connector-a", func() time.Time { return now })
	requireTriggerStatus(t, err, http.StatusUnauthorized)
	_, err = ReadVerifiedEvent(httptest.NewRecorder(), vendorRequest(body, v, signature), v, key, "connector-a", nil)
	requireTriggerStatus(t, err, http.StatusServiceUnavailable)
}

func requireTriggerStatus(t *testing.T, err error, want int) {
	t.Helper()
	var refusal *Error
	if !errors.As(err, &refusal) || refusal.Status != want {
		t.Fatalf("error = %v; want safe status %d", err, want)
	}
}

// This exercises the verification primitive, not an HTTP mount or durable inbox.
func TestTriggerSignatureBeforeParse(t *testing.T) {
	v, key := rawVendor(), triggerKey(t)
	now := time.Unix(1_800_000_000, 0)
	badJSON := []byte(`{"unterminated":`)
	for _, signature := range []string{"", "sha256=" + strings.Repeat("0", 64), "sha256=not-hex"} {
		event, err := readFixtureEvent(httptest.NewRecorder(), vendorRequest(badJSON, v, signature), v, key, "connector-a", now)
		requireTriggerStatus(t, err, http.StatusUnauthorized)
		if event.ID != "" || event.Envelope != nil {
			t.Fatal("unverified data escaped the verifier")
		}
	}
	_, err := readFixtureEvent(httptest.NewRecorder(), vendorRequest(badJSON, v, v.Prefix+vendorMAC(key, badJSON)), v, key, "connector-a", now)
	requireTriggerStatus(t, err, http.StatusBadRequest)
	body := []byte(`{"id":"evt-1","type":"fixture.created"}`)
	r := vendorRequest(body, v, v.Prefix+vendorMAC(key, body))
	r.Header.Add(v.Header, r.Header.Get(v.Header))
	_, err = readFixtureEvent(httptest.NewRecorder(), r, v, key, "connector-a", now)
	requireTriggerStatus(t, err, http.StatusUnauthorized)
	r = vendorRequest(body, v, v.Prefix+vendorMAC(key, body))
	r.Header.Set("Content-Encoding", "gzip")
	_, err = readFixtureEvent(httptest.NewRecorder(), r, v, key, "connector-a", now)
	requireTriggerStatus(t, err, http.StatusUnsupportedMediaType)
}

func TestTriggerBodyCap(t *testing.T) {
	v, key := rawVendor(), triggerKey(t)
	for _, length := range []int64{-1, 1} {
		r := vendorRequest(bytes.Repeat([]byte("x"), MaxBodyBytes+1), v, "")
		r.ContentLength = length
		_, err := readFixtureEvent(httptest.NewRecorder(), r, v, key, "connector-a", time.Now())
		requireTriggerStatus(t, err, http.StatusRequestEntityTooLarge)
	}
	// The raw input fits, but the normalized envelope does not. No acceptance
	// result may escape for a body the EE receiver cannot accept.
	prefix, suffix := `{"id":"evt","type":"fixture.created","data":"`, `"}`
	body := []byte(prefix + strings.Repeat("x", MaxBodyBytes-len(prefix)-len(suffix)) + suffix)
	_, err := readFixtureEvent(httptest.NewRecorder(), vendorRequest(body, v, v.Prefix+vendorMAC(key, body)), v, key, "connector-a", time.Now())
	requireTriggerStatus(t, err, http.StatusRequestEntityTooLarge)
}

func TestTriggerVendorFormats(t *testing.T) {
	key := triggerKey(t)
	now := time.Unix(1_800_000_000, 0)
	body := []byte(`{"id":"evt-1","type":"fixture.created","created":1800000000}`)
	v := rawVendor()
	v.Format, v.Header, v.Prefix, v.OccurredAtPointer = "stripe-v1", "Stripe-Signature", "v1=", "/created"
	stripe := func(timestamp string) string {
		return "t=" + timestamp + ",v1=" + vendorMAC(key, append([]byte(timestamp+"."), body...))
	}
	for _, offset := range []int64{-301, -300, 0, 300, 301} {
		sig := stripe(strconv.FormatInt(now.Unix()+offset, 10))
		event, err := readFixtureEvent(httptest.NewRecorder(), vendorRequest(body, v, sig), v, key, "connector-a", now)
		if offset < -300 || offset > 300 {
			requireTriggerStatus(t, err, http.StatusUnauthorized)
		} else if err != nil || event.ID != "evt-1" {
			t.Fatalf("offset %d: event=%+v error=%v", offset, event, err)
		}
	}
	ts := strconv.FormatInt(now.Unix(), 10)
	good := stripe(ts)
	for _, sig := range []string{
		good + ",t=" + ts,
		stripe("0" + ts),
		stripe("+" + ts),
		stripe("9223372036854775807"),
		stripe("-9223372036854775808"),
		"t=" + ts,
		good + strings.Repeat(",v1="+strings.Repeat("0", 64), 8),
		good + ",v1=not-hex",
		strings.Repeat("x", 4097),
	} {
		_, err := readFixtureEvent(httptest.NewRecorder(), vendorRequest(body, v, sig), v, key, "connector-a", now)
		requireTriggerStatus(t, err, http.StatusUnauthorized)
	}
	for _, sig := range []string{good + ",v1=" + strings.Repeat("0", 64), "t=" + ts + ",v1=" + strings.Repeat("0", 64) + "," + strings.Split(good, ",")[1]} {
		if _, err := readFixtureEvent(httptest.NewRecorder(), vendorRequest(body, v, sig), v, key, "connector-a", now); err != nil {
			t.Fatalf("multiple bounded v1 candidates: %v", err)
		}
	}
	_, err := readFixtureEvent(httptest.NewRecorder(), vendorRequest(append(body, ' '), v, good), v, key, "connector-a", now)
	requireTriggerStatus(t, err, http.StatusUnauthorized)
	v = rawVendor()
	_, err = readFixtureEvent(httptest.NewRecorder(), vendorRequest(append(body, ' '), v, v.Prefix+vendorMAC(key, body)), v, key, "connector-a", now)
	requireTriggerStatus(t, err, http.StatusUnauthorized)
}

func TestTriggerGithubDigestIdentity(t *testing.T) {
	v, key := rawVendor(), triggerKey(t)
	v.IdentitySource, v.Event, v.EventTypePointer = "github-headers", "push", "/type"
	body := []byte(`{"repository":{"id":123},"org":"untrusted-org","connectorId":"untrusted-connector"}`)
	read := func(id, event string) (VerifiedEvent, error) {
		r := vendorRequest(body, v, v.Prefix+vendorMAC(key, body))
		r.Header.Set("X-GitHub-Delivery", id)
		r.Header.Set("X-GitHub-Event", event)
		return readFixtureEvent(httptest.NewRecorder(), r, v, key, "trusted-connector", time.Unix(1_800_000_000, 0))
	}
	a, err := read("delivery-1", "push")
	if err != nil {
		t.Fatal(err)
	}
	b, err := read("delivery-2", "push")
	if err != nil || !a.DigestReplay || !b.DigestReplay || a.ID == b.ID || a.Digest != b.Digest || len(a.Digest) != 64 {
		t.Fatalf("header alteration lost the mandatory digest replay identity: %+v %+v %v", a, b, err)
	}
	var envelope map[string]json.RawMessage
	if err := json.Unmarshal(a.Envelope, &envelope); err != nil {
		t.Fatal(err)
	}
	if len(envelope) != 4 || string(envelope["connectorId"]) != `"trusted-connector"` || string(envelope["event"]) != `"push"` {
		t.Fatalf("payload selected a destination or changed the envelope: %s", a.Envelope)
	}
	_, err = read("delivery-1", "pull_request")
	requireTriggerStatus(t, err, http.StatusBadRequest)
	_, err = read("", "push")
	requireTriggerStatus(t, err, http.StatusBadRequest)
	// Digest reservation and durable deduplication are deliberately not claimed
	// here: this primitive exposes the required input for the store transaction.
}

func TestTriggerPointerAndEnvelope(t *testing.T) {
	v, key := rawVendor(), triggerKey(t)
	v.EventIDPointer, v.EventTypePointer, v.OccurredAtPointer = "/nested/a~1b/~0id", "/events/0/type", "/at"
	body := []byte(`{"nested":{"a/b":{"~id":"evt-1"}},"events":[{"type":"fixture.created"}],"at":"2026-01-02T03:04:05+01:00","n":9007199254740993}`)
	event, err := readFixtureEvent(httptest.NewRecorder(), vendorRequest(body, v, v.Prefix+vendorMAC(key, body)), v, key, "connector-a", time.Now())
	if err != nil || event.ID != "evt-1" || !bytes.Contains(event.Envelope, []byte(`"occurredAt":"2026-01-02T02:04:05Z"`)) || !bytes.Contains(event.Envelope, []byte(`9007199254740993`)) {
		t.Fatalf("pointer, timestamp, or numeric fidelity: %s %v", event.Envelope, err)
	}
	for _, pointer := range []string{"", "id", "/nested/a~2b", "/events/01/type", "/events/-1/type", "/events/1/type", "/missing", "/" + strings.Repeat("x", 256)} {
		bad := v
		bad.EventIDPointer = pointer
		_, err := readFixtureEvent(httptest.NewRecorder(), vendorRequest(body, bad, bad.Prefix+vendorMAC(key, body)), bad, key, "connector-a", time.Now())
		if err == nil {
			t.Fatalf("accepted invalid/unresolved identity pointer %q", pointer)
		}
	}
	v = rawVendor()
	for _, bad := range []string{
		`null`, `[]`, `{"id":"evt","type":"fixture.created"} {}`,
		`{"id":1,"type":"fixture.created"}`, `{"id":" ","type":"fixture.created"}`,
		`{"id":"evt","type":"other"}`, `{"id":"evt","type":"fixture.created","at":1.5}`,
	} {
		v.OccurredAtPointer = ""
		if strings.Contains(bad, `"at"`) {
			v.OccurredAtPointer = "/at"
		}
		body := []byte(bad)
		_, err := readFixtureEvent(httptest.NewRecorder(), vendorRequest(body, v, v.Prefix+vendorMAC(key, body)), v, key, "connector-a", time.Now())
		requireTriggerStatus(t, err, http.StatusBadRequest)
	}
}

type triggerBrokenBody struct{}

func (triggerBrokenBody) Read([]byte) (int, error) { return 0, io.ErrUnexpectedEOF }
func (triggerBrokenBody) Close() error             { return nil }

func TestTriggerReadFailureAndUnavailableAdapter(t *testing.T) {
	v, key := rawVendor(), triggerKey(t)
	r := vendorRequest(nil, v, "")
	r.Body = triggerBrokenBody{}
	_, err := readFixtureEvent(httptest.NewRecorder(), r, v, key, "connector-a", time.Now())
	requireTriggerStatus(t, err, http.StatusBadRequest)
	for _, change := range []func(*Vendor){
		func(v *Vendor) { v.Scheme = "none" },
		func(v *Vendor) { v.Format = "poll" },
		func(v *Vendor) { v.IdentitySource = "arbitrary-header" },
		func(v *Vendor) { v.Header = "Invalid Header" },
	} {
		bad := rawVendor()
		change(&bad)
		_, err := readFixtureEvent(httptest.NewRecorder(), vendorRequest(nil, rawVendor(), ""), bad, key, "connector-a", time.Now())
		requireTriggerStatus(t, err, http.StatusServiceUnavailable)
	}
	_, err = readFixtureEvent(httptest.NewRecorder(), vendorRequest(nil, v, ""), v, nil, "connector-a", time.Now())
	requireTriggerStatus(t, err, http.StatusServiceUnavailable)
}
