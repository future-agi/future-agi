package guardrails

import (
	"errors"
	"fmt"
	"io"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ErrMisconfigured marks an execution failure caused by the check's own
// configuration rather than by the service it calls. It fails like any other
// execution failure; only the reply code differs (guardrail_misconfigured).
var ErrMisconfigured = errors.New("guardrail misconfigured")

// ExecutionFailure carries an unavailable verdict to the engine's failure policy.
// It must never be interpreted as a scored content decision.
func ExecutionFailure(message string) *CheckResult {
	return &CheckResult{Err: fmt.Errorf("%s", message), Pass: false, Score: 1, Message: message}
}

// ConfigurationFailure is an ExecutionFailure whose error wraps ErrMisconfigured.
func ConfigurationFailure(message string) *CheckResult {
	return &CheckResult{Err: fmt.Errorf("%w: %s", ErrMisconfigured, message), Pass: false, Score: 1, Message: message}
}

// failureMessage is the result message recorded for a check that failed to run.
func failureMessage(name string, err error) string {
	if errors.Is(err, ErrMisconfigured) {
		return fmt.Sprintf("guardrail_misconfigured: %q", name)
	}
	return fmt.Sprintf("guardrail_unavailable: %q", name)
}

// failureReply is the refusal for a blocking check that failed to run.
func failureReply(err error, message string) *models.APIError {
	if errors.Is(err, ErrMisconfigured) {
		return models.ErrGuardrailMisconfigured(message)
	}
	return models.ErrGuardrailUnavailable(message)
}

// resultFailureReply is failureReply for an Unavailable static engine result.
func resultFailureReply(result *PipelineResult, message string) *models.APIError {
	if result.Misconfigured {
		return models.ErrGuardrailMisconfigured(message)
	}
	return models.ErrGuardrailUnavailable(message)
}

// ReadResponseBody rejects an oversized envelope instead of accepting a valid
// prefix followed by truncated data. All HTTP verdict adapters share this limit.
func ReadResponseBody(body io.Reader) ([]byte, error) {
	const limit = 1 << 20
	data, err := io.ReadAll(io.LimitReader(body, limit+1))
	if err != nil {
		return nil, err
	}
	if len(data) > limit {
		return nil, fmt.Errorf("guardrail response exceeds %d bytes", limit)
	}
	return data, nil
}
