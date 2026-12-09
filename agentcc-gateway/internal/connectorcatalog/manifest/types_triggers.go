package manifest

import "encoding/json"

// Triggers describes events; a descriptor alone never enables an adapter.
type Triggers struct {
	Events []TriggerEvent `json:"events" schema:"len=1..16"`
}

// TriggerEvent cites its facts relative to this event, not the provider.
type TriggerEvent struct {
	Event        string           `json:"event" schema:"len=1..128"`
	Description  string           `json:"description" schema:"len=1..500"`
	Delivery     string           `json:"delivery" schema:"ref=triggerDelivery"`
	Signature    TriggerSignature `json:"signature"`
	Payload      TriggerPayload   `json:"payload"`
	FilterSchema json.RawMessage  `json:"filterSchema,omitempty" schema:"object"`
	Sources      []Source         `json:"sources" schema:"len=1..32"`
}

// TriggerSignature declares verification, not a secret. Encoding defaults to hex.
type TriggerSignature struct {
	Scheme   string  `json:"scheme" schema:"ref=triggerScheme"`
	Header   string  `json:"header,omitempty" schema:"ref=triggerHeader"`
	Prefix   *string `json:"prefix,omitempty" schema:"len=0..64"`
	Format   string  `json:"format,omitempty" schema:"ref=triggerFormat"`
	Encoding string  `json:"encoding,omitempty" schema:"ref=triggerEncoding"`
}

// TriggerPayload pointers address raw payloads, except header identity views (/id, /type).
type TriggerPayload struct {
	EventIDPointer    string `json:"eventIdPointer" schema:"ref=triggerPointer"`
	EventTypePointer  string `json:"eventTypePointer" schema:"ref=triggerPointer"`
	IdentitySource    string `json:"identitySource,omitempty" schema:"ref=triggerIdentity"`
	EventIDHeader     string `json:"eventIdHeader,omitempty" schema:"ref=triggerHeader"`
	EventTypeHeader   string `json:"eventTypeHeader,omitempty" schema:"ref=triggerHeader"`
	OccurredAtPointer string `json:"occurredAtPointer,omitempty" schema:"ref=triggerPointer"`
}
