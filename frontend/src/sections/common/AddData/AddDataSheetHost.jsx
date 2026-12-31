// The one mount of the Add-data sheet, in the dashboard layout, so every door
// that calls openAddData() finds it: the dataset pages, Observe and Simulate.
// The sheet's own chunk loads on the first open.
import React, { Suspense, useEffect, useState } from "react";
import lazyWithRetry from "src/utils/lazyWithRetry";
import { useAddDataStore } from "./addDataStore";

const AddDataSheet = lazyWithRetry(() => import("./AddDataSheet"));

export default function AddDataSheetHost() {
  const open = useAddDataStore((s) => s.open);
  const [asked, setAsked] = useState(open);
  useEffect(() => {
    if (open) setAsked(true);
  }, [open]);
  // A closed sheet stays mounted for its closing animation.
  if (!open && !asked) return null;
  return (
    <Suspense fallback={null}>
      <AddDataSheet />
    </Suspense>
  );
}
