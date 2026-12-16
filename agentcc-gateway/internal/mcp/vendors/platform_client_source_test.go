package vendors

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
)

// The provider record, not its Google client group or the request, declares
// which client sources K2 may serve. These fixtures enable only unit policy
// checks; they neither change catalog records nor resolve any credentials.
func TestK2PlatformClientSourceMatrix(t *testing.T) {
	for _, tc := range []struct {
		name, declaration string
		org, platform     bool
		label             string
	}{
		{"org", `{"clientSources":["org"]}`, true, false, "org"},
		{"both", `{"clientSources":["org","platform"]}`, true, true, "org+platform"},
		{"both-reversed", `{"clientSources":["platform","org"]}`, true, true, "org+platform"},
		{"platform", `{"clientSources":["platform"]}`, false, true, "platform"},
		{"no-field", `{}`, false, false, ""},
		{"empty", `{"clientSources":[]}`, false, false, ""},
		{"unknown", `{"clientSources":["future"]}`, false, false, ""},
		{"org-unknown", `{"clientSources":["org","future"]}`, false, false, ""},
		{"platform-unknown", `{"clientSources":["platform","future"]}`, false, false, ""},
		{"both-unknown", `{"clientSources":["org","platform","future"]}`, false, false, ""},
		{"unknown-first", `{"clientSources":["future","org","platform"]}`, false, false, ""},
		{"empty-entry", `{"clientSources":["org","platform",""]}`, false, false, ""},
		{"wrong-case-org", `{"clientSources":["ORG","platform"]}`, false, false, ""},
		{"wrong-case-platform", `{"clientSources":["org","PLATFORM"]}`, false, false, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cat := servedSetCatalog(t, nil)
			for _, app := range []string{"gmail", "google-calendar"} {
				t.Run(app, func(t *testing.T) {
					p := cat.App(app).Provider("futureagi-rest")
					// Decode an OAuth2 fragment over a fresh record with no sources.
					// In particular, {} exercises an absent field, distinct from [].
					if err := json.Unmarshal([]byte(tc.declaration), p.Auth.OAuth2); err != nil {
						t.Fatal(err)
					}
					wantAdmit := tc.org || tc.platform
					request := mcp.ClientAdmissionRequest{
						OrgID:          "org-a",
						CatalogRef:     app + "/" + p.ID + "@" + p.Version,
						URL:            "https://runtime.example.test/" + app + "/mcp",
						CredentialMode: "per_user",
					}
					t.Run("providerClientSource", func(t *testing.T) {
						for _, source := range []struct {
							name string
							want bool
						}{
							{"org", tc.org}, {"platform", tc.platform}, {"future", false}, {"", false},
						} {
							if got := providerClientSource(p, source.name); got != source.want {
								t.Errorf("source %q admitted=%v, want %v", source.name, got, source.want)
							}
						}
					})
					t.Run("nativeProvider", func(t *testing.T) {
						if got := nativeProvider(p, "google"); got != wantAdmit {
							t.Errorf("native provider admitted=%v, want %v", got, wantAdmit)
						}
					})
					t.Run("AdmitClient", func(t *testing.T) {
						gate, err := NewClientAdmission(cat, "https://runtime.example.test")
						if err != nil {
							t.Fatal(err)
						}
						got := gate.AdmitClient(request)
						if (got.Denial == nil) != wantAdmit {
							t.Fatalf("client admitted=%v, want %v", got.Denial == nil, wantAdmit)
						}
						if !wantAdmit {
							metadata, ok := got.Denial.Metadata.(map[string]any)
							if !ok || metadata["reason"] != "client_source_unavailable" {
								t.Fatal("invalid or absent declaration must refuse with client_source_unavailable")
							}
						}
					})
					if tc.label != "" {
						t.Run("refusal_metadata", func(t *testing.T) {
							// A runtime refusal precedes source admission. Its metadata
							// must still name this record's declaration, not a default.
							gate, err := NewClientAdmission(cat, "")
							if err != nil {
								t.Fatal(err)
							}
							denial := gate.AdmitClient(request).Denial
							if denial == nil {
								t.Fatal("missing runtime must refuse")
							}
							metadata, ok := denial.Metadata.(map[string]any)
							if !ok {
								t.Fatal("missing refusal metadata")
							}
							if metadata["reason"] != "runtime_unavailable" || metadata["state"] != "coming_soon" {
								t.Error("runtime refusal reason or state changed")
							}
							if metadata["client_source"] != tc.label {
								t.Errorf("client_source does not match the declaration; want %q", tc.label)
							}
						})
					}
				})
			}
		})
	}
}
