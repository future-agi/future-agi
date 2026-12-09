package models

import (
	"fmt"
	"math/rand"
	"os"
	"strings"
	"testing"
)

// oracleEchoes is a slow, direct reading of the echo rule: every
// occurrence of every long piece in s, then short parts beside a mark,
// repeated until nothing changes, then one marker per run of covered
// bytes. ok is false when the case would reach a cap.
func oracleEchoes(s string, secrets []string) (string, bool) {
	type sp struct{ before, after bool }
	long := map[string]bool{}
	short := map[string]*sp{}
	for _, secret := range secrets {
		front := secret
		if i := strings.IndexAny(secret, "#?/"); i >= 0 {
			front = secret[:i]
		}
		for _, piece := range []string{secret, front} {
			if len(piece) < minEchoLen || strings.Contains(redacted, piece) {
				continue
			}
			long[piece] = true
			if !strings.Contains(piece, redacted) {
				continue
			}
			parts := strings.Split(piece, redacted)
			for k, part := range parts {
				if part == "" {
					continue
				}
				if len(part) >= minEchoLen && !strings.Contains(redacted, part) {
					long[part] = true
					continue
				}
				if short[part] == nil {
					short[part] = &sp{}
				}
				short[part].before = short[part].before || k < len(parts)-1
				short[part].after = short[part].after || k > 0
			}
		}
	}
	if len(secrets) > maxEchoSecrets || len(long)+len(short) > 12 {
		return "", false
	}
	n := len(s)
	cov := make([]bool, n)
	st := make([]bool, n+1)
	en := make([]bool, n+1)
	any := false
	add := func(a, b int) bool {
		ch := !st[a] || !en[b]
		st[a], en[b] = true, true
		for k := a; k < b; k++ {
			ch = ch || !cov[k]
			cov[k] = true
		}
		return ch
	}
	for p := range long {
		for i := 0; i+len(p) <= n; i++ {
			if s[i:i+len(p)] == p {
				add(i, i+len(p))
				any = true
			}
		}
	}
	if !any {
		return s, true
	}
	for changed := true; changed; {
		changed = false
		for i := 0; i <= n; i++ {
			for p, f := range short {
				l := len(p)
				if f.before && i < n && st[i] && i >= l && s[i-l:i] == p && add(i-l, i) {
					changed = true
				}
				if f.after && en[i] && i+l <= n && s[i:i+l] == p && add(i, i+l) {
					changed = true
				}
			}
		}
	}
	var out strings.Builder
	for i := 0; i < n; {
		if !cov[i] {
			out.WriteByte(s[i])
			i++
			continue
		}
		for i < n && cov[i] {
			i++
		}
		out.WriteString(redacted)
	}
	return out.String(), true
}

var oracleTokens = []string{"a", "b", "c", "ab", "ba", "aab", "RED", "ACT", "ED", "D", "R", "TED", "REDACT", redacted, "#", "/", "x"}

func randText(r *rand.Rand, maxTok int) string {
	var b strings.Builder
	for range r.Intn(maxTok + 1) {
		b.WriteString(oracleTokens[r.Intn(len(oracleTokens))])
	}
	return b.String()
}

// With REDACT_VORDER=1: random cases, each secret order checked against
// the oracle. Prints only counts and case numbers.
func TestVOrderOracle(t *testing.T) {
	if os.Getenv("REDACT_VORDER") != "1" {
		t.Skip()
	}
	r := rand.New(rand.NewSource(20261127))
	cases, orders, mism, kept, orderDiff := 0, 0, 0, 0, 0
	for c := 0; c < 30000; c++ {
		var secrets []string
		for range 1 + r.Intn(5) {
			sec := randText(r, 5)
			if r.Intn(3) == 0 {
				sec = randText(r, 2) + redacted + randText(r, 2)
			}
			secrets = append(secrets, sec)
		}
		// The message is made of echoes of the secrets with the marker
		// in each replaced by another secret, and random text between.
		var b strings.Builder
		for range 1 + r.Intn(4) {
			b.WriteString(randText(r, 3))
			sec := secrets[r.Intn(len(secrets))]
			sec = strings.ReplaceAll(sec, redacted, secrets[r.Intn(len(secrets))])
			b.WriteString(sec)
		}
		b.WriteString(randText(r, 3))
		s := b.String()
		want, ok := oracleEchoes(s, secrets)
		if !ok {
			continue
		}
		cases++
		first := ""
		k := 0
		permute(secrets, func(order []string) {
			got := redactSecretEchoes(s, order)
			orders++
			if k == 0 {
				first = got
			} else if got != first {
				orderDiff++
			}
			k++
			if got != want {
				mism++
				// kept: the oracle masks a byte this output keeps (fewer
				// markers' worth of text removed).
				if len(strings.ReplaceAll(got, redacted, "")) > len(strings.ReplaceAll(want, redacted, "")) {
					kept++
				}
				if mism <= 5 {
					t.Logf("case %d differs from the oracle", c)
				}
			}
		})
	}
	fmt.Printf("VORDER cases=%d orders=%d differ=%d kept_more=%d order_dependent=%d\n", cases, orders, mism, kept, orderDiff)
	if mism > 0 || orderDiff > 0 {
		t.Errorf("differs from the oracle in %d orders (%d keep more), %d order-dependent", mism, kept, orderDiff)
	}
}
