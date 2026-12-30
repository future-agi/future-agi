package config

import "testing"

func TestLongToolCallsLeaveTheOthersTheirPlaces(t *testing.T) {
	for _, tc := range []struct{ inFlight, perOrg, all, ofOrg int }{
		{1024, 0, 256, 32},
		{512, 0, 128, 16},
		{512, 128, 128, 16},
		{512, 20, 128, 5},
		{512, -1, 128, 16},
		{16, 0, 4, 1},
		{512, 3, 128, 0}, // one that hangs would hold a large part of so few
		{3, 0, 0, 0},
	} {
		all, ofOrg := (ServerConfig{MaxInFlight: tc.inFlight, MaxInFlightPerOrg: tc.perOrg}).LongToolCalls()
		if all != tc.all || ofOrg != tc.ofOrg {
			t.Errorf("%d in flight, %d of one organization: %d and %d, want %d and %d", tc.inFlight, tc.perOrg, all, ofOrg, tc.all, tc.ofOrg)
		}
	}
	if all, ofOrg := (ServerConfig{}).LongToolCalls(); all != DefaultMaxInFlight()/4 || ofOrg != DefaultMaxInFlight()/32 {
		t.Errorf("without a limit on requests: %d and %d", all, ofOrg)
	}
}
