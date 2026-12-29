// Package logspool keeps request-log batches the webhook could not take, so a
// restart or an outage does not lose them. A batch is kept in the gateway's
// Redis or its state folder until the webhook takes it, its spend is counted
// in the budget seed meanwhile, and a batch that has to go undelivered leaves
// its spend behind as a tombstone until its budget period ends.
package logspool

import (
	"crypto/hkdf"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Batch is one spooled webhook batch: log entries (never their bodies or
// request headers) and the events that rode with them.
type Batch struct {
	ID        string            `json:"id"`
	SpooledAt time.Time         `json:"spooled_at"`
	Attempts  int               `json:"attempts"`
	Entries   []json.RawMessage `json:"entries"`
	Events    []json.RawMessage `json:"events,omitempty"`
	// Spend is the spend of Entries, worked out when the batch is spooled:
	// what the seed counts and what a tombstone keeps if the batch is dropped.
	// A platform-funded key's entry has no line: it is in Entries, delivered
	// with its cost, but its spend is not the org's.
	Spend []SpendLine `json:"spend"`
	MAC   string      `json:"mac"`
	// Unsure is set when the webhook may have some of the batch: it is being
	// sent, a send of it got no answer, or the gateway was killed before it knew
	// one, or a replica of an older version stored it, which does not say. That is
	// kept beside the batch: an older replica would take a batch with a field it does
	// not know for a damaged one.
	Unsure bool `json:"-"`
}

// SpendLine is one request's spend, under the identities the control plane's
// spend summary groups by.
type SpendLine struct {
	Org       string    `json:"org"`
	RequestID string    `json:"request_id"`
	KeyID     string    `json:"key_id,omitempty"`
	UserID    string    `json:"user_id,omitempty"`
	Model     string    `json:"model,omitempty"`
	Cost      float64   `json:"cost"`
	StartedAt time.Time `json:"started_at"`
}

// spendFields are the fields of a log entry SpendLine reads.
type spendFields struct {
	RequestID string            `json:"request_id"`
	Timestamp time.Time         `json:"timestamp"`
	Model     string            `json:"model"`
	Cost      float64           `json:"cost"`
	AuthKeyID string            `json:"auth_key_id"`
	UserID    string            `json:"user_id"`
	Metadata  map[string]string `json:"metadata"`
}

// ErrNoRequestID is why an entry without a request id is never spooled: the
// control plane could not tell a redelivery of it from a new request.
var ErrNoRequestID = errors.New("logspool: entry has no request id")

// OrgOf is the org that the control plane stores a log with this metadata under:
// its key's org, else its org id.
func OrgOf(metadata map[string]string) string {
	if org := metadata["key_org_id"]; org != "" {
		return org
	}
	return metadata["org_id"]
}

// SpendOf is the spend line of one encoded log entry, for the org of OrgOf.
func SpendOf(entry json.RawMessage) (SpendLine, error) {
	line, _, err := parseSpend(entry)
	return line, err
}

// CountedSpend is SpendOf for an entry whose spend counts in its org's.
func CountedSpend(entry json.RawMessage) (line SpendLine, ok bool) {
	line, counted, err := parseSpend(entry)
	return line, counted && err == nil
}

// parseSpend is SpendOf, and whether the line counts in its org's spend. The
// request of a platform-funded key does not: its entry's metadata carries
// key_billing: platform_funded, which the gateway writes only from the key's
// platform-set billing, and the org's gateway budgets never count its spend.
func parseSpend(entry json.RawMessage) (SpendLine, bool, error) {
	var f spendFields
	if err := json.Unmarshal(entry, &f); err != nil {
		return SpendLine{}, false, err
	}
	if f.RequestID == "" {
		return SpendLine{}, false, ErrNoRequestID
	}
	counted := f.Metadata[models.MetadataKeyBilling] != models.BillingPlatformFunded
	// The key a spend line counts under is the key's name (auth_key_name), as
	// the budgets and the control plane's spend summary key it.
	return SpendLine{Org: OrgOf(f.Metadata), RequestID: f.RequestID, KeyID: f.Metadata["auth_key_name"], UserID: f.UserID,
		Model: f.Model, Cost: f.Cost, StartedAt: f.Timestamp.UTC()}, counted, nil
}

// NewBatch builds the batch of entries and events, with a fresh random id, and
// seals it. Entries without a request id are left out and counted in skipped.
// A platform-funded key's entry is spooled without a spend line, so neither
// the budget seed nor a tombstone counts it.
func NewBatch(key []byte, now time.Time, entries, events []json.RawMessage) (b *Batch, skipped int, err error) {
	id, err := randomID()
	if err != nil {
		return nil, 0, err
	}
	b = &Batch{ID: id, SpooledAt: now.UTC()}
	skipped = b.Fill(key, entries, events)
	return b, skipped, nil
}

// Fill makes entries and events what the batch holds, with the spend of these
// entries, and seals it. It returns how many entries it left out because they
// have no request id.
func (b *Batch) Fill(key []byte, entries, events []json.RawMessage) (skipped int) {
	b.Entries, b.Spend = nil, nil
	for _, e := range entries {
		line, counted, err := parseSpend(e)
		if err != nil {
			skipped++
			continue
		}
		b.Entries = append(b.Entries, e)
		if counted {
			b.Spend = append(b.Spend, line)
		}
	}
	b.Events = events
	b.Seal(key)
	return skipped
}

// The most that one batch holds, as in the sends that need no spool.
const (
	MaxBatchEntries = 1000
	MaxBatchBytes   = 4 << 20
)

// Split cuts entries into the parts that one batch each can hold. An entry
// larger than a batch gets one of its own.
func Split(entries []json.RawMessage) [][]json.RawMessage {
	var parts [][]json.RawMessage
	start, size := 0, 0
	for i, e := range entries {
		if i > start && (i-start == MaxBatchEntries || size+len(e) > MaxBatchBytes) {
			parts = append(parts, entries[start:i])
			start, size = i, 0
		}
		size += len(e)
	}
	if start < len(entries) {
		parts = append(parts, entries[start:])
	}
	return parts
}

// Body is what the webhook is sent for the batch: {"logs": entries, then events}.
func (b *Batch) Body() ([]byte, error) {
	items := make([]json.RawMessage, 0, len(b.Entries)+len(b.Events))
	items = append(items, b.Entries...)
	items = append(items, b.Events...)
	return json.Marshal(struct {
		Logs []json.RawMessage `json:"logs"`
	}{items})
}

// Seal sets the batch's MAC under key: HMAC-SHA256 over every other field,
// spooled_at and attempts included.
func (b *Batch) Seal(key []byte) {
	b.MAC = hex.EncodeToString(b.mac(key))
}

// Verify reports whether the batch's MAC is right under one of keys.
func (b *Batch) Verify(keys ...[]byte) bool {
	got, err := hex.DecodeString(b.MAC)
	if err != nil || len(got) == 0 {
		return false
	}
	for _, k := range keys {
		if len(k) > 0 && hmac.Equal(got, b.mac(k)) {
			return true
		}
	}
	return false
}

func (b *Batch) mac(key []byte) []byte {
	c := *b
	c.MAC = ""
	msg, _ := json.Marshal(c)
	m := hmac.New(sha256.New, key)
	m.Write([]byte("agentcc-logspool-batch-v1\x00"))
	m.Write(msg)
	return m.Sum(nil)
}

// MACKey is the spool's MAC key: the dedicated spool key when one is set,
// else one derived from the webhook secret under its own label, so the spool
// never MACs with the key the webhook is signed with. Empty when neither is
// set: the spool then stays off.
func MACKey(spoolKey, webhookSecret string) []byte {
	if spoolKey != "" {
		return derive(spoolKey)
	}
	if webhookSecret != "" {
		return derive(webhookSecret)
	}
	return nil
}

func derive(secret string) []byte {
	out, err := hkdf.Key(sha256.New, []byte(secret), nil, "agentcc-logspool-v1", 32)
	if err != nil {
		return nil
	}
	return out
}

func randomID() (string, error) {
	var b [16]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "", err
	}
	return hex.EncodeToString(b[:]), nil
}
