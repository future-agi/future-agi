import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Checkbox from "@mui/material/Checkbox";
import FormControlLabel from "@mui/material/FormControlLabel";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { useSearchParams } from "react-router-dom";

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

// The most entries the box names one by one.
const NAMED = 8;
const named = (names) =>
  `${names.slice(0, NAMED).join(", ")}${names.length > NAMED ? ` and ${names.length - NAMED} more` : ""}`;

// The dialog in front of each action that cannot be undone with one click.
const CONFIRM = {
  unverify: {
    title: (handle) => `Remove verification from @${handle}?`,
    text: "The publisher returns to the Community tier without a verified badge, and your message is emailed to them.",
    button: "Remove verification",
    color: "error",
  },
  suspend: {
    title: (handle) => `Suspend publisher @${handle}?`,
    text: MODERATION_CONSEQUENCES.suspend_publisher,
    more: "You can bring the entries back when you end the suspension within 90 days. After that their files may be deleted, and nothing comes back by itself.",
    button: "Suspend publisher",
    color: "error",
  },
  unsuspend: {
    title: (handle) => `Unsuspend publisher @${handle}?`,
    text: "The publisher can publish again and gets an email. Their old publishing tokens stay revoked; they create new ones.",
    button: "Unsuspend publisher",
    color: "primary",
  },
};

function Actions({ publisher }) {
  const [note, setNote] = useState("");
  const [message, setMessage] = useState("");
  const act = usePublisherAction();
  const [confirming, setConfirming] = useState(null);
  const [bringBack, setBringBack] = useState(true);
  const removed = publisher.removedBySuspension || [];
  const blocked = publisher.blockedFromComingBack || [];
  const tooLate = publisher.tooLateToBringBack || [];
  const yanked = publisher.blockedYankedVersions || [];
  const elsewhere = publisher.waitingElsewhere || [];
  const free =
    (bringBack ? publisher.freeAfterThis : publisher.freeIfLeftRemoved) || [];
  // Those that wait on, because leaving these removed keeps their files blocked.
  const held = (publisher.freeAfterThis || []).filter(
    (name) => !free.includes(name),
  );
  const box = CONFIRM[confirming];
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
        ...(action === "unsuspend" ? { shownEntries: removed } : {}),
        ...(action === "unsuspend" && removed.length
          ? { restoreEntries: bringBack }
          : {}),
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
              onClick={() => {
                if (
                  ![removed, blocked, tooLate, elsewhere].some((l) => l.length)
                ) {
                  run("unsuspend");
                  return;
                }
                act.reset();
                setBringBack(true);
                setConfirming("unsuspend");
              }}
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
        title={box?.title(publisher.handle)}
        onClose={() => !act.isPending && setConfirming(null)}
        closeDisabled={act.isPending}
        content={
          <>
            <Typography typography="s2">{box?.text}</Typography>
            {box?.more && (
              <Typography typography="s2" sx={{ mt: 1 }}>
                {box.more}
              </Typography>
            )}
            {confirming === "unsuspend" && tooLate.length > 0 && (
              <Typography
                typography="s2"
                sx={{ mt: 1, overflowWrap: "anywhere" }}
              >
                {`The suspension lasted more than 90 days, so the files of ${tooLate.length === 1 ? "the entry" : `the ${tooLate.length} entries`} that it removed may be deleted. ${tooLate.length === 1 ? "It stays" : "They stay"} removed: ${named(tooLate)}`}
              </Typography>
            )}
            {confirming === "unsuspend" && blocked.length > 0 && (
              <Typography
                typography="s2"
                sx={{ mt: 1, overflowWrap: "anywhere" }}
              >
                {`${blocked.length === 1 ? "One entry stays" : `${blocked.length} entries stay`} removed, because ${blocked.length === 1 ? "its" : "their"} files are on the blocklist: ${named(blocked)}. Look at the block on the Blocklist page and lift it only when it is wrong. Otherwise restore ${blocked.length === 1 ? "the entry on its page" : "each on its page"} later: a blocked version stays off the Hub then.`}
              </Typography>
            )}
            {confirming === "unsuspend" && elsewhere.length > 0 && (
              <Typography
                typography="s2"
                sx={{ mt: 1, overflowWrap: "anywhere" }}
              >
                {`${elsewhere.length === 1 ? "One entry was" : `${elsewhere.length} entries were`} moved to a publisher that is suspended too: ${named(elsewhere)}. You can bring ${elsewhere.length === 1 ? "it" : "them"} back when that suspension ends.`}
              </Typography>
            )}
            {confirming === "unsuspend" && removed.length > 0 && (
              <Box sx={{ mt: 1 }}>
                <FormControlLabel
                  sx={{ ml: 0 }}
                  control={
                    <Checkbox
                      size="small"
                      checked={bringBack}
                      onChange={(e) => setBringBack(e.target.checked)}
                    />
                  }
                  label={`Bring back the ${removed.length === 1 ? "entry" : `${removed.length} entries`} that the suspension removed`}
                />
                <Typography
                  typography="s2"
                  color="text.secondary"
                  sx={{ overflowWrap: "anywhere" }}
                >
                  {named(removed)}
                </Typography>
                <Typography
                  typography="s2"
                  color="text.secondary"
                  sx={{ mt: 1 }}
                >
                  Files of an entry that stays removed may be deleted 90 days
                  after the suspension began. Then nothing comes back by itself.
                </Typography>
                {bringBack && yanked.length > 0 && (
                  <Typography typography="s2" sx={{ mt: 1, overflowWrap: "anywhere" }}>
                    {`Yanked ${yanked.length === 1 ? "version" : "versions"} with files on the blocklist: ${named(yanked)}. ${yanked.length === 1 ? "It stays" : "They stay"} off the Hub until the block is lifted.`}
                  </Typography>
                )}
              </Box>
            )}
            {confirming === "unsuspend" && free.length > 0 && (
              <Typography
                typography="s2"
                sx={{ mt: 1, overflowWrap: "anywhere" }}
              >
                {`${free.length === 1 ? "One entry" : `${free.length} entries`} with the same files stayed removed only because of this suspension: ${named(free)}. After this, restore ${free.length === 1 ? "it on its page" : "each on its page"}.`}
              </Typography>
            )}
            {confirming === "unsuspend" && held.length > 0 && (
              <Typography
                typography="s2"
                sx={{ mt: 1, overflowWrap: "anywhere" }}
              >
                {`The files of ${held.length === 1 ? "one other entry" : `${held.length} other entries`} stay blocked while ${removed.length === 1 ? "the entry above stays" : "the entries above stay"} removed: ${named(held)}.`}
              </Typography>
            )}
            {actionError}
          </>
        }
        action={
          <Button
            variant="contained"
            color={box?.color}
            disabled={
              confirming === "unverify" ? verificationDisabled : disabled
            }
            onClick={() => run(confirming)}
          >
            {box?.button}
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

// How many there are, in words, for the line above the list. `more` says that
// the list goes on after these.
function countLine(count, more, words, requested) {
  const number = more ? `More than ${count}` : `${count}`;
  const one = count === 1 && !more;
  if (words) return `${number} ${one ? "publisher matches" : "publishers match"}`;
  const what = requested ? "verification request" : "publisher";
  return `${number} ${what}${one ? "" : "s"}`;
}

// Publisher verification and suspension (SPEC §6.5, §5.5). The tab and the
// search are in the address.
export default function HubPublishersReviewPage() {
  const me = useHubMe();
  const [search, setSearch] = useSearchParams();
  const filter = search.get("list") === "all" ? "" : "requested";
  const words = (search.get("q") || "").trim();
  const [typed, setTyped] = useState(words);
  const list = `${filter} ${words}`;
  // Another list starts with its first part again.
  const [part, setPart] = useState({ list, shown: ROWS_AT_ONCE });
  const shown = part.list === list ? part.shown : ROWS_AT_ONCE;

  // The words this page has put into the address and not yet read back from it.
  const sent = useRef([]);
  const timer = useRef(null);
  const show = (nextFilter, nextWords) => {
    // A search that still waits would bring the tab before back.
    clearTimeout(timer.current);
    if (nextWords !== (sent.current.at(-1) ?? words))
      sent.current.push(nextWords);
    const next = new URLSearchParams(search);
    if (nextFilter) next.delete("list");
    else next.set("list", "all");
    if (nextWords) next.set("q", nextWords);
    else next.delete("q");
    setSearch(next, { replace: true });
  };
  const latest = useRef(null);
  latest.current = (nextWords) => show(filter, nextWords);
  // The field follows the address when a link or the browser changed it. Its
  // own words come back a moment later, and by then somebody has typed on.
  useEffect(() => {
    const own = sent.current.indexOf(words);
    sent.current = own < 0 ? [] : sent.current.slice(own + 1);
    if (own < 0) setTyped((now) => (now.trim() === words ? now : words));
  }, [words]);
  useEffect(() => {
    const next = typed.trim();
    if (next === words) return undefined;
    timer.current = setTimeout(() => latest.current(next), SEARCH_PAUSE_MS);
    return () => clearTimeout(timer.current);
  }, [typed, words]);

  const publishers = useReviewPublishers(
    // One more than the page draws tells whether there are more.
    { verification: filter, q: words, limit: shown + 1 },
    Boolean(me.data?.isMaintainer),
  );
  // What the page draws is the last part that arrived. While the next part or
  // another search loads, those rows stay, and with them a note somebody is
  // writing in one. They also stay when the next part does not arrive; when
  // another search does not, the error stands in their place.
  const arrived = Boolean(publishers.data) && !publishers.isPlaceholderData;
  const last = useRef({ list: null, rows: [], shown: ROWS_AT_ONCE });
  if (arrived) last.current = { list, rows: publishers.data, shown };
  const drawn = last.current;
  const sameList = drawn.list === list;
  // Rows of the search before, until this one has an answer.
  const stale = !sameList && publishers.isPlaceholderData;
  const rows = sameList || stale ? drawn.rows.slice(0, drawn.shown) : [];
  const more = rows.length > 0 && drawn.rows.length > drawn.shown;
  // The empty answer to the words before says nothing about these.
  const waiting = publishers.isLoading || (stale && rows.length === 0);
  const longer = sameList && shown > drawn.shown;
  const failed = publishers.isError;
  const again = () => publishers.refetch();

  // The button leaves the page with the last part. Whoever pressed it with the
  // keyboard goes on from the line beside it, not from the top of the page.
  const end = useRef(null);
  const pressed = useRef(false);
  useEffect(() => {
    if (longer || !pressed.current) return;
    pressed.current = false;
    if (document.activeElement === document.body) end.current?.focus();
  }, [longer]);
  const showMore = () => {
    if (longer) {
      if (failed) again();
      return;
    }
    pressed.current = true;
    setPart({ list, shown: shown + ROWS_AT_ONCE });
  };

  let count = "";
  if (waiting || stale || (longer && !failed)) count = "Loading…";
  else if (rows.length > 0)
    count = countLine(rows.length, more, words, Boolean(filter));
  let moreLabel = `Show ${ROWS_AT_ONCE} more`;
  if (longer) moreLabel = failed ? "Try again" : "Loading…";
  let nobody = filter ? "No verification requests" : "No publishers";
  if (words)
    nobody = filter
      ? `No verification request matches "${words}"`
      : `No publisher matches "${words}"`;
  return (
    <MaintainerGate
      title="Publishers"
      documentTitle="Publisher review"
      description="Verification requests, verified badges and suspensions."
      testId="hub-publishers-review"
    >
      <SortTabsLite
        value={filter}
        onChange={(next) => show(next, typed.trim())}
        options={[
          ["requested", "Verification requests"],
          ["", "All publishers"],
        ]}
      />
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
      <Typography
        role="status"
        typography="s1"
        color="text.secondary"
        data-testid="hub-publishers-found"
      >
        {count}
      </Typography>
      {failed && !longer && (
        <HubError
          compact={rows.length > 0}
          title={rows.length > 0 ? "This list may be out of date" : undefined}
          error={publishers.error}
          onRetry={again}
        />
      )}
      {waiting ? (
        <HubSkeletonCards count={2} />
      ) : rows.length === 0 ? (
        !failed && (
          <HubEmpty
            title={nobody}
            description={
              words && filter
                ? 'A publisher without an open request is under "All publishers".'
                : undefined
            }
          />
        )
      ) : (
        <Box
          aria-busy={stale || undefined}
          data-testid="hub-publishers-rows"
          sx={{
            display: "flex",
            flexDirection: "column",
            gap: 2,
            opacity: stale ? 0.6 : 1,
            transition: "opacity 120ms",
          }}
        >
          {rows.map((p) => (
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
          ))}
        </Box>
      )}
      {failed && longer && <HubError compact error={publishers.error} />}
      {(more || drawn.shown > ROWS_AT_ONCE) && rows.length > 0 && !stale && (
        <Box sx={{ display: "flex", gap: 1.5, alignItems: "center" }}>
          <Typography
            ref={end}
            tabIndex={-1}
            typography="s2"
            color="text.secondary"
          >
            {more
              ? `Showing the first ${rows.length} publishers.`
              : `Showing all ${rows.length} publishers.`}
          </Typography>
          {more && (
            // Not `disabled`: a disabled button loses the keyboard focus.
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              aria-disabled={(longer && !failed) || undefined}
              onClick={showMore}
              sx={{ opacity: longer && !failed ? 0.6 : 1 }}
            >
              {moreLabel}
            </Button>
          )}
        </Box>
      )}
    </MaintainerGate>
  );
}
