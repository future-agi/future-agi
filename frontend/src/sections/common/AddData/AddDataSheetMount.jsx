// The one global Add-data sheet, mounted once in the dashboard route shell
// (routes/sections/dashboard.jsx). Every openAddData(...) caller (Add rows,
// New dataset, trace drawers, Observe bulk bars, the task-suite dialog)
// only flips useAddDataStore; without this mount nothing renders.
//
// The sheet's chunk loads on the first open, then stays mounted so its
// close animation and discard dialog keep working.
import React, { Suspense, useEffect, useState } from "react";
import lazyWithRetry from "src/utils/lazyWithRetry";
import { useAddDataStore } from "./addDataStore";

const AddDataSheet = lazyWithRetry(() => import("./AddDataSheet"));

export default function AddDataSheetMount() {
  const open = useAddDataStore((s) => s.open);
  const [wanted, setWanted] = useState(open);

  useEffect(() => {
    if (open) setWanted(true);
  }, [open]);

  if (!wanted && !open) return null;
  return (
    <Suspense fallback={null}>
      <AddDataSheet />
    </Suspense>
  );
}
