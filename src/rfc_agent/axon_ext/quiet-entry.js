/**
 * Pi extension entry for quiet mode. It imports Pi's package statically: Pi loads extensions through its own
 * loader, which resolves that import (a lazy import() from a git package was not reliable). Kept apart from
 * package-entry.js so plain `node` can still import that file in the tests.
 */

import * as lib from "@earendil-works/pi-coding-agent";

import { makeQuiet } from "./quiet-mode.js";

export default (pi) => {
  if (process.env.RFC_AGENT_QUIET === "0") return;
  makeQuiet(pi, lib);
};
