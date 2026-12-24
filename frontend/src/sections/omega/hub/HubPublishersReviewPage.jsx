import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { ConfirmDialog } from "src/components/custom-dialog";

import { MODERATION_CONSEQUENCES, MODERATION_NOTE_FIELDS } from "./constants";
import {
  useHubMe,
  usePublisherAction,
  useReviewPublishers,
} from "./api/queries";
import {
  HubEmpty,
  HubError,
  HubSection,
  HubSkeletonCards,
} from "./components/HubStates";
import MaintainerGate from "./components/MaintainerGate";
import { SortTabsLite } from "./components/SortTabsLite";
import TierBadge from "./components/TierBadge";

function Actions({ publisher }) {
  const [note, setNote] = useState("");
  const [message, setMessage] = useState("");
  const act = usePublisherAction();
  const [confirming, setConfirming] = useState(null);
  const disabled = !note.trim() || act.isPending;
  const verificationDisabled = !message.trim() || act.isPending;
  const verificationField = MODERATION_NOTE_FIELDS.ask_publisher;
  const noteField = publisher.suspended
    ? MODERATION_NOTE_FIELDS.unsuspend_publisher
    : MODERATION_NOTE_FIELDS.private;
  const run = async (action) => {
    const value = (
      action === "verify" || action === "unverify" ? message : note
    ).trim();
    if (!value || act.isPending) return;
    try {
      await act.mutateAsync({
        handle: publisher.handle,
        action,
        note: value,
      });
      if (action === "verify" || action === "unverify") setMessage("");
      else setNote("");
      setConfirming(null);
    } catch {
      // A failed confirmation stays open with its error and can be retried.
    }
  };
  const actionError = act.isError && (
    <Alert severity="error" sx={{ width: "100%" }}>
      {act.error.message}
    </Alert>
  );
  return (
    <Box
      sx={{
        display: "flex",
        gap: 1,
        alignItems: "flex-start",
        flexWrap: "wrap",
      }}
    >
      {(publisher.tier === "community" || publisher.tier === "verified") && (
        <Box
          sx={{
            display: "flex",
            gap: 1,
            flexWrap: "wrap",
            width: "100%",
            alignItems: "flex-start",
          }}
        >
          <TextField
            size="small"
            label={verificationField.label}
            helperText={verificationField.helperText}
            value={message}
            onChange={(e) => setMessage(e.target.value)}
            sx={{ flex: 1, minWidth: 200 }}
          />
          <Button
            size="small"
            variant={publisher.tier === "community" ? "contained" : "outlined"}
            disabled={verificationDisabled}
            onClick={() => {
              if (publisher.tier === "community") run("verify");
              else {
                act.reset();
                setConfirming("unverify");
              }
            }}
          >
            {publisher.tier === "community" ? "Verify" : "Remove verification"}
          </Button>
          {publisher.tier === "community" && publisher.verificationRequest && (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={verificationDisabled}
              // The server's "not verified" turns a waiting request down.
              onClick={() => run("unverify")}
            >
              Decline
            </Button>
          )}
        </Box>
      )}
      {publisher.tier !== "official" && (
        <Box
          sx={{
            display: "flex",
            gap: 1,
            flexWrap: "wrap",
            width: "100%",
            alignItems: "flex-start",
          }}
        >
          <TextField
            size="small"
            label={noteField.label}
            helperText={noteField.helperText}
            value={note}
            onChange={(e) => setNote(e.target.value)}
            sx={{ flex: 1, minWidth: 200 }}
          />
          {publisher.suspended ? (
            <Button
              size="small"
              variant="outlined"
              disabled={disabled}
              onClick={() => run("unsuspend")}
            >
              Unsuspend
            </Button>
          ) : (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={disabled}
              onClick={() => {
                act.reset();
                setConfirming("suspend");
              }}
            >
              Suspend
            </Button>
          )}
        </Box>
      )}
      {!confirming && actionError}
      <ConfirmDialog
        open={Boolean(confirming)}
        title={
          confirming === "unverify"
            ? `Remove verification from @${publisher.handle}?`
            : `Suspend publisher @${publisher.handle}?`
        }
        onClose={() => !act.isPending && setConfirming(null)}
        closeDisabled={act.isPending}
        content={
          <>
            <Typography typography="s2">
              {confirming === "unverify"
                ? "The publisher returns to the Community tier without a verified badge, and your message is emailed to them."
                : MODERATION_CONSEQUENCES.suspend_publisher}
            </Typography>
            {actionError}
          </>
        }
        action={
          <Button
            variant="contained"
            color="error"
            disabled={
              confirming === "unverify" ? verificationDisabled : disabled
            }
            onClick={() => run(confirming)}
          >
            {confirming === "unverify"
              ? "Remove verification"
              : "Suspend publisher"}
          </Button>
        }
      />
    </Box>
  );
}

Actions.propTypes = { publisher: PropTypes.object.isRequired };

// Every row has its own fields and buttons, so a Hub with thousands of
// publishers draws them in parts.
const ROWS_AT_ONCE = 20;
// A search applies once typing pauses.
const SEARCH_PAUSE_MS = 350;

// Publisher verification and suspension (SPEC §6.5, §5.5).
export default function HubPublishersReviewPage() {
  const me = useHubMe();
  const [filter, setFilter] = useState("requested");
  const [typed, setTyped] = useState("");
  const [words, setWords] = useState("");
  const [shown, setShown] = useState(ROWS_AT_ONCE);
  useEffect(() => {
    const next = typed.trim();
    if (next === words) return undefined;
    const timer = setTimeout(() => {
      setWords(next);
      setShown(ROWS_AT_ONCE);
    }, SEARCH_PAUSE_MS);
    return () => clearTimeout(timer);
  }, [typed, words]);
  const choose = (value) => {
    setFilter(value);
    setTyped("");
    setWords("");
    setShown(ROWS_AT_ONCE);
  };
  const publishers = useReviewPublishers(
    // One more than the page draws tells whether there are more.
    { verification: filter, q: words, limit: shown + 1 },
    Boolean(me.data?.isMaintainer),
  );
  // A longer list that did not arrive leaves the rows on the page, and with
  // them a note somebody is writing in one.
  const list = `${filter} ${words}`;
  const last = useRef({});
  if (publishers.data && !publishers.isPlaceholderData)
    last.current = { list, rows: publishers.data };
  const kept = last.current.list === list ? last.current.rows : [];
  const found = publishers.data || kept;
  const rows = found.slice(0, shown);
  // The empty answer to the words before says nothing about these.
  const waiting =
    publishers.isLoading ||
    (publishers.isPlaceholderData && rows.length === 0);
  return (
    <MaintainerGate
      title="Publishers"
      documentTitle="Publisher review"
      description="Verification requests, verified badges and suspensions."
      testId="hub-publishers-review"
    >
      <SortTabsLite
        value={filter}
        onChange={choose}
        options={[
          ["requested", "Verification requests"],
          ["", "All publishers"],
        ]}
      />
      {!filter && (
        <TextField
          size="small"
          type="search"
          label="Find a publisher"
          placeholder="Name or @handle"
          value={typed}
          onChange={(e) => setTyped(e.target.value)}
          inputProps={{ "data-testid": "hub-find-publisher" }}
          sx={{ maxWidth: 360 }}
        />
      )}
      {waiting ? (
        <HubSkeletonCards count={2} />
      ) : publishers.isError && rows.length === 0 ? null : rows.length === 0 ? (
        <HubEmpty
          title={
            words
              ? `No publisher matches "${words}"`
              : filter
                ? "No verification requests"
                : "No publishers"
          }
        />
      ) : (
        rows.map((p) => (
          <HubSection
            key={p.handle}
            title={`${p.displayName} (@${p.handle})`}
            action={<TierBadge tier={p.tier} verifiedAt={p.verifiedAt} />}
            testId="hub-publisher-review-row"
          >
            {p.verificationRequest && (
              <Typography
                typography="s2"
                sx={{ whiteSpace: "pre-wrap" }}
              >{`Evidence: ${p.verificationRequest}`}</Typography>
            )}
            {p.suspended && (
              <Typography typography="s2" color="error.main">
                Suspended
              </Typography>
            )}
            <Actions publisher={p} />
          </HubSection>
        ))
      )}
      {publishers.isError && (
        <HubError
          error={publishers.error}
          onRetry={() => publishers.refetch()}
        />
      )}
      {found.length > shown && (
        <Box sx={{ display: "flex", gap: 1.5, alignItems: "center" }}>
          <Typography typography="s2" color="text.secondary">
            {`Showing the first ${shown} publishers.`}
          </Typography>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={() => setShown(shown + ROWS_AT_ONCE)}
          >
            {`Show ${ROWS_AT_ONCE} more`}
          </Button>
        </Box>
      )}
    </MaintainerGate>
  );
}
