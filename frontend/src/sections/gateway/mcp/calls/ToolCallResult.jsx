import React from "react";
import PropTypes from "prop-types";
import Typography from "@mui/material/Typography";

import { ResultFields } from "../../connectors/components/ResultView";
import { firstResultText } from "../../connectors/tool-form";
import KeyValueList from "../components/KeyValueList";
import RawResult from "../components/RawResult";

const textOf = (value) =>
  typeof value === "string" && value.trim() ? value : undefined;

function countAddressList(text) {
  let count = 0;
  let start = 0;
  let quoted = false;
  let angled = false;
  for (let index = 0; index < text.length; index += 1) {
    const char = text[index];
    if (quoted && char === "\\") index += 1;
    else if (char === '"') quoted = !quoted;
    else if (!quoted) {
      if (char === "<" || char === ">") {
        const opens = char === "<";
        if (opens === angled) return null;
        angled = opens;
      } else if (!angled && char === ",") {
        if (text.slice(start, index).trim()) count += 1;
        start = index + 1;
      } else if (!angled && /[():;]/.test(char)) {
        // Comments and group syntax need more than a comma-list parser.
        return null;
      }
    }
  }
  if (quoted || angled) return null;
  return count + (text.slice(start).trim() ? 1 : 0);
}

function countAddresses(value) {
  if (Array.isArray(value)) return value.length;
  if (typeof value === "string") return countAddressList(value);
  return textOf(value?.Email) || textOf(value?.email) || textOf(value?.address)
    ? 1
    : 0;
}

const RECIPIENT_FIELDS = ["to", "cc", "bcc", "To", "Cc", "Bcc"];
function countRecipients(parts) {
  let total = 0;
  for (const part of parts) {
    for (const field of RECIPIENT_FIELDS) {
      const count = countAddresses(part?.[field]);
      if (count === null) return null;
      total += count;
    }
  }
  return total;
}

const messagesOf = (args) =>
  Array.isArray(args?.Messages) ? args.Messages : [];

function sendSummary(args, result, content) {
  const messages = [...messagesOf(args), ...messagesOf(args?.body)];
  const recipients = countRecipients([args, args?.body, ...messages]);
  const subject =
    textOf(args?.subject) ??
    textOf(args?.body?.subject) ??
    textOf(messages[0]?.Subject);
  const status = result?._meta?.["com.futureagi/vendor"]?.status;
  return [
    {
      label: "Recipients",
      value: recipients
        ? `${recipients} recipient${recipients === 1 ? "" : "s"}`
        : undefined,
    },
    { label: "Subject", value: subject },
    {
      label: "Vendor status",
      value: typeof status === "number" ? String(status) : textOf(status),
    },
    {
      label: "Vendor message",
      value: textOf(content?.message) ?? textOf(content),
    },
  ].filter(({ value }) => value !== undefined);
}

export default function ToolCallResult({ tool, args, result }) {
  const content = firstResultText(result);
  const send =
    /(?:^|[\s/_-])(?:re)?send(?:[\s/_-]|$)/i.test(tool) ||
    /^(?:re)?send[A-Z]/.test(tool);
  const summary = send ? sendSummary(args, result, content) : [];
  return (
    <>
      {summary.length > 0 ? (
        <KeyValueList rows={summary} />
      ) : content && typeof content === "object" ? (
        <ResultFields value={content} />
      ) : content != null ? (
        <Typography
          typography="s2"
          sx={{ overflowWrap: "anywhere", whiteSpace: "pre-wrap" }}
        >
          {String(content)}
        </Typography>
      ) : null}
      {result !== undefined ? (
        <RawResult value={result} label="Result" />
      ) : (
        <Typography typography="s2" color="text.secondary">
          No result was recorded.
        </Typography>
      )}
    </>
  );
}

ToolCallResult.propTypes = {
  tool: PropTypes.string.isRequired,
  args: PropTypes.object,
  result: PropTypes.any,
};
