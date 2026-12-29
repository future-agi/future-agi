import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import TopicTranscript from "./TopicTranscript";

/**
 * The conversation open over the topic's page: the one its address names
 * (`addressed`: `{id, only, row, openedTimes}`, `id` null for none), or the
 * one just pressed, which `opener.current(opened)` shows at once. The page
 * behind is drawn again when the address changes, which can take seconds, so
 * the address follows (`openFromPage` in LiveTopicDetail). The rest is
 * TopicTranscript's.
 */
export default function OpenedConversation({ opener, addressed, ...rest }) {
  const [pressed, setPressed] = useState(null);
  useEffect(() => {
    opener.current = setPressed;
    return () => {
      opener.current = null;
    };
  }, [opener]);
  useEffect(() => {
    if (addressed.id) setPressed(null);
  }, [addressed.id]);
  const { id, only, row, openedTimes } = addressed.id
    ? addressed
    : pressed ?? addressed;
  if (!id) return null;
  return (
    <TopicTranscript
      {...rest}
      id={id}
      only={only}
      known={row?.unit_id === id ? row : null}
      openedTimes={openedTimes}
    />
  );
}
OpenedConversation.propTypes = {
  /** Holds `(opened) => void` while this is on the page; null closes it. */
  opener: PropTypes.object.isRequired,
  addressed: PropTypes.object.isRequired,
};
