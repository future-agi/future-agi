package credits

import (
	"context"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A managed key bound to no org is refused before the no-spend pass, so the
// cleanup deletes (DELETE /v1/vector_stores/{id}, /v1/files/{id} and
// /v1/vector_stores/{id}/files/{file_id}) refuse it as every other call does:
// billing never falls back to a header or default org.
func TestNoSpendCallStillNeedsAManagedKeysOrg(t *testing.T) {
	p := New(true, newKeyStore())
	managed := findKey(p.keyStore, "managed")
	if managed == nil {
		t.Fatal("expected to find managed key")
	}

	for _, endpoint := range []string{"vector_stores", "files"} {
		control := makeRC(managed.ID, "managed")
		control.Metadata["billing_mode"] = models.BillingModeManaged
		control.EndpointType = endpoint
		want := p.ProcessRequest(context.Background(), control)
		control.Release()
		if want.Error == nil || want.Error.Code != codeManagedOrgRequired {
			t.Fatalf("control %s: a managed call with no org got %v, want %s", endpoint, want.Error, codeManagedOrgRequired)
		}

		rc := makeRC(managed.ID, "managed")
		rc.Metadata["billing_mode"] = models.BillingModeManaged
		rc.EndpointType = endpoint
		rc.Flags.NoSpend = true
		res := p.ProcessRequest(context.Background(), rc)
		rc.Release()
		if res.Error == nil {
			t.Fatalf("%s delete: a managed key with no org passed", endpoint)
		}
		if res.Error.Status != http.StatusForbidden || res.Error.Code != codeManagedOrgRequired || res.Error.Message != want.Error.Message {
			t.Fatalf("%s delete: refused %d %s %q, want the same refusal as a call that can spend: %d %s %q",
				endpoint, res.Error.Status, res.Error.Code, res.Error.Message, want.Error.Status, want.Error.Code, want.Error.Message)
		}
	}

	// With its org bound, the same no-spend call passes.
	rc := makeRC(managed.ID, "managed")
	defer rc.Release()
	rc.Metadata["billing_mode"] = models.BillingModeManaged
	rc.Metadata["org_id"] = "org-1"
	rc.EndpointType = "vector_stores"
	rc.Flags.NoSpend = true
	if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
		t.Fatalf("a no-spend call by a managed key with its org was refused: %v", res.Error)
	}
}
