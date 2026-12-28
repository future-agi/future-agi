package config

import (
	"math"
	"os"
	"path/filepath"
	"runtime/debug"
	"testing"
)

// besideAnswers is what the answers leave of so many MiB that the caches and an idle
// gateway do not need. A fifth of that, at least 120 MiB, and a quarter more is for the
// large ones, and a tenth for the small ones and what has arrived of the next large ones.
func besideAnswers(mib int64) int64 {
	free := mib << 20
	return free - max(free/5, 120<<20)/4*5 - free/35 - free/14
}

// bodiesOf is the default budget for bodies, of so many MiB.
func bodiesOf(mib int64) int64 { return besideAnswers(mib) / 7 }

// The body-byte gate is on by default and follows the gateway's memory, so a
// small gateway is protected. It stops at 256 MiB, reached at 2997 MiB.
func TestMaxInFlightBodyBytesDefaultFollowsTheMemoryLimit(t *testing.T) {
	t.Setenv("AGENTCC_ADMIN_TOKEN", strongToken)
	defer debug.SetMemoryLimit(debug.SetMemoryLimit(-1))
	for limit, want := range map[int64]int64{
		200 << 20:     16 << 20,
		410 << 20:     16 << 20,
		819 << 20:     bodiesOf(579),
		1640 << 20:    130 << 20,
		2996 << 20:    bodiesOf(2756),
		2997 << 20:    256 << 20,
		6554 << 20:    256 << 20,
		math.MaxInt64: 0, // no limit to follow: no gate
	} {
		debug.SetMemoryLimit(limit)
		cfg, err := Load("")
		if err != nil {
			t.Fatalf("Load error: %v", err)
		}
		if total, org := cfg.Server.MaxInFlightBodyBytes, cfg.Server.MaxOrgInFlightBodyBytes; total != want || org != want/16*5 {
			t.Errorf("memory limit %d: total %d and per org %d, want %d and %d", limit, total, org, want, want/16*5)
		} else if answers, _ := cfg.AnswerBytes(); (answers > 0) != (want > 0) {
			t.Errorf("memory limit %d: the answers get %d", limit, answers)
		} else if small, begun := cfg.SmallAnswerBytes(); (small > 0 && begun > 0) != (want > 0 && limit > 240<<20) {
			t.Errorf("memory limit %d: the small answers get %d and %d", limit, small, begun)
		} else if limit > 502<<20 && want > 0 && 240<<20+5*(total+total/4)+answers+answers/4+small+begun > limit {
			t.Errorf("memory limit %d: an idle gateway, five times %d, the answers with %d, and a quarter of both do not fit", limit, total, answers)
		}
	}
}

func TestHeldStreamsArePackedFromAShareOfTheFreeMemory(t *testing.T) {
	defer debug.SetMemoryLimit(debug.SetMemoryLimit(-1))
	for limit, want := range map[int64]int64{
		200 << 20:     16 << 20,
		640 << 20:     100 << 20,
		math.MaxInt64: 0,
	} {
		debug.SetMemoryLimit(limit)
		if got := DefaultConfig().HeldStreamBytes(); got != want {
			t.Errorf("memory limit %d: %d, want %d", limit, got, want)
		}
	}
	debug.SetMemoryLimit(640 << 20)
	cfg := DefaultConfig()
	cfg.Cache.Enabled, cfg.Cache.MaxSizeBytes = true, 200<<20
	if got := cfg.HeldStreamBytes(); got != 50<<20 {
		t.Errorf("beside a cache of 200 MiB: %d, want 50 MiB", got)
	}
}

// The caches fill the same memory, so the default leaves room for each one that
// is on. A limit that is set stays as it is.
func TestMaxInFlightBodyBytesDefaultLeavesRoomForTheCaches(t *testing.T) {
	t.Setenv("AGENTCC_ADMIN_TOKEN", strongToken)
	defer debug.SetMemoryLimit(debug.SetMemoryLimit(-1))
	debug.SetMemoryLimit(1640 << 20)
	for yaml, want := range map[string]int64{
		"cache: {enabled: false}":                                                130 << 20,
		"cache: {enabled: true, backend: redis}":                                 130 << 20,
		"cache: {enabled: true}":                                                 bodiesOf(990),
		"cache: {enabled: true, max_size_bytes: 104857600}":                      bodiesOf(1300),
		"cache: {enabled: true, semantic: {enabled: true}}":                      bodiesOf(580),
		"cache: {enabled: true}\nserver: {max_in_flight_body_bytes: 1073741824}": 1 << 30,
		"cache: {enabled: true}\nserver: {max_in_flight_body_bytes: 157286400}":  150 << 20, // the default's number
	} {
		path := filepath.Join(t.TempDir(), "config.yaml")
		if err := os.WriteFile(path, []byte(yaml), 0o600); err != nil {
			t.Fatal(err)
		}
		cfg, err := Load(path)
		if err != nil {
			t.Fatalf("%s: %v", yaml, err)
		}
		if got := cfg.Server.MaxInFlightBodyBytes; got != want {
			t.Errorf("%s: %d MiB, want %d MiB", yaml, got>>20, want>>20)
		}
	}
}

// One organization holds at most what an operator set for it, and keeps the same
// when the limit is full. Else both are parts of the limit, whoever set that.
func TestMaxBodyBytesOfOneOrg(t *testing.T) {
	t.Setenv("AGENTCC_ADMIN_TOKEN", strongToken)
	defer debug.SetMemoryLimit(debug.SetMemoryLimit(-1))
	const mib, gib4 = 1 << 20, 3277 << 20 // 80% of 4 GiB
	for _, tc := range []struct {
		name, file, env, orgEnv string
		memory, most, keeps     int64
	}{
		{name: "the largest default", memory: gib4, most: 96 * mib, keeps: 80 * mib},
		{name: "a default of 130 MiB", memory: 1640 * mib, most: 64 * mib, keeps: 130 * mib / 16 * 5},
		{name: "a default of 92 MiB", file: "cache: {enabled: true}", memory: 1640 * mib, most: 64 * mib, keeps: bodiesOf(990) / 16 * 5},
		{name: "a default of 46 MiB", memory: 768 * mib, most: 64 * mib, keeps: bodiesOf(528) / 16 * 5},
		{name: "own limit in the file", file: "server: {max_in_flight_body_bytes: 268435456}", memory: gib4, most: 96 * mib, keeps: 80 * mib},
		{name: "own large limit", env: "1073741824", memory: gib4, most: 384 * mib, keeps: 320 * mib},
		{name: "own limit, no memory limit", env: "1073741824", memory: math.MaxInt64, most: 384 * mib, keeps: 320 * mib},
		{name: "own small share", orgEnv: "33554432", memory: gib4, most: 32 * mib, keeps: 32 * mib},
		{name: "own large share in the file", file: "server: {max_org_in_flight_body_bytes: 209715200}", memory: gib4, most: 200 * mib, keeps: 200 * mib},
		{name: "both set", env: "1073741824", orgEnv: "33554432", memory: gib4, most: 32 * mib, keeps: 32 * mib},
		{name: "limit off, share set", env: "0", orgEnv: "33554432", memory: gib4, most: 32 * mib, keeps: 32 * mib},
		{name: "limit off", env: "0", memory: gib4},
		{name: "no memory limit", memory: math.MaxInt64},
		{name: "share off", orgEnv: "0", memory: gib4},
		{name: "share off, own limit", env: "268435456", orgEnv: "0", memory: gib4},
		{name: "a negative share", file: "server: {max_org_in_flight_body_bytes: -1}", memory: gib4, keeps: -1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			debug.SetMemoryLimit(tc.memory)
			t.Setenv("AGENTCC_MAX_IN_FLIGHT_BODY_BYTES", tc.env)
			t.Setenv("AGENTCC_MAX_ORG_IN_FLIGHT_BODY_BYTES", tc.orgEnv)
			path := filepath.Join(t.TempDir(), "config.yaml")
			if err := os.WriteFile(path, []byte(tc.file), 0o600); err != nil {
				t.Fatal(err)
			}
			cfg, err := Load(path)
			if err != nil {
				t.Fatalf("Load error: %v", err)
			}
			if most, keeps := cfg.Server.MaxBodyBytesOfOneOrg(), cfg.Server.MaxOrgInFlightBodyBytes; most != tc.most || keeps != tc.keeps {
				t.Errorf("holds at most %d and keeps %d, want %d and %d", most, keeps, tc.most, tc.keeps)
			}
		})
	}
}

// An organization's share is a part of the limit that holds, whoever set it, so
// 0 for the limit alone turns both off. A share that is set stays, and without the
// limit it is a plain cap.
func TestMaxInFlightBodyBytesOperatorValues(t *testing.T) {
	t.Setenv("AGENTCC_ADMIN_TOKEN", strongToken)
	defer debug.SetMemoryLimit(debug.SetMemoryLimit(-1))
	for _, tc := range []struct {
		name, file, env, orgEnv string
		noMemoryLimit           bool
		total, org              int64
	}{
		{name: "limit off in the file", file: "server: {max_in_flight_body_bytes: 0}"},
		{name: "limit off in the environment", env: "0"},
		{name: "limit off, cache on", file: "cache: {enabled: true}\nserver: {max_in_flight_body_bytes: 0}"},
		{name: "negative limit", env: "-1", total: -1},
		{name: "limit off, share set in the file", file: "server: {max_in_flight_body_bytes: 0, max_org_in_flight_body_bytes: 5000}", org: 5000},
		{name: "limit off, share set in the environment", env: "0", orgEnv: "3000000000", org: 3_000_000_000},
		{name: "limit set in the file", file: "server: {max_in_flight_body_bytes: 8000}", total: 8000, org: 2500},
		{name: "limit set in the environment", env: "8000", total: 8000, org: 2500},
		{name: "limit set to the default's number, cache on", file: "cache: {enabled: true}", env: "157286400", total: 150 << 20, org: (150 << 20) / 16 * 5},
		{name: "limit set, no memory limit", env: "8000", noMemoryLimit: true, total: 8000, org: 2500},
		{name: "share off, no memory limit", env: "8000", orgEnv: "0", noMemoryLimit: true, total: 8000},
		{name: "share off in the file", file: "server: {max_in_flight_body_bytes: 8000, max_org_in_flight_body_bytes: 0}", total: 8000},
		{name: "both set", env: "8000", orgEnv: "500", total: 8000, org: 500},
	} {
		t.Run(tc.name, func(t *testing.T) {
			debug.SetMemoryLimit(1640 << 20)
			if tc.noMemoryLimit {
				debug.SetMemoryLimit(math.MaxInt64)
			}
			t.Setenv("AGENTCC_MAX_IN_FLIGHT_BODY_BYTES", tc.env)
			t.Setenv("AGENTCC_MAX_ORG_IN_FLIGHT_BODY_BYTES", tc.orgEnv)
			path := filepath.Join(t.TempDir(), "config.yaml")
			if err := os.WriteFile(path, []byte(tc.file), 0o600); err != nil {
				t.Fatal(err)
			}
			cfg, err := Load(path)
			if err != nil {
				t.Fatalf("Load error: %v", err)
			}
			if total, org := cfg.Server.MaxInFlightBodyBytes, cfg.Server.MaxOrgInFlightBodyBytes; total != tc.total || org != tc.org {
				t.Errorf("total %d and per org %d, want %d and %d", total, org, tc.total, tc.org)
			}
		})
	}
}

func TestBatchesRunHalfOfMaxInFlight(t *testing.T) {
	for _, tc := range []struct{ all, org, items, ofOrg int }{
		{all: 1024, items: 512},
		{all: 1024, org: 100, items: 512, ofOrg: 50},
		{all: 10, org: 100, items: 5, ofOrg: 5},
		{all: 1, org: 1, items: 1, ofOrg: 1},
		{all: 1024, org: -1, items: 512},
		{all: 0, org: 100},
		{all: -1},
	} {
		if items, ofOrg := (ServerConfig{MaxInFlight: tc.all, MaxInFlightPerOrg: tc.org}).MaxBatchItemsInFlight(); items != tc.items || ofOrg != tc.ofOrg {
			t.Errorf("max_in_flight %d and per org %d: %d items and %d of one organization, want %d and %d", tc.all, tc.org, items, ofOrg, tc.items, tc.ofOrg)
		}
	}
}

func TestBatchResultsGetTheMemoryThatIsLeft(t *testing.T) {
	t.Setenv("AGENTCC_ADMIN_TOKEN", strongToken)
	defer debug.SetMemoryLimit(debug.SetMemoryLimit(-1))
	const mib = 1 << 20
	for name, tc := range map[string]struct {
		file                      string
		memory, want, least, most int64
	}{
		"1 GiB":                     {memory: 768 * mib, want: 24 * mib, least: 24 * mib, most: besideAnswers(528) - besideAnswers(528)/4},
		"2 GiB":                     {memory: 1638 * mib, want: 1638 * mib / 32, least: 1638 * mib / 32, most: besideAnswers(1398) - besideAnswers(1398)/4},
		"4 GiB":                     {memory: 3277 * mib, want: besideAnswers(3037) - 7*256*mib, least: 3277 * mib / 32, most: besideAnswers(3037) - besideAnswers(3037)/4},
		"4 GiB with a cache":        {file: "cache: {enabled: true, max_size_bytes: 104857600}", memory: 3277 * mib, want: besideAnswers(2937) - 7*256*mib, least: 3277 * mib / 32, most: besideAnswers(2937) - besideAnswers(2937)/4},
		"16 GiB":                    {memory: 13107 * mib, want: 2048 * mib, least: 13107 * mib / 32, most: besideAnswers(12867) - besideAnswers(12867)/4},
		"a small body limit":        {file: "server: {max_in_flight_body_bytes: 33554432}", memory: 819 * mib, want: besideAnswers(579) - 7*32*mib, least: 819 * mib / 32, most: besideAnswers(579) - besideAnswers(579)/4},
		"a body limit of 1 GiB":     {file: "server: {max_in_flight_body_bytes: 1073741824}", memory: 3277 * mib, want: 3277 * mib / 32, least: 3277 * mib / 32, most: besideAnswers(3037) - besideAnswers(3037)/4},
		"no memory limit to follow": {memory: math.MaxInt64},
	} {
		path := filepath.Join(t.TempDir(), "config.yaml")
		if err := os.WriteFile(path, []byte(tc.file), 0o600); err != nil {
			t.Fatal(err)
		}
		debug.SetMemoryLimit(tc.memory)
		cfg, err := Load(path)
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		if room, least, most, _ := cfg.BatchResultsBytes(); room != tc.want || least != tc.least || most != tc.most {
			t.Errorf("%s: %d bytes, at least %d, at most %d; want %d, %d, %d", name, room, least, most, tc.want, tc.least, tc.most)
		}
	}
}

// One batch alone may fill the memory up to 185 MiB below the limit, or nine tenths of it.
func TestTheMostOfOneBatch(t *testing.T) {
	defer debug.SetMemoryLimit(debug.SetMemoryLimit(-1))
	const mib = 1 << 20
	for name, tc := range map[string]struct {
		cache        bool
		memory, want int64
	}{
		"1 GiB":                     {memory: 819 * mib, want: 634 * mib},
		"2 GiB":                     {memory: 1638 * mib, want: 1453 * mib},
		"4 GiB":                     {memory: 3280 * mib, want: 2952 * mib},
		"1 GiB with a cache":        {cache: true, memory: 819 * mib, want: 534 * mib},
		"no memory limit to follow": {memory: math.MaxInt64},
	} {
		debug.SetMemoryLimit(tc.memory)
		cfg := DefaultConfig()
		cfg.Cache.Enabled, cfg.Cache.MaxSizeBytes = tc.cache, 100*mib
		if _, _, _, whole := cfg.BatchResultsBytes(); whole != tc.want {
			t.Errorf("%s: %d MiB, want %d", name, whole/mib, tc.want/mib)
		}
	}
}

// The parts of requests, answers and results fit the memory together, beside an idle
// gateway and its caches. Only the least part of the results can go past it.
func TestTheDefaultPartsFitTheMemory(t *testing.T) {
	defer debug.SetMemoryLimit(debug.SetMemoryLimit(-1))
	const mib = 1 << 20
	for _, cache := range []bool{false, true} {
		for limit := int64(512 * mib); limit < 64<<30; limit += limit / 16 {
			debug.SetMemoryLimit(limit)
			cfg := DefaultConfig()
			cfg.Cache.Enabled = cache
			caches := cfg.Cache.memoryBytes()
			cfg.Server.MaxInFlightBodyBytes = DefaultMaxInFlightBodyBytes(caches)
			if cfg.Server.MaxInFlightBodyBytes == 16*mib {
				continue // the least of the bodies
			}
			answers, _ := cfg.AnswerBytes()
			results, least, _, _ := cfg.BatchResultsBytes()
			small, begun := cfg.SmallAnswerBytes()
			all := 240*mib + caches + 7*cfg.Server.MaxInFlightBodyBytes + answers/4*5 + small + begun
			if results > least && all+results > limit || all > limit {
				t.Errorf("limit of %d MiB, cache %t: %d MiB and %d MiB for results", limit/mib, cache, all/mib, results/mib)
			}
		}
	}
}
