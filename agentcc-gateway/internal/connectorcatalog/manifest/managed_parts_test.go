package manifest

import (
	"strings"
	"testing"
)

func TestManagedVendorOptionalCredentialParts(t *testing.T) {
	const p = "apps/close/providers/close-mcp.yaml"
	const oldAuth = "  kind: api_key\n  credentialParts:\n    - in: header\n      name: Close-API-Key\n      secret: true\n      label: API key\n      helpUrl: https://developer.close.com/mcp\n    - in: header\n      name: Close-Scope\n      secret: false\n      label: Scope\n      help: The scope your Close admin granted the key.\n"

	t.Run("managed_vendor without credentialParts is valid", func(t *testing.T) {
		fsys := fixture(t)
		edit(t, fsys, p, oldAuth,
			"  kind: managed_vendor\n  managedBy: futureagi\n  billingModel: managed_mcp_credits\n  requiresUserKey: false\n",
		)
		edit(t, fsys, p,
			"  - fact: auth.credentialParts\n    url: https://developer.close.com/mcp\n    fetchedAt: 2026-10-19\n",
			"",
		)
		mustLoad(t, fsys)
	})

	t.Run("managed_vendor with single secret header part is valid", func(t *testing.T) {
		fsys := fixture(t)
		edit(t, fsys, p, oldAuth,
			"  kind: managed_vendor\n  managedBy: futureagi\n  billingModel: managed_mcp_credits\n  requiresUserKey: false\n  credentialParts:\n    - in: header\n      name: x-ref-api-key\n      secret: true\n",
		)
		mustLoad(t, fsys)
	})

	t.Run("managed_vendor with custom Authorization prefix is valid", func(t *testing.T) {
		fsys := fixture(t)
		edit(t, fsys, p, oldAuth,
			"  kind: managed_vendor\n  managedBy: futureagi\n  billingModel: managed_mcp_credits\n  requiresUserKey: false\n  credentialParts:\n    - in: header\n      name: Authorization\n      prefix: \"Bearer Basic \"\n      secret: true\n",
		)
		mustLoad(t, fsys)
	})

	t.Run("managed_vendor with single secret query part is valid", func(t *testing.T) {
		fsys := fixture(t)
		edit(t, fsys, p, oldAuth,
			"  kind: managed_vendor\n  managedBy: futureagi\n  billingModel: managed_mcp_credits\n  requiresUserKey: false\n  credentialParts:\n    - in: query\n      name: browserbaseApiKey\n      secret: true\n",
		)
		mustLoad(t, fsys)
	})

	t.Run("managed_vendor rejects customer-set part", func(t *testing.T) {
		fsys := fixture(t)
		edit(t, fsys, p, oldAuth,
			"  kind: managed_vendor\n  managedBy: futureagi\n  credentialParts:\n    - in: header\n      name: x-ref-api-key\n      secret: true\n    - in: header\n      name: x-org-id\n      secret: false\n      source: customer\n",
		)
		wantLoadError(t, fsys, p, "/auth/credentialParts/1/source: a managed_vendor provider takes no customer-set part")
	})

	t.Run("managed_vendor rejects multiple secret parts", func(t *testing.T) {
		fsys := fixture(t)
		edit(t, fsys, p, oldAuth,
			"  kind: managed_vendor\n  managedBy: futureagi\n  credentialParts:\n    - in: header\n      name: x-key-a\n      secret: true\n    - in: header\n      name: x-key-b\n      secret: true\n",
		)
		wantLoadError(t, fsys, p, "/auth/credentialParts: a managed_vendor provider declares a single secret part, not 2 parts")
	})

	t.Run("managed_vendor rejects extra non-secret constant part", func(t *testing.T) {
		fsys := fixture(t)
		edit(t, fsys, p, oldAuth,
			"  kind: managed_vendor\n  managedBy: futureagi\n  credentialParts:\n    - in: header\n      name: x-ref-api-key\n      secret: true\n    - in: header\n      name: x-extra-const\n      secret: false\n      value: v1\n",
		)
		wantLoadError(t, fsys, p, "/auth/credentialParts/1/secret: a managed_vendor credential part must be a secret")
	})

	t.Run("managed_vendor rejects url_variable placement", func(t *testing.T) {
		fsys := fixture(t)
		edit(t, fsys, p, "url: https://mcp.close.com/mcp", `url: "https://mcp.close.com/{token}/mcp"`)
		edit(t, fsys, p, oldAuth,
			"  kind: managed_vendor\n  managedBy: futureagi\n  credentialParts:\n    - in: url_variable\n      name: token\n      secret: true\n",
		)
		wantLoadError(t, fsys, p, "/auth/credentialParts/0/in: a managed_vendor credential part must be in header or query")
	})

	t.Run("managed_vendor on rest provider rejects credentialParts", func(t *testing.T) {
		restManaged := &Provider{
			App:  "cohere",
			ID:   "managed",
			Kind: KindREST,
			Auth: Auth{
				Kind:            AuthManagedVendor,
				ManagedBy:       "futureagi",
				CredentialParts: []CredentialPart{{In: "header", Name: "x-api-key", Secret: true}},
			},
		}
		errs := checkCredentialParts(restManaged)
		found := false
		for _, err := range errs {
			if strings.Contains(err.Error(), "/auth/credentialParts: a managed_vendor provider may declare credentialParts only when kind is vendor_mcp") {
				found = true
			}
		}
		if !found {
			t.Fatalf("expected kind==vendor_mcp error for rest managed_vendor with credentialParts, got %v", errs)
		}

		// A rest managed_vendor provider with no credentialParts stays valid (Bearer to restmcp).
		restManaged.Auth.CredentialParts = nil
		if errs := checkCredentialParts(restManaged); len(errs) != 0 {
			t.Fatalf("rest managed_vendor without credentialParts should be valid, got %v", errs)
		}
	})
}
