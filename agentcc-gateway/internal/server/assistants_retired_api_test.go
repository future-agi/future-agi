package server

import (
	"context"
	"net/http"
	"net/url"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

type assistantsRefusal struct {
	providers.AssistantsProvider
	err error
}

func (p assistantsRefusal) ProxyAssistantsRequest(context.Context, string, string, []byte, url.Values) ([]byte, int, http.Header, error) {
	return nil, http.StatusNotFound, nil, p.err
}

// A key limited to some models is told that the provider has no Assistants
// API, as any other key is, not that its model could not be checked.
func TestStoredModelLookupReportsARetiredAPI(t *testing.T) {
	for _, code := range []string{"route_not_supported_upstream", "missing"} {
		t.Run(code, func(t *testing.T) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Metadata[metaKeyAllowedModels] = "gpt-4o"
			got := (&Handlers{}).storedModelACL(context.Background(), rc,
				assistantsRefusal{err: models.ErrBadRequest(code, "synthetic")}, "/v1/assistants/asst_1")
			want := code
			if code == "missing" {
				want = errStoredModelUnchecked().Code
			}
			if got == nil || got.Code != want {
				t.Fatalf("refusal = %+v, want code %s", got, want)
			}
		})
	}
}
