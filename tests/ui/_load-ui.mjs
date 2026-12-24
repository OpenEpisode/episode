// Loads a real UI module with its whole real import graph as data: URLs, so only
// the modules named in `overrides` (typically api.js and view.js) are replaced.
import { readFile } from "node:fs/promises";

const uiDir = new URL("../../src/episode/ui/", import.meta.url);
const toUrl = source => "data:text/javascript;base64," + Buffer.from(source).toString("base64");

export async function loadUi(entry, overrides = {}) {
  const cache = new Map();
  const build = async name => {
    if (cache.has(name)) return cache.get(name);
    let source = overrides[name] ?? await readFile(new URL(name, uiDir), "utf8");
    for (const [full, dependency] of [...source.matchAll(/from "\.\/([\w.-]+\.js)(?:\?[^"]*)?"/g)]) {
      source = source.replaceAll(full, `from ${JSON.stringify(await build(dependency))}`);
    }
    const url = toUrl(source);
    cache.set(name, url);
    return url;
  };
  return import(await build(entry));
}
