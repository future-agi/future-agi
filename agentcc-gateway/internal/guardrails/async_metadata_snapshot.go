package guardrails

import (
	"slices"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// asyncCheckInput is the input an asynchronous check runs on. The check goes
// on after the request has ended, when the request's metadata map and its
// list of caller metadata keys have gone back to the pool and may hold
// another request's entries, so the check gets its own copy of both, taken
// now. The metadata copy leaves out the entries that carry a credential
// (models.ExportMetadata). An inspection projection is still copied whole, so
// no check can change the content later checks see.
func asyncCheckInput(input *CheckInput) (*CheckInput, error) {
	owned := *input
	if input.InspectionOnly {
		cloned, err := cloneCheckInput(input)
		if err != nil {
			return nil, err
		}
		owned = *cloned
	}
	owned.Metadata = models.ExportMetadata(input.Metadata)
	owned.CallerMetadataKeys = slices.Clone(input.CallerMetadataKeys)
	return &owned, nil
}
