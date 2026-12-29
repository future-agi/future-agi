package batch

import (
	"context"
	"net/http"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// KeyHeader is retired and is never accepted as a batch credential.
const KeyHeader = "x-agentcc-batch-key"
const ErrCodeBatchKeyRequired = "service_envelope_rejected"

var forwardedHeaders = []string{"X-Forwarded-For", "X-Real-IP"}

// Caller stores only non-secret audit IDs publicly. The principal and grant
// live on its unexported context, never on Batch or in JSON or log metadata.
type Caller struct {
	KeyID      string
	OrgID      string
	principal  context.Context
	remoteAddr string
	forwarded  http.Header
	kind       string
	keyPrint   string // auth.Identity.KeyPrint
	room       Room   // nil when nothing is counted
}

// Room is what the gateway counts for the memory of one batch.
type Room interface {
	// GiveBack ends what the batch holds since its submit. A second call does nothing.
	GiveBack()
	// ForItems marks the context of the batch's items, which need no room of their own.
	ForItems(ctx context.Context) context.Context
	// Keep counts n more bytes of results that the batch keeps in memory, and Forget
	// ends that: memory no longer has the batch.
	Keep(n int64)
	Forget()
	// Start waits until the results in memory leave room for that of one more item, or ctx
	// or stop ends. When ok, the item has that room until Ended, which counts the n bytes
	// of its result instead. When full, there is no room and there will be none.
	Start(ctx context.Context, stop <-chan struct{}) (ok, full bool)
	Ended(n int64)
	// StillFits is Start without the wait, for an item that has started and did not run
	// yet. When false, the item has no room any more.
	StillFits() bool
	// WasRead says that the caller has got all results of the batch, or, when all is
	// false, asks for them. When memory is short later, drop removes the batch.
	WasRead(all bool, drop func())
}

// WithRoom is c for a submit whose batch holds room. The submit passes it to the batch,
// or gives it back when it starts none.
func (c Caller) WithRoom(room Room) Caller {
	c.room = room
	return c
}

func (c Caller) giveRoomBack() {
	if c.room != nil {
		c.room.GiveBack()
	}
}

type callerKey struct{}

// submittedBy reports whether key submitted the batch whose record has keyID
// and print. A record without a print is of a key that has none, or of a
// gateway that did not store it yet.
func submittedBy(key auth.Identity, keyID, print string) bool {
	if print != "" {
		return print == key.KeyPrint
	}
	return key.KeyID != "" && key.KeyID == keyID
}

// KeyName names key in what the processor keeps under an idempotency key. With
// a replicated store it is the key's id also for a key of the config file: the
// replicas of the last release look for that.
func (p *Processor) KeyName(key auth.Identity) string {
	if p.replicated == nil && key.KeyPrint != "" {
		return key.KeyPrint
	}
	return key.KeyID
}

// How a batch's caller submitted it, as Meta.CallerKind records it. A batch
// whose record has no kind was stored by an older gateway and is never run.
const (
	callerKindAPIKey    = "api_key"
	callerKindDelegated = "delegated"
	callerKindInternal  = "internal"
)

// storedKind is the CallerKind a batch submitted by c is recorded with:
// internal for a batch with no principal (an internal job, which runs with
// none), and delegated for any principal not built by CallerForAPIKey.
func (c Caller) storedKind() string {
	if c.principal == nil {
		return callerKindInternal
	}
	if c.kind == "" {
		return callerKindDelegated
	}
	return c.kind
}

func withCaller(ctx context.Context, c Caller) context.Context {
	if c.principal != nil {
		ctx = auth.WithDelegationFrom(ctx, c.principal)
		ctx = auth.WithBatchKeyFrom(ctx, c.principal)
	}
	if c.room != nil {
		ctx = c.room.ForItems(ctx)
	}
	return context.WithValue(ctx, callerKey{}, c)
}
func callerFrom(ctx context.Context) (Caller, bool) {
	c, ok := ctx.Value(callerKey{}).(Caller)
	return c, ok
}

type KeyCheck struct{ keys *auth.KeyStore }
type Option func(*Processor)

// WithKeyStore supplies the membership/revocation snapshot for item checks.
// The legacy required argument is retained for source compatibility only:
// HTTP submits ALWAYS require a delegated principal, even with API auth off.
func WithKeyStore(keys *auth.KeyStore, _ bool) Option {
	return func(p *Processor) { p.keyCheck = &KeyCheck{keys: keys} }
}

func (p *Processor) CallerFor(r *http.Request) (Caller, *models.APIError) {
	key := auth.DelegatedPrincipal(r.Context())
	_, claims, ok := auth.DelegatedGrant(r.Context())
	if key == nil || !ok || p.keyCheck == nil || !p.keyCheck.keys.DelegatedEligible(claims, time.Now()) {
		err := models.ErrUnauthorized("service_envelope_rejected")
		err.Code = "service_envelope_rejected"
		return Caller{}, err
	}
	c := Caller{KeyID: key.ID, OrgID: claims.Org, principal: auth.WithDelegationFrom(context.Background(), r.Context()), remoteAddr: r.RemoteAddr, kind: callerKindDelegated}
	for _, h := range forwardedHeaders {
		if v := r.Header.Values(h); len(v) > 0 {
			if c.forwarded == nil {
				c.forwarded = make(http.Header)
			}
			c.forwarded[h] = append([]string(nil), v...)
		}
	}
	return c, nil
}

// CallerForAPIKey builds a Caller for an authenticated API key submitting a
// batch via /v1/batches. Raw API key material is never stored; each batch item
// resolves the live key from KeyStore so revocation or expiry stops queued items.
func CallerForAPIKey(r *http.Request, key auth.Identity) Caller {
	c := Caller{
		KeyID:      key.KeyID,
		OrgID:      key.OrgID,
		principal:  auth.WithBatchKeyPrincipal(context.Background(), key.KeyID, key.OrgID),
		remoteAddr: r.RemoteAddr,
		kind:       callerKindAPIKey,
		keyPrint:   key.KeyPrint,
	}
	for _, h := range forwardedHeaders {
		if v := r.Header.Values(h); len(v) > 0 {
			if c.forwarded == nil {
				c.forwarded = make(http.Header)
			}
			c.forwarded[h] = append([]string(nil), v...)
		}
	}
	return c
}

func (p *Processor) callerRejection(ctx context.Context) auth.DelegationRejection {
	if keyID, orgID, ok := auth.BatchKeyPrincipal(ctx); ok {
		if p.keyCheck == nil || p.keyCheck.keys == nil {
			return auth.DelegationUnavailable
		}
		if !p.keyCheck.keys.IsActiveForOrg(keyID, orgID) {
			return auth.DelegationRejection("key_revoked")
		}
		return ""
	}
	_, claims, delegated := auth.DelegatedGrant(ctx)
	// Submit/SubmitWithTraceID remain an internal API for non-HTTP jobs.
	if !delegated {
		return ""
	}
	if p.keyCheck == nil {
		return auth.DelegationUnavailable
	}
	return p.keyCheck.keys.DelegationRejection(claims, time.Now())
}
