import React from "react";
import Alert from "@mui/material/Alert";

// The server answers a read of a resource or a prompt to an organization's
// Owners and Admins only, so nobody else is sent there.
export default function AdminReadsOnly() {
  return <Alert severity="info">Only an Owner or Admin can read this.</Alert>;
}
