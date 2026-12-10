package netguard

import (
	"encoding/json"
	"net"
	"os"
	"testing"
)

// testdata/address_classes.json is shared with the backend's address
// classifier tests (futureagi/tfc/tests/test_address_classes_gateway_parity.py),
// so the gateway and the backend answer the same way for every address in it.
// Loopback and Forbidden are both "never": neither side ever connects to them.
func TestClassifyMatchesSharedAddressClasses(t *testing.T) {
	data, err := os.ReadFile("testdata/address_classes.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Address string `json:"address"`
		Class   string `json:"class"`
	}
	if err := json.Unmarshal(data, &cases); err != nil {
		t.Fatal(err)
	}
	if len(cases) == 0 {
		t.Fatal("testdata/address_classes.json lists no addresses")
	}
	names := map[Class]string{Public: "public", Private: "private", Loopback: "never", Forbidden: "never"}
	for _, c := range cases {
		ip := net.ParseIP(c.Address)
		if ip == nil {
			t.Errorf("%q is not an IP address", c.Address)
			continue
		}
		if got := names[Classify(ip)]; got != c.Class {
			t.Errorf("Classify(%s) = %s, want %s", c.Address, got, c.Class)
		}
	}
}
