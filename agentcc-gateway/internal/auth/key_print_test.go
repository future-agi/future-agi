package auth

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestAKeyOfTheConfigFileHasTheSamePrintInEveryPlace(t *testing.T) {
	identities := func(values ...string) map[string]Identity {
		var cfg config.AuthConfig
		for _, value := range values {
			cfg.Keys = append(cfg.Keys, config.AuthKeyConfig{Key: value, KeyType: "internal"})
		}
		ks, of := NewKeyStore(cfg), map[string]Identity{}
		for _, value := range values {
			of[value] = ks.Identity(ks.Lookup(value))
		}
		return of
	}
	before, after := identities("first", "last"), identities("new", "first")
	if before["first"].KeyID != after["new"].KeyID {
		t.Fatalf("the ids %q and %q: a key's id is no longer its place", before["first"].KeyID, after["new"].KeyID)
	}
	if print := before["first"].KeyPrint; print == "" || print != after["first"].KeyPrint {
		t.Errorf("the print of one key: %q, and %q in another place", print, after["first"].KeyPrint)
	}
	if before["first"].KeyPrint == after["new"].KeyPrint {
		t.Error("two keys have the same print")
	}
	ks := NewKeyStore(config.AuthConfig{})
	made, _ := ks.Create("made", "owner", nil, nil, nil)
	if id := ks.Identity(made); id.KeyPrint != "" {
		t.Errorf("a key with an id of its own has the print %q", id.KeyPrint)
	}
}
