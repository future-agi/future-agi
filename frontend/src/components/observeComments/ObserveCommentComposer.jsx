import React, { useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Stack, TextField, Typography } from "@mui/material";
import { useOrganization } from "src/contexts/OrganizationContext";
import { useOrgMembersInfinite } from "src/api/annotation-queues/annotation-queues";
import MentionPicker from "src/sections/common/Collab/MentionPicker";
import {
  activeMention,
  insertMentionName,
  mentionCandidates,
} from "src/sections/common/Collab/mentionModel";
import { OBSERVE_COMMENT_MAX_LENGTH } from "src/api/project/observe-comments";
import { mentionedIdsInBody } from "./mentions";

const MAX_SUGGESTIONS = 6;

/**
 * The box under an observe comment thread. Typing `@` and letters lists
 * people in the organization (the same org users endpoint the dataset and
 * queue comments use); picking one writes `@Name ` and adds them to the
 * comment's mentions.
 */
const ObserveCommentComposer = ({ onSubmit, submitting = false }) => {
  const { currentOrganizationId } = useOrganization();
  const inputRef = useRef(null);
  const anchorRef = useRef(null);
  const [body, setBody] = useState("");
  const [caret, setCaret] = useState(0);
  const [picked, setPicked] = useState([]);
  const [active, setActive] = useState(0);
  const [closedAt, setClosedAt] = useState(null);

  const mention = useMemo(() => {
    const m = activeMention(body, caret);
    return m && m.start !== closedAt ? m : null;
  }, [body, caret, closedAt]);

  const { data: members = [], isLoading } = useOrgMembersInfinite(
    mention ? currentOrganizationId : null,
    mention?.query ?? "",
  );
  const candidates = useMemo(
    () =>
      mention
        ? mentionCandidates(members, mention.query).slice(0, MAX_SUGGESTIONS)
        : [],
    [members, mention],
  );

  const trimmed = body.trim();
  const over = body.length > OBSERVE_COMMENT_MAX_LENGTH;
  const canSubmit = Boolean(trimmed) && !over && !submitting;

  const setFromInput = (e) => {
    const { value, selectionStart } = e.target;
    setBody(value);
    setCaret(Number.isFinite(selectionStart) ? selectionStart : value.length);
    setActive(0);
    setClosedAt(null);
  };

  const pick = (member) => {
    const next = insertMentionName(body, mention, member);
    setBody(next.text);
    setCaret(next.caret);
    setActive(0);
    setPicked((list) =>
      list.some((m) => m.id === member.id)
        ? list
        : [...list, { id: member.id, name: member.name }],
    );
    requestAnimationFrame(() => {
      const el = inputRef.current;
      if (!el) return;
      el.focus();
      el.setSelectionRange?.(next.caret, next.caret);
    });
  };

  const submit = async () => {
    if (!canSubmit) return;
    try {
      await onSubmit({
        body: trimmed,
        mentionedUserIds: mentionedIdsInBody(trimmed, picked),
      });
      setBody("");
      setCaret(0);
      setPicked([]);
    } catch {
      // The caller tells the user; the draft stays so nothing is lost.
    }
  };

  const onKeyDown = (e) => {
    if (mention && candidates.length) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        setActive((i) => (i + 1) % candidates.length);
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        setActive((i) => (i - 1 + candidates.length) % candidates.length);
        return;
      }
      if (e.key === "Enter" || e.key === "Tab") {
        e.preventDefault();
        pick(candidates[Math.min(active, candidates.length - 1)]);
        return;
      }
    }
    if (mention && e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      setClosedAt(mention.start);
      return;
    }
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
      e.preventDefault();
      submit();
    }
  };

  return (
    <Stack spacing={1} ref={anchorRef} data-testid="observe-comment-composer">
      <TextField
        inputRef={inputRef}
        multiline
        minRows={2}
        maxRows={8}
        size="small"
        fullWidth
        placeholder="Add a comment. Type @ to mention someone."
        value={body}
        onChange={setFromInput}
        onSelect={(e) =>
          setCaret(
            Number.isFinite(e.target.selectionStart)
              ? e.target.selectionStart
              : body.length,
          )
        }
        onKeyDown={onKeyDown}
        inputProps={{ "aria-label": "Comment" }}
        error={over}
      />
      <MentionPicker
        anchorEl={anchorRef.current}
        open={Boolean(mention)}
        candidates={candidates}
        active={active}
        onPick={pick}
        loading={isLoading}
      />
      <Stack direction="row" alignItems="center" justifyContent="space-between">
        <Box>
          {over && (
            <Typography typography="s3" color="error.main">
              {`Comments can be up to ${OBSERVE_COMMENT_MAX_LENGTH.toLocaleString()} characters.`}
            </Typography>
          )}
        </Box>
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={!canSubmit}
          onClick={submit}
        >
          {submitting ? "Posting…" : "Comment"}
        </Button>
      </Stack>
    </Stack>
  );
};

ObserveCommentComposer.propTypes = {
  onSubmit: PropTypes.func.isRequired,
  submitting: PropTypes.bool,
};

export default ObserveCommentComposer;
