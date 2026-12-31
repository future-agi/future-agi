package modeldb

import "strings"

// A price in the config can name the vendor it is for
// (model_database.overrides.<model>.provider), and vendors charge differently
// for one model: OpenRouter's price for "deepseek/deepseek-v4.1-flash" is not
// DeepSeek's own. The price is filed under the model's id alone, so a call to
// DeepSeek found it too. ServedBy leaves it out there.

// vendorPrices are the overrides whose price is for one known vendor, with that
// vendor, and that a call to another one can do without: the list has a price
// for the model under the same id or, as Get reads it, without its prefix.
// Where it has none, the override stays the model's only price, as for a model
// of the operator's own that names its maker.
func vendorPrices(bundled map[string]*ModelInfo, overrides map[string]ModelOverride, zero priceDeclarations) map[string]string {
	named := make(map[string]string)
	rest := make(map[string]ModelOverride, len(overrides))
	for id, ov := range overrides {
		if vendor := entryVendor(ov.Provider); ov.Pricing != nil && knownCatalogVendors[vendor] {
			named[id] = vendor
		} else {
			rest[id] = ov
		}
	}
	if len(named) == 0 {
		return nil
	}
	list := newWithZero(bundled, rest, zero)
	for id := range named {
		if m, ok := list.get(id); (!ok || !m.Pricing.HasRate()) && !list.StatedFree(id, "", "") {
			delete(named, id)
		}
	}
	return named
}

// withVendorPrices is newWithZero and, where named (vendorPrices) has any, the
// database that a call to each of these vendors reads, and under "" the one of
// a call to any other known vendor.
func withVendorPrices(bundled map[string]*ModelInfo, overrides map[string]ModelOverride, zero priceDeclarations, named map[string]string) *ModelDB {
	db := newWithZero(bundled, overrides, zero)
	if len(named) == 0 {
		return db
	}
	db.byVendor = make(map[string]*ModelDB)
	add := func(vendor string) {
		if db.byVendor[vendor] != nil {
			return
		}
		kept := make(map[string]ModelOverride, len(overrides))
		for id, ov := range overrides {
			if of, ok := named[id]; !ok || of == vendor {
				kept[id] = ov
			}
		}
		db.byVendor[vendor] = newWithZero(bundled, kept, zero)
	}
	add("")
	for _, vendor := range named {
		add(vendor)
	}
	return db
}

// NamesVendors reports whether a price in the config is for one vendor only, so
// that ServedBy can differ from db.
func (db *ModelDB) NamesVendors() bool { return db != nil && len(db.byVendor) > 0 }

// ServedBy is db as a call to one connection reads its prices: without the
// prices that the config gives for another vendor. names are what is known of
// the connection, the surest first: the vendor whose address it calls, the name
// the price table has for it, its ID. One that nothing known fits reads every
// price, as a call with no provider does: a price must not be lost because a
// connection has a name of its own.
func (db *ModelDB) ServedBy(names ...string) *ModelDB {
	if !db.NamesVendors() {
		return db
	}
	view, known := db.byVendor[""], false
	for _, name := range names {
		if name == "" {
			continue
		}
		if of := db.byVendor[entryVendor(name)]; of != nil {
			view, known = of, true
			break
		}
		known = known || knownCatalogVendors[strings.ToLower(name)]
	}
	if !known {
		return db
	}
	if db.prepaid {
		view = view.ForPrepaidKeys()
	}
	if db.listPrices {
		view = view.WithListPrices()
	}
	return view
}
