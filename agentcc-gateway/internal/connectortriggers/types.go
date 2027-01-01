// Package connectortriggers supplies verification and delivery primitives.
// It does not mount routes or replace durable acceptance, binding authorization,
// replay reservation, subscription storage, worker leases, or receipt recording.
package connectortriggers

import (
	"strings"
	"unicode/utf8"
)

const MaxBodyBytes = 1 << 20
const Protocol = "signed-webhook-v1"

// Vendor must come from a validated, cited descriptor and an active endpoint
// binding, never from the request. Key provisioning remains control-plane owned.
type Vendor struct {
	Scheme, Header, Prefix, Format, Encoding, Event                     string
	IdentitySource, EventIDPointer, EventTypePointer, OccurredAtPointer string
	EventIDHeader, EventTypeHeader                                      string
	// PublicURL is the externally visible base URL (scheme, host, optional
	// port and path prefix) the vendor was told to call, for formats that sign
	// the request URL (twilio-sha1). The gateway sets it from
	// server.connector_trigger_public_url, never from the request; it must be
	// empty for every other format.
	PublicURL string
}

// VerifiedEvent is NOT an acceptance receipt. Before returning 202, a caller
// must atomically reserve ID (and Digest for DigestReplay) in the bound
// org/account/endpoint/key epoch and enqueue all matching subscribers durably.
type VerifiedEvent struct {
	ID, Digest   string
	Envelope     []byte
	DigestReplay bool
	StickyReplay bool
	// Challenge is set instead of all others when the vendor only asks, signed,
	// whether this address is ours. It wants the value back and is no event.
	Challenge string
}

type Error struct {
	Status int
	Code   string
}

func (e *Error) Error() string { return e.Code }
func validID(s string) bool {
	return s != "" && len(s) <= 256 && utf8.ValidString(s) && strings.TrimSpace(s) == s && !strings.ContainsAny(s, "\r\n\x00")
}

// AttemptResult is transport acceptance, not agent completion or a stored receipt.
type AttemptResult struct {
	Delivered, Retry bool
	// Soon narrows Retry to the quick attempts: waiting for hours does not help.
	Soon        bool
	Code, RunID string
}
