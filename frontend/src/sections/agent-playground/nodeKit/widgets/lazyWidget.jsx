// A widget that loads on first use, so a drawer does not pull in its
// dependencies up front.
import React, { Suspense, lazy } from "react";
import ContentSkeleton from "src/components/content-skeleton";

export default function lazyWidget(load) {
  const Lazy = lazy(load);
  function LazyWidget(props) {
    return (
      <Suspense fallback={<ContentSkeleton variant="panel" />}>
        <Lazy {...props} />
      </Suspense>
    );
  }
  return LazyWidget;
}
