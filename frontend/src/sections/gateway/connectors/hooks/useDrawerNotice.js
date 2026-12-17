import { useEffect, useRef, useState } from "react";

import { notify, sayInDrawer } from "../notify";

// The app drawer's one inline notice: what the last change made in it came
// to, said in the drawer rather than in a toast over it (notify.js), for the
// app it was made on. A notice the drawer could not keep showing, because
// the change took the app off the list (the address still names it, but the
// drawer closed), is said once as a toast instead. One the person closed the
// drawer on is not said again. `noticeRef` goes on the notice's element, so
// it is scrolled into view when it changes.
export function useDrawerNotice(appId) {
  const [notice, setNotice] = useState(null);
  useEffect(() => {
    if (!appId) return undefined;
    return sayInDrawer(({ message, variant, kind }) =>
      setNotice({ appId, message, variant, kind }),
    );
  }, [appId]);
  const noticeSeen = useRef(null);
  const noticeRef = useRef(null);
  useEffect(() => {
    if (!notice) return;
    if (notice.appId === appId) {
      noticeSeen.current = notice;
      noticeRef.current?.scrollIntoView?.({ block: "nearest" });
      return;
    }
    const named =
      new URLSearchParams(window.location.search).get("app") === notice.appId;
    if (named || noticeSeen.current !== notice) {
      notify(notice.message, { variant: notice.variant });
    }
    setNotice(null);
  }, [notice, appId]);
  return { notice, setNotice, noticeRef };
}
