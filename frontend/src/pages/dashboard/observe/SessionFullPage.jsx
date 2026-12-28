import React, { useCallback, useEffect, useMemo, useRef } from "react";
import { Box } from "@mui/material";
import { Helmet } from "react-helmet-async";
import { useNavigate, useParams } from "react-router";
import { useSearchParams } from "react-router-dom";
import { paths } from "src/routes/paths";
import SessionScreen from "src/sections/projects/TracesDrawer/SessionScreen";

/** A session by its own address: the session screen beside the product's
 * menu. `?trace=<id>` opens it at that trace's turn. */
export default function SessionFullPage() {
  const { observeId, sessionId } = useParams();
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const screen = useRef(null);
  const traceId = searchParams.get("trace");
  const turn = Number(searchParams.get("turn"));
  const rowData = useMemo(() => ({ session_id: sessionId }), [sessionId]);
  const at = useMemo(
    () => ({
      traceId: traceId || undefined,
      turn: Number.isInteger(turn) && turn > 0 ? turn : undefined,
    }),
    [traceId, turn],
  );
  const close = useCallback(
    () => navigate(paths.dashboard.observeSessions(observeId)),
    [navigate, observeId],
  );
  useEffect(() => screen.current?.focusWords(), [sessionId]);
  return (
    <>
      <Helmet>
        <title>{`Session ${sessionId.slice(0, 8)}`}</title>
      </Helmet>
      <Box sx={{ height: "100%", minHeight: 0, minWidth: 0 }}>
        <SessionScreen
          key={sessionId}
          ref={screen}
          projectId={observeId}
          rowData={rowData}
          at={at}
          width="page"
          onClose={close}
        />
      </Box>
    </>
  );
}
