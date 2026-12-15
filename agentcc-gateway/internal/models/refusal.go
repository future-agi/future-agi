package models

// RefusalKindLimit is the refusal kind of a limit the gateway enforces on
// purpose: a budget, a cap or a quota said no.
const RefusalKindLimit = "limit"

// Refusal marks an error as the gateway declining a request on purpose,
// not something that broke. It is written as error.refusal next to the
// OpenAI-compatible fields, whose type and code it never changes. Only the
// gateway's own checks set it; a provider's error never carries one,
// whatever its text says.
type Refusal struct {
	// Kind is the class of check that said no ("limit").
	Kind string `json:"kind"`
	// Code is the stable refusal code, SCREAMING_SNAKE with an area prefix.
	Code string `json:"code"`
	// Retryable is true when the same request can succeed later without a
	// change, for one when a budget period resets.
	Retryable bool `json:"retryable"`
	// ResetsAt is when the limit lifts (RFC 3339 UTC), when that is known.
	ResetsAt string `json:"resets_at,omitempty"`
}
