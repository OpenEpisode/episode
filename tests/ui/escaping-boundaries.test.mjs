import assert from "node:assert/strict";
import { readFile, readdir } from "node:fs/promises";
import test from "node:test";

// EPI-20: the API returns raw values; each output context escapes for itself.
const uiDir = new URL("../../src/episode/ui/", import.meta.url);
const moduleUrl = source =>
  "data:text/javascript;base64," + Buffer.from(source).toString("base64");
const { escHtml, safeUrl, cssString, classToken, handleDelegatedClick, handleImageError } = await import(
  moduleUrl(await readFile(new URL("dom.js", uiDir), "utf8"))
);

const ADVERSARIAL = [
  `Tom & Jerry`,
  `"quoted" 'single' \`tick\``,
  `<script>alert(1)</script>`,
  `</script><img src=x onerror=alert(1)>`,
  `x' onmouseover='alert(1)`,
  `&amp; &lt;b&gt; &#039; entity look-alikes`,
  `café ‮ rtl \u{1F600}`,
];

test("escHtml neutralises markup in text and quoted attribute contexts once", () => {
  for (const value of ADVERSARIAL) {
    const escaped = escHtml(value);
    assert.doesNotMatch(escaped, /[<>"']/, value);
    const decoded = escaped
      .replaceAll("&lt;", "<").replaceAll("&gt;", ">").replaceAll("&quot;", '"')
      .replaceAll("&#039;", "'").replaceAll("&amp;", "&");
    assert.equal(decoded, value, "a single decode restores the original");
  }
});

test("safeUrl keeps http, https, relative and hash targets", () => {
  for (const url of [
    "https://example.test/a?b=1&c=2", "http://example.test", "/api/v1/evidence/1/file",
    "#event/abc", "relative/path", "../up", "?page=2",
  ]) assert.equal(safeUrl(url), url);
});

test("safeUrl rejects script-bearing and scheme-smuggling targets", () => {
  for (const url of [
    "javascript:alert(1)", "JaVaScRiPt:alert(1)", " \tjava\nscript:alert(1)",
    "data:text/html,<script>alert(1)</script>", "vbscript:x", "//evil.test/x",
    "file:///etc/passwd", "blob:https://x/y",
  ]) assert.equal(safeUrl(url), "#", url);
  assert.equal(safeUrl(null), "#");
  assert.equal(safeUrl(undefined), "#");
});

// A handler attribute is a JavaScript context. HTML escaping does not make
// interpolated data safe there, so handlers may only interpolate numeric indexes.
test("inline event handlers do not interpolate data", async () => {
  // Allowed: the API path constant, numeric indexes, Number(...) coercions and
  // findIndex(...) results. Everything else is data and must not reach a handler.
  const numericIndex =
    /^\s*(?:API|[A-Za-z]*[Ii]ndex|[Ii]dx|i|n|Number\([^)]*\)|[\w.]*\.findIndex\(.*\))\s*$/;
  const offenders = [];
  for (const name of (await readdir(uiDir)).filter(file => file.endsWith(".js"))) {
    const lines = (await readFile(new URL(name, uiDir), "utf8")).split("\n");
    lines.forEach((line, number) => {
      for (const handler of line.matchAll(/\bon[a-z]+="([^"]*)"/g)) {
        for (const part of handler[1].matchAll(/\$\{([^}]*)\}/g)) {
          if (!numericIndex.test(part[1])) offenders.push(`${name}:${number + 1} ${part[1].trim()}`);
        }
      }
    });
  }
  assert.deepEqual(offenders, [], "handlers interpolating data:\n" + offenders.join("\n"));
});

const clickOn = dataset => ({ target: { closest: () => ({ dataset }) } });

test("delegated clicks run only registered actions and pass the id as data", () => {
  const calls = [];
  const actions = { editDevice: id => calls.push(["editDevice", id]) };
  const hostile = `x'); alert(1); ('`;
  assert.equal(handleDelegatedClick(clickOn({ action: "editDevice", id: hostile }), actions, () => {}), true);
  assert.deepEqual(calls, [["editDevice", hostile]], "the id is passed through as plain data");
  for (const name of ["alert", "constructor", "__proto__", "toString"]) {
    assert.equal(handleDelegatedClick(clickOn({ action: name, id: "1" }), actions, () => {}), false, name);
  }
  assert.equal(handleDelegatedClick({ target: { closest: () => null } }, actions, () => {}), false);
});

test("delegated row navigation goes through safeUrl", () => {
  const visited = [];
  handleDelegatedClick(clickOn({ href: "#event/abc" }), {}, url => visited.push(url));
  handleDelegatedClick(clickOn({ href: "javascript:alert(1)" }), {}, url => visited.push(url));
  assert.deepEqual(visited, ["#event/abc", "#"]);
});

test("image fallback swaps the source once and rejects script URLs", () => {
  const image = { dataset: { fallbackSrc: "/api/v1/evidence/1/file" }, src: "" };
  handleImageError(image);
  assert.equal(image.src, "/api/v1/evidence/1/file");
  assert.equal(image.dataset.fallbackSrc, undefined);
  handleImageError(image);
  assert.equal(image.src, "/api/v1/evidence/1/file", "a second error is a no-op");
  const hostile = { dataset: { fallbackSrc: "javascript:alert(1)" }, src: "" };
  handleImageError(hostile);
  assert.equal(hostile.src, "#");
  const hidden = { dataset: { fallbackHide: "" }, hidden: false };
  handleImageError(hidden);
  assert.equal(hidden.hidden, true);
});

// An id taken from the URL or an API record is data. Concatenating it into an API
// path without encodeURIComponent lets a crafted value (for example one containing
// "%2F" or "?") address a different resource.
test("API paths never concatenate ids without encodeURIComponent", async () => {
  const resource = "(?:episodes|events|evidence|devices|areas|receipts|capture-profiles|recordings)";
  const concatenated = new RegExp(`["\`]/${resource}/["\`]?\\s*\\+|\`/${resource}/\\$\\{`);
  const offenders = [];
  for (const name of (await readdir(uiDir)).filter(file => file.endsWith(".js"))) {
    const lines = (await readFile(new URL(name, uiDir), "utf8")).split("\n");
    lines.forEach((line, number) => {
      if (concatenated.test(line) && !line.includes("encodeURIComponent")) {
        offenders.push(`${name}:${number + 1} ${line.trim().slice(0, 100)}`);
      }
    });
  }
  assert.deepEqual(offenders, [], "unencoded API path ids:\n" + offenders.join("\n"));
});

test("cssString quotes a value for an attribute selector and classToken reduces a class suffix", () => {
  assert.equal(cssString("onvif"), "onvif");
  assert.equal(cssString('a"b'), 'a\\"b', "a double quote is backslash-escaped");
  assert.equal(cssString("a\\b"), "a\\\\b", "a backslash is backslash-escaped");
  assert.equal(cssString("a\nb"), "a\\a b", "a newline becomes a CSS escape");
  assert.equal(cssString(null), "");
  // The result can never close the quoted selector value early.
  for (const hostile of [`x"] , [data-x="`, `\\"]`, `"\n"`]) {
    const quoted = cssString(hostile);
    assert.doesNotMatch(quoted.replace(/\\./gs, ""), /["\n]/, `no bare quote or newline survives: ${JSON.stringify(hostile)}`);
  }
  assert.equal(classToken("Degraded"), "degraded");
  assert.equal(classToken(`x"><img src=x onerror=1>`), "ximgsrcxonerror1");
  assert.equal(classToken(null), "");
});
