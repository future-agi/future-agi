package sessionlease

import (
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"strconv"
	"strings"
	"time"
)

// Lease ids are minted by the gateway (Store.MintID), never chosen by a
// caller, and carry their own issue time under the server's id key:
//
//	sl2.<issued>.<nonce>.<mac>
//
// issued is the issue time in decimal Unix milliseconds, nonce is 32
// lowercase hex characters of randomness, and mac is HMAC-SHA256 over
// "sl2.<issued>.<nonce>" in 64 lowercase hex characters. Each part has one
// spelling, so one id never reaches two Redis keys.
//
// Acquire refuses an id whose mac does not verify, and an id issued more than
// IDHorizon ago, without reading Redis. Every Redis key for an id lives at
// least retention (24 h) past its first acquire, which comes after its issue,
// and IDHorizon is shorter than retention by a clock-skew margin. So until the
// horizon a closed or denied id is refused from its Redis records, and after
// it statelessly: an id is never admitted again once released or denied, yet
// Redis keeps no record past retention.
const (
	idVersion = "sl2"
	// IDHorizon is how long after its issue an id may first be acquired.
	IDHorizon = 23 * time.Hour
	// retention is RETENTION_MS of scripts/directory.lua and scripts/lease.lua.
	retention = 24 * time.Hour
	// idFutureSkew is how far ahead of this clock an id's issue time may be:
	// the clock difference tolerated between gateway replicas.
	idFutureSkew = 5 * time.Minute
	// MinIDKeyBytes is the shortest id key the store accepts.
	MinIDKeyBytes = 32
	idNonceBytes  = 16
)

func idMAC(key []byte, body string) string {
	m := hmac.New(sha256.New, key)
	_, _ = m.Write([]byte(body))
	return hex.EncodeToString(m.Sum(nil))
}

func lowerHex(s string, n int) bool {
	if len(s) != n {
		return false
	}
	for i := 0; i < len(s); i++ {
		c := s[i]
		if (c < '0' || c > '9') && (c < 'a' || c > 'f') {
			return false
		}
	}
	return true
}

func mintID(key []byte, now time.Time) (string, error) {
	if len(key) < MinIDKeyBytes {
		return "", ErrUnavailable
	}
	var nonce [idNonceBytes]byte
	if _, err := rand.Read(nonce[:]); err != nil {
		return "", ErrUnavailable
	}
	body := idVersion + "." + strconv.FormatInt(now.UnixMilli(), 10) + "." + hex.EncodeToString(nonce[:])
	return body + "." + idMAC(key, body), nil
}

// verifyID reports when id was issued, or ErrBinding when id is not one this
// key minted, spelled as it was minted.
func verifyID(key []byte, id string) (time.Time, error) {
	if len(key) < MinIDKeyBytes {
		return time.Time{}, ErrUnavailable
	}
	parts := strings.Split(id, ".")
	if len(parts) != 4 || parts[0] != idVersion || !lowerHex(parts[2], 2*idNonceBytes) || !lowerHex(parts[3], 2*sha256.Size) {
		return time.Time{}, ErrBinding
	}
	issued, err := strconv.ParseInt(parts[1], 10, 64)
	if err != nil || issued <= 0 || strconv.FormatInt(issued, 10) != parts[1] {
		return time.Time{}, ErrBinding
	}
	want := idMAC(key, parts[0]+"."+parts[1]+"."+parts[2])
	if !hmac.Equal([]byte(want), []byte(parts[3])) {
		return time.Time{}, ErrBinding
	}
	return time.UnixMilli(issued), nil
}

// admitID is the acquire check: a minted id, issued within IDHorizon of now.
func admitID(key []byte, id string, now time.Time) error {
	issued, err := verifyID(key, id)
	if err != nil {
		return err
	}
	if issued.After(now.Add(idFutureSkew)) {
		return ErrClock
	}
	if now.Sub(issued) >= IDHorizon {
		return ErrGone
	}
	return nil
}
