package scheduled

import (
	"encoding/json"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
)

// Job status constants.
const (
	StatusPending   = "pending"
	StatusRunning   = "running"
	StatusCompleted = "completed"
	StatusFailed    = "failed"
	StatusCancelled = "cancelled"
	StatusExpired   = "expired"
)

// ScheduledJob represents a completion request scheduled for future execution.
//
// Principal owns the job: "org:<id>" for a key with an organization, "key:<id>"
// for a key without one, or "local" when key and license auth are disabled.
// Only the owner can read, list or cancel the job. An empty Principal matches
// no caller. The principal is never serialized.
type ScheduledJob struct {
	ID          string            `json:"id"`
	OrgID       string            `json:"org_id,omitempty"`
	Principal   string            `json:"-"`
	Status      string            `json:"status"`
	ScheduledAt time.Time         `json:"scheduled_at"`
	CreatedAt   time.Time         `json:"created_at"`
	UpdatedAt   time.Time         `json:"updated_at"`
	Request     json.RawMessage   `json:"request"`
	Model       string            `json:"model"`
	Response    json.RawMessage   `json:"response,omitempty"`
	Error       string            `json:"error,omitempty"`
	Attempts    int               `json:"attempts"`
	MaxAttempts int               `json:"max_attempts"`
	WebhookURL  string            `json:"webhook_url,omitempty"`
	Metadata    map[string]string `json:"metadata,omitempty"`
	ExpiresAt   time.Time         `json:"expires_at,omitempty"`

	// Submitter authorizes execution, independently of Principal (result access).
	// SubmitterHash carries the non-bearer key digest for shared-store persistence
	// across replicas and is never serialized to HTTP clients.
	Submitter     auth.ScheduledIdentity `json:"-"`
	SubmitterHash string                 `json:"-"`
	ClientIP      string                 `json:"-"`
	Headers       map[string]string      `json:"-"`
}

// IsTerminal returns true if the job is in a final state.
func (j *ScheduledJob) IsTerminal() bool {
	switch j.Status {
	case StatusCompleted, StatusFailed, StatusCancelled, StatusExpired:
		return true
	}
	return false
}

// CanCancel returns true if the job can be cancelled.
func (j *ScheduledJob) CanCancel() bool {
	return j.Status == StatusPending
}
