import { Box } from "@mui/material";
import PropTypes from "prop-types";
import React, { useCallback, useEffect, useState } from "react";
import { useScrollEnd } from "src/hooks/use-scroll-end";

const ScrollingWrapper = ({
  position,
  fieldWidth,
  width,
  scrollFunction = () => {},
  dependancies = [],
  children,
}) => {
  const scrollRef = useScrollEnd(scrollFunction, [...dependancies]);
  // More rows below the fold: a soft edge says the list scrolls.
  const [more, setMore] = useState(false);
  const measure = useCallback(() => {
    const el = scrollRef.current;
    if (!el) return;
    setMore(el.scrollTop + el.clientHeight < el.scrollHeight - 5);
  }, [scrollRef]);
  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return undefined;
    measure();
    el.addEventListener("scroll", measure);
    return () => el.removeEventListener("scroll", measure);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [measure, scrollRef, ...dependancies]);

  return (
    <Box
      sx={{
        position: "relative",
        display: "flex",
        flexDirection: "column",
        flex: 1,
        minHeight: 0,
      }}
    >
      <Box
        ref={scrollRef}
        data-testid="model-list-scroll"
        sx={{
          // Room under the last row only while the list scrolls, so the soft
          // edge never fades it out and a short list leaves no gap below it.
          pb: more ? 3.5 : 0,
          maxHeight: position?.height,
          ...(fieldWidth && { minWidth: fieldWidth, maxWidth: "400px" }),
          ...(width && { width: width }),

          height: "100%",
          overflowY: "auto",
          position: "relative",
        }}
      >
        {children}
      </Box>
      {more ? (
        <Box
          data-testid="scroll-hint"
          aria-hidden
          sx={{
            position: "absolute",
            left: 0,
            right: 0,
            bottom: 0,
            height: 28,
            pointerEvents: "none",
            background: (t) =>
              `linear-gradient(to bottom, transparent, ${t.palette.background.paper})`,
          }}
        />
      ) : null}
    </Box>
  );
};

export default ScrollingWrapper;

ScrollingWrapper.propTypes = {
  children: PropTypes.any,
  position: PropTypes.object,
  fieldWidth: PropTypes.string,
  width: PropTypes.number,
  scrollFunction: PropTypes.func,
  dependancies: PropTypes.array,
};
