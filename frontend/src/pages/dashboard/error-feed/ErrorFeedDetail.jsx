import React from "react";
import { Helmet } from "react-helmet-async";
import ErrorFeedDetailView from "./ErrorFeedDetailView";

export default function ErrorFeedDetail() {
  return (
    <>
      <Helmet>
        <title>Error Feed</title>
      </Helmet>
      <ErrorFeedDetailView />
    </>
  );
}
