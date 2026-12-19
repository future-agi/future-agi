package pricingname

import (
	"context"
	"time"
)

type pricedAtKey struct{}

// WithPricedAt returns ctx carrying the instant a span is priced at, its start
// time. It lives here, beside the saved names, because conversion sets it and
// the pricer reads it, and conversion cannot import the pricer.
func WithPricedAt(ctx context.Context, at time.Time) context.Context {
	return context.WithValue(ctx, pricedAtKey{}, at)
}

// PricedAtFrom returns the instant WithPricedAt stored.
func PricedAtFrom(ctx context.Context) (time.Time, bool) {
	at, ok := ctx.Value(pricedAtKey{}).(time.Time)
	return at, ok
}
