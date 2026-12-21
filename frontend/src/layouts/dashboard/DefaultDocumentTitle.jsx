import React from "react";
import { Helmet } from "react-helmet-async";

// The tab title when the page on screen sets none. Without it the browser
// keeps the title of the page the person left, because a title is only
// written when some page supplies one.
export default function DefaultDocumentTitle() {
  return <Helmet defaultTitle="Future AGI" />;
}
