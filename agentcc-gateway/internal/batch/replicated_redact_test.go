package batch

import (
	"context"
	"errors"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestSharedStoreErrorResultsOmitRequestOrgSecret(t *testing.T) {
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		orgKey := "batch-shared-org-secret-" + strings.Repeat("7", 16)
		shapedKey := "sk-" + strings.Repeat("q", 24)

		p := fastReplica(t, func(ctx context.Context, _ *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
			models.AddContextLogSecrets(ctx, orgKey)
			return nil, nil, errors.New("upstream rejected org key " + orgKey + " and " + shapedKey)
		}, store)

		b, err := p.SubmitCtx(context.Background(), testOwner, namedRequests(1), 1)
		if err != nil || b == nil {
			t.Fatalf("SubmitCtx = %+v, %v; want the batch", b, err)
		}

		finished := waitDone(t, p, b.ID)
		results := finished.GetResults()
		if len(results) != 1 || results[0] == nil || results[0].Status != "error" {
			t.Fatalf("want one error result, got %+v", results)
		}
		got := results[0].Error
		if strings.Contains(got, orgKey) {
			t.Error("request org secret reached shared-store batch error result")
		}
		if strings.Contains(got, shapedKey) {
			t.Error("key-shaped token reached shared-store batch error result")
		}
		if !strings.Contains(got, "upstream rejected org key") {
			t.Errorf("shared-store batch error result lost diagnosis: %q", got)
		}
	})
}
