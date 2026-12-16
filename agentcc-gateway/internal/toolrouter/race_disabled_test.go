//go:build !race

package toolrouter

import "time"

const coldCatalogLoadBudget = time.Second
