import React from "react";
import PropTypes from "prop-types";

// What stands in the place of the words when none of them can be shown, while
// what was read of them still can: the quotes the reading kept are all there
// is to check it against.

/** `gone` as SessionWords gives it; `one` what the conversation is called. */
export default function WordsGone({
  gone = "deleted",
  one = "session",
  reading,
}) {
  const quotes = reading?.diagnosis.quotes ?? [];
  return (
    <div className="gone" data-testid="session-words-gone">
      <p className="lead">
        {gone === "unreadable"
          ? `The words of this ${one} can't be shown.`
          : `The words of this ${one} are no longer stored.`}
      </p>
      {quotes.length > 0 && (
        <>
          <p>
            {quotes.length === 1
              ? "One quote the reading kept is all there is to check it against."
              : `${quotes.length} quotes the reading kept are all there is to check it against.`}
          </p>
          {quotes.map((quote) => (
            <p key={quote.text} dir="auto">{`“${quote.text}”`}</p>
          ))}
        </>
      )}
    </div>
  );
}
WordsGone.propTypes = {
  gone: PropTypes.oneOf(["deleted", "unreadable"]),
  one: PropTypes.string,
  reading: PropTypes.object,
};
