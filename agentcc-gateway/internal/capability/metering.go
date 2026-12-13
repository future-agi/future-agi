package capability

import (
	"crypto/sha256"
	"encoding/hex"
	"log/slog"
	"math"
	"net/http"
	"regexp"
	"strconv"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Managed tool metering (instant-t2): a managed tool attempt holds its worst
// case before any upstream I/O and settles once, as the existing
// managed-settlement spend record with product "tool". Settling never exceeds
// the hold: what a vendor charged above it is the platform's loss, written on
// the record and never billed.

const (
	// CodeUnitsOutOfBounds is the 400 for a call that asks for more units than
	// its SKU allows per call, or for an unbounded or invalid number of them.
	CodeUnitsOutOfBounds = "units_out_of_bounds"

	productTool = "tool"

	// ChargeStates of a tool record. A BYOK call writes no record.
	chargePriced       = "priced"
	chargePriceUnknown = "price_unknown"

	// holdTTLMargin is how long a hold outlives the vendor timeout, so a slow
	// but successful call still settles against a live hold.
	holdTTLMargin = time.Minute
)

// defaultMaxUnits bounds a SKU that declares no max_units_per_call, by its
// unit, so no managed call is ever unbounded.
var defaultMaxUnits = map[string]float64{
	"request": 100, "result": 1000, "page": 1000, "content_page": 1000, "image": 100, "clip": 100, "search_unit": 1000,
	"second": 86_400, "minute": 1440, "char_1k": 10_000, "gb": 1000, "container_hour": 1000, "gb_day": 1000,
}

const fallbackMaxUnits = 1000

// maxUnits is the most units one call of sku may ask for.
func maxUnits(sku SKU) float64 {
	if sku.MaxUnitsPerCall > 0 {
		return sku.MaxUnitsPerCall
	}
	if v, ok := defaultMaxUnits[sku.Unit]; ok {
		return v
	}
	return fallbackMaxUnits
}

// checkUnits refuses, before any hold or vendor call, a request whose units
// are invalid (negative, NaN, infinite) or exceed the bound of a managed
// candidate's SKU.
func checkUnits(capability string, cands []candidate, req Request) *models.APIError {
	invalid := math.IsNaN(req.Units) || math.IsInf(req.Units, 0) || req.Units < 0
	for _, cand := range cands {
		if !cand.managed() {
			continue
		}
		bound := maxUnits(cand.sku)
		if invalid || callUnits(cand.sku, req.Units) > bound {
			return &models.APIError{Status: http.StatusBadRequest, Type: models.ErrTypeInvalidRequest, Code: CodeUnitsOutOfBounds,
				Message: "The requested units are outside what '" + capability + "' allows per call (at most " +
					strconv.FormatFloat(bound, 'f', -1, 64) + ").",
				Metadata: map[string]any{"capability": capability, "max_units": bound}}
		}
	}
	return nil
}

// holdTTL is how long a managed hold lives: the configured TTL, and always
// longer than the capability's vendor timeout.
func (c *Core) holdTTL(capability string) time.Duration {
	return max(c.opts.HoldTTL, c.Timeout(capability)+holdTTLMargin)
}

var keyUnsafe = regexp.MustCompile(`[^A-Za-z0-9:_.-]`)

// settlementKey is a tool call's idempotency key: derived only from the
// gateway's attempt id, so a replay of one attempt carries the same key and
// no two attempts share one. Nothing the caller sends goes into it.
func settlementKey(attemptID string) string {
	key := "tool:" + keyUnsafe.ReplaceAllString(attemptID, "_")
	if len(key) > 128 {
		sum := sha256.Sum256([]byte(attemptID))
		key = "tool:h" + hex.EncodeToString(sum[:])[:60]
	}
	return key
}

// totalUnits is the quantity of a call: the units priced.
func totalUnits(units []Unit) float64 {
	var n float64
	for _, u := range units {
		n += u.Count
	}
	return n
}

func formatUnits(n float64) string { return strconv.FormatFloat(n, 'f', 6, 64) }

// toolRecord is the attempt's settlement as a tool spend record: the managed
// spend kind with product "tool", dimension the capability, provider the
// vendor and model the SKU. The amount never exceeds holdMicros; the excess
// of the vendor's cost over what is billed is platform_loss_micros. The
// record is built once, so a retry of the write is byte-identical.
func (c *Core) toolRecord(rc *models.RequestContext, org string, a *models.Attempt, cand candidate, capability string,
	units []Unit, holdMicros int64) billing.Settlement {
	var loss int64
	if a.BilledCostMicros > holdMicros {
		// The clamp fired: what the vendor charged above the hold is the platform's loss.
		loss = max(a.UpstreamCostMicros-holdMicros, 0)
		slog.Error("capability: vendor cost exceeded the hold; billing the hold, the platform absorbs the rest (on the record as platform_loss_micros)",
			"attempt_id", a.AttemptID, "org_id", org, "hold_micros", holdMicros, "platform_loss_micros", loss)
		a.BilledCostMicros = holdMicros
		a.LandedCostMicros = landedMicros(a.UpstreamCostMicros, a.BilledCostMicros, a.ProcessingFeeBps)
	}
	rec := settlementOf(rc, org, a, holdMicros, c.opts.MarkupBps)
	rec.PlatformLossMicros = loss
	rec.MarkupMicros = max(a.BilledCostMicros-a.UpstreamCostMicros, 0)
	rec.Product, rec.Dimension = productTool, capability
	rec.Model, rec.Unit = cand.sku.SKU, cand.sku.Unit
	rec.Quantity = formatUnits(totalUnits(units))
	rec.ChargeState = chargePriced
	if !cand.priced {
		rec.ChargeState = chargePriceUnknown
	}
	rec.IdempotencyKey = settlementKey(a.AttemptID)
	version := cand.card.TermsCheckedAt
	if version == "" {
		version = "unversioned"
	}
	rec.CatalogSnapshotID = "card:" + capability + "/" + cand.card.Vendor
	rec.PolicyVersion = "terms:" + version
	return rec
}

// logTool is what a tool call adds to the request log's metadata: the
// capability, vendor, sku, units, cost, cost source, credential type and the
// hold and settlement ids. Never a key or a payload.
type logTool struct {
	capability, vendor, sku, units, costUSD, costSource, credentialType, holdID, settlementID string
}

func (l *logTool) write(rc *models.RequestContext) {
	for k, v := range map[string]string{"tool_capability": l.capability, "tool_vendor": l.vendor, "tool_sku": l.sku,
		"tool_units": l.units, "tool_cost_usd": l.costUSD, "tool_cost_source": l.costSource,
		"tool_credential_type": l.credentialType, "tool_hold_id": l.holdID, "tool_settlement_id": l.settlementID} {
		if v != "" {
			rc.Metadata[k] = v
		}
	}
}
