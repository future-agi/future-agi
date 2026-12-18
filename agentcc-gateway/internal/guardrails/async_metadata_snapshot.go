package guardrails

import (
	"slices"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// asyncCheckInput is the input an asynchronous check runs on. The check goes
// on after the request has ended, when the request, response, metadata map, and
// caller metadata keys may be mutated by sync remediators or returned to the
// pool, so the check always receives its own deep snapshot. The metadata copy
// leaves out entries that carry a credential (models.ExportMetadata).
func asyncCheckInput(input *CheckInput) (*CheckInput, error) {
	if input == nil {
		return nil, nil
	}
	owned, err := cloneCheckInput(input)
	if err != nil {
		return nil, err
	}
	owned.Action = ActionLog
	owned.Metadata = models.ExportMetadata(input.Metadata)
	owned.CallerMetadataKeys = slices.Clone(input.CallerMetadataKeys)
	return owned, nil
}
