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
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

type Sender struct{ client *http.Client }

func NewSender() *Sender {
	noProxy := func(*http.Request) (*url.URL, error) { return nil, nil }
	dial, pick := netguard.Proxied(net.Dialer{Timeout: 10 * time.Second}, false, noProxy)
	transport := &http.Transport{Proxy: pick, DialContext: dial, DisableKeepAlives: true,
		TLSHandshakeTimeout: 10 * time.Second, ResponseHeaderTimeout: 10 * time.Second, MaxResponseHeaderBytes: 8192}
	return &Sender{client: &http.Client{Transport: transport, Timeout: 10 * time.Second,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}}
}

func signedRequest(ctx context.Context, destination, subscription, delivery string, body, key []byte, now time.Time) (*http.Request, error) {
	if !validID(subscription) || !validID(delivery) || len(body) > MaxBodyBytes || len(key) < 32 {
		return nil, &Error{400, "binding_invalid"}
	}
	u, err := url.Parse(destination)
	if err != nil || u.Scheme != "https" || u.Hostname() == "" || u.User != nil || u.RawQuery != "" || u.ForceQuery || strings.Contains(destination, "#") || u.Opaque != "" {
		return nil, &Error{400, "destination_refused"}
	}
	host := u.Hostname()
	ip := net.ParseIP(host)
	if netguard.IsMetadataHost(host) || strings.Contains(host, "%") || (ip != nil && !netguard.Classify(ip).Allowed(false)) {
		return nil, &Error{400, "destination_refused"}
	}
	body = append([]byte(nil), body...)
	r, err := http.NewRequestWithContext(ctx, http.MethodPost, u.String(), bytes.NewReader(body))
	if err != nil {
		return nil, &Error{400, "destination_refused"}
	}
	timestamp := strconv.FormatInt(now.Unix(), 10)
	digest := sha256.Sum256(body)
	h := hmac.New(sha256.New, key)
	for _, field := range []string{Protocol, timestamp, subscription, delivery, hex.EncodeToString(digest[:])} {
		var size [4]byte
		binary.BigEndian.PutUint32(size[:], uint32(len(field)))
		_, _ = h.Write(size[:])
		_, _ = h.Write([]byte(field))
	}
	sig := hex.EncodeToString(h.Sum(nil))
	r.Header.Set("Content-Type", "application/json")
	for name, value := range map[string]string{"Version": Protocol, "Timestamp": timestamp, "Subscription": subscription, "Delivery": delivery, "Signature": sig} {
		r.Header.Set("X-Omega-Trigger-"+name, value)
	}
	// Canonical omega-ee signed-trigger headers alongside X-Omega-Trigger-* compatibility.
	r.Header.Set("X-Omega-Timestamp", timestamp)
	r.Header.Set("X-Omega-Event-Id", delivery)
	r.Header.Set("X-Omega-Signature", sig)
	return r, nil
}

// Send performs ONE attempt. A durable worker must reauthorize the current
// binding/generation, retain body and delivery ID, fence its lease, supply a
// context bounded by the original job deadline, and commit the result separately.
func (s *Sender) Send(ctx context.Context, destination, subscription, delivery string, body, key []byte, now time.Time) AttemptResult {
	if s == nil || s.client == nil {
		return AttemptResult{Retry: true, Code: "delivery_unavailable"}
	}
	r, err := signedRequest(ctx, destination, subscription, delivery, body, key, now)
	if err != nil {
		return AttemptResult{Code: err.Error()}
	}
	response, err := s.client.Do(r)
	if err != nil {
		var blocked *netguard.BlockedError
		if errors.As(err, &blocked) {
			return AttemptResult{Code: "destination_refused"}
		}
		return AttemptResult{Retry: true, Code: "delivery_transport"}
	}
	defer response.Body.Close()
	status := response.StatusCode
	if status >= 200 && status < 300 {
		result := AttemptResult{Delivered: true}
		raw, err := io.ReadAll(io.LimitReader(response.Body, 4096))
		var receipt struct {
			RunID   string `json:"runId"`
			Receipt *struct {
				RunID string `json:"runId"`
			} `json:"receipt"`
		}
		// A full budget cannot establish EOF. Invalid optional metadata never
		// retries an accepted delivery or exposes receiver diagnostics.
		if err == nil && len(raw) < 4096 && utf8.Valid(raw) && json.Unmarshal(raw, &receipt) == nil {
			runID := receipt.RunID
			if runID == "" && receipt.Receipt != nil {
				runID = receipt.Receipt.RunID
			}
			if validID(runID) && len(runID) <= 128 && strings.IndexFunc(runID, unicode.IsControl) < 0 {
				result.RunID = runID
			}
		}
		return result
	}
	_, _ = io.Copy(io.Discard, io.LimitReader(response.Body, 4096))
	if status == 408 || status == 429 || (status >= 500 && status <= 599) {
		return AttemptResult{Retry: true, Code: "receiver_unavailable"}
	}
	return AttemptResult{Code: "receiver_refused"}
}

// NextAttempt calculates the next due time, not a durable retry reservation.
// Initial dispatch is at start; completed counts the attempts already made.
func NextAttempt(start time.Time, completed int, now time.Time) (time.Time, bool) {
	if completed < 1 || completed >= 4 || !now.Before(start.Add(120*time.Second)) {
		return time.Time{}, false
	}
	next := start.Add([]time.Duration{0, time.Second, 5 * time.Second, 30 * time.Second}[completed])
	if next.Before(now) {
		next = now
	}
	return next, true
}
