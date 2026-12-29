package connectors

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"reflect"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

func TestRuntimeSnapshotIsPrivateAndDefensive(t *testing.T) {
	cat, err := LoadSealed("")
	if err != nil {
		t.Fatal(err)
	}
	first, digest := cat.RuntimeSnapshot()
	if len(first) == 0 || len(first[0].Raw) == 0 || len(digest) != 64 {
		t.Fatal("missing embedded admission")
	}
	before := append([]byte(nil), first[0].Raw...)
	first[0].Raw[0] = 'x'
	first[0].Retired = !first[0].Retired
	first[0].AppID = "forged"
	second, again := cat.RuntimeSnapshot()
	if !bytes.Equal(second[0].Raw, before) || digest != again {
		t.Fatal("mutable snapshot escape")
	}
	fake := &Catalog{Records: cat.Records, Source: cat.Source}
	records, unbound := fake.RuntimeSnapshot()
	if unbound != "" || len(records) == 0 {
		t.Fatal("unadmitted catalog treatment")
	}
	for _, r := range records {
		if r.Raw != nil {
			t.Fatal("unadmitted record bytes")
		}
	}
}

// The sealed catalog attests the bundle as it is: its digest, and every
// provider record byte for byte. The gateway's own catalog attests nothing.
func TestOnlyLoadSealedAttestsTheBundle(t *testing.T) {
	data := BundleJSON()
	var bundle struct {
		Providers []json.RawMessage `json:"providers"`
	}
	if err := json.Unmarshal(data, &bundle); err != nil {
		t.Fatal(err)
	}
	want := map[string]bool{}
	for _, raw := range bundle.Providers {
		want[string(raw)] = true
	}
	sealed, err := LoadSealed("")
	if err != nil {
		t.Fatal(err)
	}
	records, digest := sealed.RuntimeSnapshot()
	if sum := sha256.Sum256(data); digest != hex.EncodeToString(sum[:]) {
		t.Fatalf("digest %s is not the bundle's", digest)
	}
	if len(records) != len(bundle.Providers) {
		t.Fatalf("%d records, the bundle has %d providers", len(records), len(bundle.Providers))
	}
	for _, r := range records {
		if !want[string(r.Raw)] {
			t.Fatalf("%s/%s: not the bundle's bytes", r.AppID, r.ProviderID)
		}
		delete(want, string(r.Raw))
	}

	plain, err := Load("")
	if err != nil {
		t.Fatal(err)
	}
	records, digest = plain.RuntimeSnapshot()
	if digest != "" || len(records) != len(bundle.Providers) {
		t.Fatalf("the catalog of the gateway: digest %q, %d records", digest, len(records))
	}
	for _, r := range records {
		if r.Raw != nil {
			t.Fatalf("the catalog of the gateway keeps the bytes of %s/%s", r.AppID, r.ProviderID)
		}
	}
}

func TestRuntimeCaptureSyntheticAdmittedRecord(t *testing.T) {
	// Unit fixture at the already-validated boundary only. This does not
	// bypass checkEnablement in LoadSealed, or approve any real declaration.
	raw := json.RawMessage(`{"app":"sample-app","id":"native-rest","version":"1.2.3","kind":"rest","x-gateway":{"connectionEnablement":{"schemaVersion":1,"enabled":true,"operations":["connect"]}}}`)
	provider := &manifest.Provider{App: "sample-app", ID: "native-rest", Kind: "rest"}
	app := &manifest.App{ID: "sample-app", Providers: []*manifest.Provider{provider}}
	typed := &manifest.Catalog{Apps: []*manifest.App{app}}
	data, _ := json.Marshal(map[string]any{"providers": []json.RawMessage{raw}})
	seal, err := captureRuntimeSnapshot(typed, data)
	if err != nil {
		t.Fatal(err)
	}
	c := &Catalog{Records: typed, runtimeSnapshot: seal}
	records, digest := c.RuntimeSnapshot()
	if len(records) != 1 || len(digest) != 64 || !bytes.Equal(records[0].Raw, raw) {
		t.Fatal("admitted bytes lost")
	}
	// Mutations of the original buffers and typed projection cannot change
	// the private evidence captured when this build admitted the bundle.
	data[0] = 'x'
	provider.Kind = "partner"
	app.ID = "other-app"
	next, nextDigest := c.RuntimeSnapshot()
	if !reflect.DeepEqual(records, next) || digest != nextDigest {
		t.Fatal("admission changed after validation")
	}
}

func TestRuntimeCaptureRefusesBadJoins(t *testing.T) {
	p := &manifest.Provider{App: "sample-app", ID: "native-rest", Kind: "rest"}
	cat := &manifest.Catalog{Apps: []*manifest.App{{ID: "sample-app", Providers: []*manifest.Provider{p}}}}
	raw := `{"app":"sample-app","id":"native-rest","kind":"rest"}`
	for _, data := range []string{`{}`, `{"providers":[]}`, `{"providers":[` + raw + `,` + raw + `]}`, `{"providers":[` + strings.Replace(raw, "native-rest", "other", 1) + `]}`, `{"providers":[` + strings.Replace(raw, "rest\"}", "partner\"}", 1) + `]}`} {
		if _, err := captureRuntimeSnapshot(cat, []byte(data)); err == nil {
			t.Fatalf("accepted %s", data)
		}
	}
}
