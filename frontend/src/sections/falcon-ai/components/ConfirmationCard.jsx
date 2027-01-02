import React, {
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";
import LoadingButton from "@mui/lab/LoadingButton";
import Iconify from "src/components/iconify";
import CallDetails from "./CallDetails";
import { confirmLabels, questionTitle } from "../helpers/confirmation";

const RESULT = {
  confirm: {
    label: "Confirmed",
    icon: "solar:check-linear",
    color: "success.main",
  },
  cancel: {
    label: "Cancelled",
    icon: "solar:close-linear",
    color: "text.secondary",
  },
};

// The line holds names from customers, so it is shown as text. Only the
// server's `code` marks are drawn, never links or HTML.
function CallText({ text }) {
  return text.split(/`([^`]+)`/).map((part, i) =>
    i % 2 ? (
      <Box
        key={i}
        component="code"
        sx={{
          fontFamily: "'SF Mono', 'Fira Code', Menlo, Consolas, monospace",
        }}
      >
        {part}
      </Box>
    ) : (
      part
    ),
  );
}

CallText.propTypes = {
  text: PropTypes.string.isRequired,
};

// The whole label or the short one: half of a name could be another name.
function ButtonLabel({ label, short }) {
  const ref = useRef(null);
  const [isCut, setIsCut] = useState(false);
  useLayoutEffect(() => {
    const check = () => {
      const { scrollWidth = 0, clientWidth = 0 } = ref.current || {};
      if (scrollWidth > clientWidth + 1) setIsCut(true);
    };
    check();
    const observer = new ResizeObserver(check);
    observer.observe(ref.current);
    return () => observer.disconnect();
  }, []);
  return (
    <Box ref={ref} component="span" sx={{ overflow: "hidden" }}>
      {isCut ? short : label}
    </Box>
  );
}

ButtonLabel.propTypes = {
  label: PropTypes.string.isRequired,
  short: PropTypes.string.isRequired,
};

export default function ConfirmationCard({ question, busy, onAnswer }) {
  const id = useId();
  const resultRef = useRef(null);
  const clickedRef = useRef(false);
  const { question_id, calls, also_covers, destructive, status, answer, note } =
    question;
  const closed = status === "closed";
  const sending = status === "sending";
  const result = RESULT[answer] || { label: note || "Answered in the chat" };

  // The clicked button goes away with the focus on it. Keep the place for the
  // keyboard, unless the person has moved on.
  useEffect(() => {
    if (!closed || !clickedRef.current) return;
    clickedRef.current = false;
    if (!document.activeElement || document.activeElement === document.body)
      resultRef.current?.focus({ preventScroll: true });
  }, [closed]);

  const click = (choice) => {
    clickedRef.current = true;
    onAnswer(question_id, choice);
  };

  const outcome = closed && (
    <Box
      ref={resultRef}
      tabIndex={-1}
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 0.5,
        mt: 1,
        outline: "none",
      }}
    >
      {result.icon && (
        <Iconify icon={result.icon} width={14} sx={{ color: result.color }} />
      )}
      <Typography
        typography="s1"
        color="text.secondary"
        sx={{ minWidth: 0, overflowWrap: "anywhere" }}
      >
        {result.label}
      </Typography>
    </Box>
  );
  // A saved question that could not be read stands in the reply's text.
  if (!calls.length) return outcome;

  const sentences = calls.map((_, i) => `${id}-call-${i}`).join(" ");

  return (
    <Box
      role="group"
      aria-labelledby={`${id}-title`}
      aria-busy={sending}
      sx={{
        border: 1,
        borderColor: "divider",
        borderRadius: "8px",
        bgcolor: "background.neutral",
        p: 1.5,
        mt: 1,
      }}
    >
      <Typography id={`${id}-title`} typography="s1" fontWeight={600}>
        {questionTitle(question)}
      </Typography>

      <Box
        component="ul"
        sx={{
          m: 0,
          mt: 0.5,
          p: 0,
          pl: calls.length > 1 ? 2 : 0,
          listStyle: calls.length > 1 ? "disc" : "none",
          "& li::marker": { color: "text.disabled" },
        }}
      >
        {calls.map((call, i) => (
          <Typography
            key={i}
            component="li"
            typography="s1"
            sx={{ mt: 0.25, overflowWrap: "anywhere" }}
          >
            <span id={`${id}-call-${i}`}>
              <CallText text={call.text} />
            </span>
            {call.details && (
              <CallDetails
                text={call.text}
                details={call.details}
                openAtOnce={call.details_open}
              />
            )}
          </Typography>
        ))}
      </Box>

      {also_covers.length > 0 && (
        <Typography
          typography="s3"
          color="text.secondary"
          sx={{ mt: 0.75, overflowWrap: "anywhere" }}
        >
          Also covers: {also_covers.join(", ")}
        </Typography>
      )}

      {outcome || (
        <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1, mt: 1.5 }}>
          <LoadingButton
            size="small"
            variant="contained"
            color={destructive ? "error" : "primary"}
            aria-describedby={sentences}
            disabled={busy || sending}
            loading={sending && answer === "confirm"}
            onClick={() => click("confirm")}
            sx={{ maxWidth: "100%" }}
          >
            <ButtonLabel {...confirmLabels(question)} />
          </LoadingButton>
          <LoadingButton
            size="small"
            variant="outlined"
            color="inherit"
            aria-describedby={sentences}
            disabled={busy || sending}
            loading={sending && answer === "cancel"}
            onClick={() => click("cancel")}
          >
            Cancel
          </LoadingButton>
        </Box>
      )}
    </Box>
  );
}

ConfirmationCard.propTypes = {
  question: PropTypes.shape({
    question_id: PropTypes.string,
    calls: PropTypes.arrayOf(
      PropTypes.shape({
        text: PropTypes.string.isRequired,
        details: PropTypes.string,
        details_open: PropTypes.bool,
      }),
    ).isRequired,
    also_covers: PropTypes.arrayOf(PropTypes.string).isRequired,
    destructive: PropTypes.bool,
    status: PropTypes.oneOf(["open", "sending", "closed"]).isRequired,
    answer: PropTypes.oneOf(["confirm", "cancel"]),
    note: PropTypes.string,
  }).isRequired,
  busy: PropTypes.bool,
  onAnswer: PropTypes.func.isRequired,
};
