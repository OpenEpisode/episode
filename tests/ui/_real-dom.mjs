// Loads the real src/episode/ui/dom.js for tests, so a stub can never hide an
// escaping bug (an identity escHtml would make every escaping assertion vacuous).
import { readFile } from "node:fs/promises";

export const realDomUrl = "data:text/javascript;base64,"
  + Buffer.from(await readFile(new URL("../../src/episode/ui/dom.js", import.meta.url), "utf8")).toString("base64");
