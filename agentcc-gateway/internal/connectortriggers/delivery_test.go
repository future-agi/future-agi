package connectortriggers

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strconv"
	"strings"
	"testing"
	"time"
)

type triggerTransport func(*http.Request) (*http.Response, error)

func (f triggerTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

// Independent oracle follows the inspected EE kernel's field order and its
// inclusive Unix-second window. It does not stand in for EE HTTP integration.
func verifyOutbound(r *http.Request, body, key []byte, now time.Time) (bool, time.Time) {
	prefix := "X-Omega-Trigger-"
	timestamp := r.Header.Get(prefix + "Timestamp")
	ts, err := strconv.ParseInt(timestamp, 10, 64)
	if err != nil || timestamp != strconv.FormatInt(ts, 10) || r.Header.Get(prefix+"Version") != "signed-webhook-v1" {
		return false, time.Time{}
	}
	if (ts < now.Unix() && uint64(now.Unix())-uint64(ts) > 300) || (ts >= now.Unix() && uint64(ts)-uint64(now.Unix()) > 300) {
		return false, time.Time{}
	}
	digest := sha256.Sum256(body)
	fields := []string{r.Header.Get(prefix + "Version"), timestamp, r.Header.Get(prefix + "Subscription"), r.Header.Get(prefix + "Delivery"), hex.EncodeToString(digest[:])}
	var frame []byte
	for _, field := range fields {
		frame = binary.BigEndian.AppendUint32(frame, uint32(len(field)))
		frame = append(frame, field...)
	}
	mac := hmac.New(sha256.New, key)
	_, _ = mac.Write(frame)
	signature := r.Header.Get(prefix + "Signature")
	got, err := hex.DecodeString(signature)
	ok := err == nil && signature == strings.ToLower(signature) && hmac.Equal(got, mac.Sum(nil))
	return ok, time.Unix(ts, 0).Add(301 * time.Second)
}

func TestTriggerOutboundSignature(t *testing.T) {
	key, now := triggerKey(t), time.Unix(1_800_000_000, 123_000_000)
	body := []byte(`{"event":"fixture.created","connectorId":"connector-a","occurredAt":"2026-01-02T03:04:05Z","data":{"id":"evt-1"}}`)
	r, err := signedRequest(context.Background(), "https://203.0.113.10/run", "subscription-a", "delivery-a", body, key, now)
	if err != nil {
		t.Fatal(err)
	}
	wire, err := io.ReadAll(r.Body)
	if err != nil || !bytes.Equal(wire, body) || r.Method != http.MethodPost || r.Header.Get("Content-Type") != "application/json" {
		t.Fatalf("request did not retain the exact envelope: %s %v", wire, err)
	}
	for _, offset := range []int64{-301, -300, 0, 300, 301} {
		ok, expires := verifyOutbound(r, wire, key, time.Unix(now.Unix()+offset, 999_999_999))
		want := offset >= -300 && offset <= 300
		if ok != want || (ok && !expires.Equal(time.Unix(now.Unix()+301, 0))) {
			t.Fatalf("offset %d: valid=%v expiry=%s", offset, ok, expires)
		}
	}
	for _, header := range []string{"Version", "Timestamp", "Subscription", "Delivery", "Signature"} {
		changed := r.Clone(context.Background())
		value := changed.Header.Get("X-Omega-Trigger-" + header)
		if header == "Timestamp" {
			value = strconv.FormatInt(now.Unix()+1, 10)
		} else {
			value += "x"
		}
		changed.Header.Set("X-Omega-Trigger-"+header, value)
		if ok, _ := verifyOutbound(changed, wire, key, now); ok {
			t.Fatalf("altered %s verified", header)
		}
	}
	if ok, _ := verifyOutbound(r, append(wire, ' '), key, now); ok {
		t.Fatal("altered bytes verified")
	}
	// Callers cannot mutate bytes after the request is signed.
	original := append([]byte(nil), body...)
	r, err = signedRequest(context.Background(), "https://203.0.113.10/run", "subscription-a", "delivery-a", body, key, now)
	if err != nil {
		t.Fatal(err)
	}
	body[0] = '['
	wire, _ = io.ReadAll(r.Body)
	if !bytes.Equal(wire, original) {
		t.Fatal("signed request retained caller-owned body storage")
	}
}

func TestTriggerSSRF(t *testing.T) {
	key := triggerKey(t)
	sender := NewSender()
	transport, ok := sender.client.Transport.(*http.Transport)
	if !ok || transport.DialContext == nil || transport.Proxy == nil || sender.client.Timeout != 10*time.Second || !transport.DisableKeepAlives || sender.client.Jar != nil {
		t.Fatal("dedicated guarded client is not configured")
	}
	// Public documentation IPs do not require DNS; Proxy performs no network.
	t.Setenv("HTTPS_PROXY", "http://127.0.0.1:9")
	t.Setenv("HTTP_PROXY", "http://127.0.0.1:9")
	r, _ := http.NewRequest(http.MethodPost, "https://203.0.113.10/run", nil)
	if proxy, err := transport.Proxy(r); err != nil || proxy != nil {
		t.Fatalf("environment proxy influenced trigger delivery: %v %v", proxy, err)
	}
	calls := 0
	sender.client.Transport = triggerTransport(func(*http.Request) (*http.Response, error) {
		calls++
		return &http.Response{StatusCode: 202, Header: make(http.Header), Body: io.NopCloser(strings.NewReader(""))}, nil
	})
	for _, host := range []string{"127.0.0.1", "10.0.0.2", "169.254.1.2", "metadata", "Metadata.Google.Internal.", "[::1]", "[::ffff:127.0.0.1]", "[fd00::1]", "[fd00:ec2::254]", "[64:ff9b::a00:1]", "[fe80::1%25en0]"} {
		url := "https://" + host + "/run"
		r, err := http.NewRequest(http.MethodPost, url, nil)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := transport.Proxy(r); err == nil {
			t.Fatalf("guarded preflight accepted %s", host)
		}
		result := sender.Send(context.Background(), url, "subscription-a", "delivery-a", []byte(`{}`), key, time.Now())
		if result.Delivered || result.Retry || result.Code != "destination_refused" {
			t.Fatalf("forbidden destination result: %+v", result)
		}
	}
	for _, url := range []string{"http://203.0.113.10/run", "https://user:pass@203.0.113.10/run", "https://203.0.113.10/run?key=fixture", "https://203.0.113.10/run?", "https://203.0.113.10/run#fixture", "https:opaque", "//203.0.113.10/run"} {
		result := sender.Send(context.Background(), url, "subscription-a", "delivery-a", []byte(`{}`), key, time.Now())
		if result.Delivered || result.Code != "destination_refused" {
			t.Fatalf("unsafe URL accepted: %+v", result)
		}
	}
	if calls != 0 {
		t.Fatalf("%d forbidden requests reached transport", calls)
	}
}

func TestTriggerRedirectsNeverFollowed(t *testing.T) {
	sender, key := NewSender(), triggerKey(t)
	calls := 0
	sender.client.Transport = triggerTransport(func(r *http.Request) (*http.Response, error) {
		calls++
		return &http.Response{StatusCode: 307, Header: http.Header{"Location": {"https://127.0.0.1/run"}}, Body: io.NopCloser(strings.NewReader("not a receipt")), Request: r}, nil
	})
	result := sender.Send(context.Background(), "https://203.0.113.10/run", "subscription-a", "delivery-a", []byte(`{}`), key, time.Now())
	if calls != 1 || result.Delivered || result.Retry || result.Code != "receiver_refused" {
		t.Fatalf("redirect was followed or retried: calls=%d result=%+v", calls, result)
	}
}

type triggerResponseBody struct {
	read   int
	closed bool
}

func (b *triggerResponseBody) Read(p []byte) (int, error) {
	for i := range p {
		p[i] = 'x'
	}
	b.read += len(p)
	return len(p), nil
}
func (b *triggerResponseBody) Close() error { b.closed = true; return nil }

func TestTriggerDeliveryResultsAreBoundedAndSafe(t *testing.T) {
	key := triggerKey(t)
	for _, status := range []int{200, 202, 204, 301, 400, 401, 408, 429, 500, 503} {
		sender := NewSender()
		responseBody := &triggerResponseBody{}
		sender.client.Transport = triggerTransport(func(r *http.Request) (*http.Response, error) {
			if r.Header.Get("Authorization") != "" || r.Header.Get("Cookie") != "" {
				t.Fatal("inherited credentials")
			}
			return &http.Response{StatusCode: status, Header: make(http.Header), Body: responseBody}, nil
		})
		result := sender.Send(context.Background(), "https://203.0.113.10/run", "subscription-a", "delivery-a", []byte(`{}`), key, time.Now())
		if result.Delivered != (status >= 200 && status < 300) || result.Retry != (status == 408 || status == 429 || status >= 500) {
			t.Fatalf("status %d: %+v", status, result)
		}
		if !responseBody.closed || responseBody.read > 4096 {
			t.Fatalf("unbounded or unclosed response: %+v", responseBody)
		}
	}
	sender := NewSender()
	sender.client.Transport = triggerTransport(func(*http.Request) (*http.Response, error) {
		return nil, errors.New("private transport diagnostic " + hex.EncodeToString(key))
	})
	result := sender.Send(context.Background(), "https://203.0.113.10/run", "subscription-a", "delivery-a", []byte(`{}`), key, time.Now())
	if !result.Retry || result.Delivered || result.Code != "delivery_transport" {
		t.Fatalf("diagnostic escaped or transport failure was not retryable: %+v", result)
	}
}

type triggerReceiptBody struct {
	io.Reader
	read   int
	closed bool
}

func (b *triggerReceiptBody) Read(p []byte) (int, error) {
	n, err := b.Reader.Read(p)
	b.read += n
	return n, err
}
func (b *triggerReceiptBody) Close() error { b.closed = true; return nil }

type triggerReceiptReadError struct{}

func (triggerReceiptReadError) Read([]byte) (int, error) {
	return 0, errors.New("synthetic private receiver diagnostic")
}

func TestTriggerDeliveryOptionalRunID(t *testing.T) {
	key := triggerKey(t)
	valid := `{"runId":"run-123"}`
	for _, tc := range []struct{ name, body, want string }{
		{"valid", valid, "run-123"},
		{"with metadata", `{"accepted":true,"runId":"run-123"}`, "run-123"},
		{"at ID limit", `{"runId":"` + strings.Repeat("r", 128) + `"}`, strings.Repeat("r", 128)},
		{"below read limit", valid + strings.Repeat(" ", 4095-len(valid)), "run-123"},
		{"empty body", "", ""},
		{"missing", `{"accepted":true}`, ""},
		{"null", `{"runId":null}`, ""},
		{"empty ID", `{"runId":""}`, ""},
		{"number", `{"runId":123}`, ""},
		{"array", `[{"runId":"run-123"}]`, ""},
		{"malformed", `{"runId":"run-123"`, ""},
		{"trailing JSON", valid + `{}`, ""},
		{"leading whitespace in ID", `{"runId":" run-123"}`, ""},
		{"newline", `{"runId":"run\n123"}`, ""},
		{"NUL", `{"runId":"run\u0000123"}`, ""},
		{"internal control", `{"runId":"run\t123"}`, ""},
		{"invalid UTF-8", "{\"runId\":\"run" + string([]byte{0xff}) + "\"}", ""},
		{"over ID limit", `{"runId":"` + strings.Repeat("r", 129) + `"}`, ""},
		// A full read budget cannot establish EOF; omit metadata conservatively.
		{"at read limit", valid + strings.Repeat(" ", 4096-len(valid)), ""},
		{"oversized valid prefix", valid + strings.Repeat(" ", 8192), ""},
		{"oversized malformed", `{"runId":"` + strings.Repeat("x", 8192), ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			sender := NewSender()
			body := &triggerReceiptBody{Reader: strings.NewReader(tc.body)}
			sender.client.Transport = triggerTransport(func(*http.Request) (*http.Response, error) {
				return &http.Response{StatusCode: 202, Header: make(http.Header), Body: body}, nil
			})
			result := sender.Send(context.Background(), "https://203.0.113.10/run", "subscription-a", "delivery-a", []byte(`{}`), key, time.Now())
			if !result.Delivered || result.Retry || result.Code != "" || result.RunID != tc.want {
				t.Fatalf("optional metadata changed acceptance or escaped validation: %+v", result)
			}
			if body.read > 4096 || !body.closed {
				t.Fatalf("response not bounded/closed: %+v", body)
			}
		})
	}
	t.Run("read error after valid prefix", func(t *testing.T) {
		sender := NewSender()
		body := &triggerReceiptBody{Reader: io.MultiReader(strings.NewReader(valid), triggerReceiptReadError{})}
		sender.client.Transport = triggerTransport(func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: 200, Header: make(http.Header), Body: body}, nil
		})
		result := sender.Send(context.Background(), "https://203.0.113.10/run", "s", "d", []byte(`{}`), key, time.Now())
		if !result.Delivered || result.Retry || result.RunID != "" || result.Code != "" || !body.closed {
			t.Fatalf("read failure retried acceptance or leaked diagnostics: %+v", result)
		}
	})
	for _, status := range []int{400, 429, 503} {
		sender := NewSender()
		sender.client.Transport = triggerTransport(func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: status, Header: make(http.Header), Body: io.NopCloser(strings.NewReader(valid))}, nil
		})
		result := sender.Send(context.Background(), "https://203.0.113.10/run", "s", "d", []byte(`{}`), key, time.Now())
		if result.Delivered || result.RunID != "" || result.Retry != (status != 400) {
			t.Fatalf("non-success response retained run ID or changed classification: %+v", result)
		}
	}
}

func TestTriggerDeliveryRunIDReachesReceiptDTO(t *testing.T) {
	s, _, _, _, scope := subscriptionFixture()
	ctx := context.Background()
	sub := createSubscription(t, s, scope, "")
	ids, _, err := s.Accept(ctx, fixtureEndpoint(scope), fixtureVerified("event", `{}`))
	if err != nil || len(ids) != 1 {
		t.Fatalf("accept=%v %v", ids, err)
	}
	if err := s.Update(ctx, scope.Org, func(state *State) error {
		job := state.Jobs[ids[0]]
		job.Lease, job.LeaseUntil = "lease", s.Now().Add(time.Minute)
		state.Jobs[job.ID] = job
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	sender := NewSender()
	sender.client.Transport = triggerTransport(func(*http.Request) (*http.Response, error) {
		return &http.Response{StatusCode: 202, Header: make(http.Header), Body: io.NopCloser(strings.NewReader(`{"runId":"run-123"}`))}, nil
	})
	result := sender.Send(ctx, "https://203.0.113.10/run", sub.ID, ids[0], []byte(`{}`), triggerKey(t), s.Now())
	if !result.Delivered || result.RunID != "run-123" {
		t.Fatalf("sender result=%+v", result)
	}
	// The worker owns this transfer; exercise the actual receipt store/DTO here.
	if err := s.Complete(ctx, scope.Org, ids[0], "lease", Delivery{Status: "delivered", RunID: result.RunID}); err != nil {
		t.Fatal(err)
	}
	page, err := s.Deliveries(ctx, scope, sub.ID, "", 0)
	if err != nil || len(page.Items) != 1 || page.Items[0].RunID != "run-123" {
		t.Fatalf("receipt=%+v %v", page, err)
	}
	raw, err := json.Marshal(page)
	if err != nil || !strings.Contains(string(raw), `"runId":"run-123"`) {
		t.Fatalf("Console DTO=%s %v", raw, err)
	}
}

func TestTriggerInvalidDeliveryBinding(t *testing.T) {
	key := triggerKey(t)
	for _, tc := range []struct {
		subscription, delivery string
		body, key              []byte
	}{
		{"", "delivery-a", []byte(`{}`), key},
		{"subscription-a", " delivery-a", []byte(`{}`), key},
		{"subscription-a", strings.Repeat("x", 257), []byte(`{}`), key},
		{"subscription-a", string([]byte{0xff}), []byte(`{}`), key},
		{"subscription-a", "delivery-a", bytes.Repeat([]byte("x"), MaxBodyBytes+1), key},
		{"subscription-a", "delivery-a", []byte(`{}`), key[:31]},
	} {
		if _, err := signedRequest(context.Background(), "https://203.0.113.10/run", tc.subscription, tc.delivery, tc.body, tc.key, time.Now()); err == nil {
			t.Fatal("invalid outbound binding accepted")
		}
	}
	var sender *Sender
	if result := sender.Send(context.Background(), "https://203.0.113.10/run", "s", "d", []byte(`{}`), key, time.Now()); !result.Retry || result.Code != "delivery_unavailable" {
		t.Fatalf("missing sender did not fail closed: %+v", result)
	}
}

// Scheduling is a pure fake-clock calculation. Durable claims, rescheduling,
// receipt writes and crash recovery still require the separate worker/store.
func TestTriggerRetrySchedule(t *testing.T) {
	start := time.Unix(1_800_000_000, 0)
	for completed, seconds := range []int{1, 5, 30} {
		next, ok := NextAttempt(start, completed+1, start)
		if !ok || !next.Equal(start.Add(time.Duration(seconds)*time.Second)) {
			t.Fatalf("after attempt %d: next=%s ok=%v", completed+1, next, ok)
		}
	}
	for _, completed := range []int{-1, 0} {
		if _, ok := NextAttempt(start, completed, start); ok {
			t.Fatalf("scheduled after %d completed attempts", completed)
		}
	}
	for now, want := range map[time.Duration]time.Duration{30 * time.Second: 2 * time.Minute, 2 * time.Minute: 5 * time.Minute, time.Hour: 2 * time.Hour, 5*time.Hour + time.Minute: 6 * time.Hour, 24*time.Hour - time.Second: 24 * time.Hour} {
		if next, ok := NextAttempt(start, 4, start.Add(now)); !ok || !next.Equal(start.Add(want)) {
			t.Fatalf("at %v: next=%v ok=%v, want %v", now, next.Sub(start), ok, want)
		}
	}
	late := start.Add(20 * time.Second)
	if next, ok := NextAttempt(start, 1, late); !ok || !next.Equal(late) {
		t.Fatalf("late worker attempted time travel: %s %v", next, ok)
	}
	if _, ok := NextAttempt(start, 4, start.Add(24*time.Hour)); ok {
		t.Fatal("retry outlived the total horizon")
	}
}
