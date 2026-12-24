// Real-browser keyboard and accessibility journeys (EPI-18, AC #4). Optional: this is
// not part of CI. See tests/e2e/README.md for how to run it.
//
//   node tests/e2e/keyboard.e2e.mjs
//
// Every journey drives the page with keyboard events only (Tab, Shift+Tab, Enter,
// Escape, arrows) and asserts where focus is. Automated checks only: what a screen
// reader announces still needs the manual review listed in the README.
import { loadPlaywright, seed, startApp } from "./harness.mjs";

const playwright = loadPlaywright();
const app = await startApp();
const results = [];
let failed = 0;
const check = (label, ok, detail = "") => {
  if (!ok) failed += 1;
  results.push(`${ok ? "PASS" : "FAIL"}  ${label}${!ok && detail ? `  -> ${detail}` : ""}`);
};

const launchOptions = process.env.EPISODE_E2E_CHROMIUM ? { executablePath: process.env.EPISODE_E2E_CHROMIUM } : {};
const browser = await playwright.chromium.launch(launchOptions);
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));

async function open(contextOptions = {}) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 800 }, ...contextOptions });
  const page = await context.newPage();
  const errors = [];
  page.on("pageerror", error => errors.push(String(error)));
  return { context, page, errors };
}

const focusInfo = page => page.evaluate(() => {
  const active = document.activeElement;
  return {
    tag: active?.tagName ?? "",
    label: (active?.getAttribute?.("aria-label") || active?.textContent || active?.getAttribute?.("name") || "").trim().slice(0, 40),
    inDialog: Boolean(active?.closest?.('[role="dialog"]')),
    inSidebar: Boolean(active?.closest?.("#sidebar")),
    marker: active?.dataset?.e2eInvoker ?? "",
  };
});
const isInert = (page, selector) => page.evaluate(selector => Boolean(document.querySelector(selector)?.inert), selector);
const mark = (page, locator) => locator.evaluate(element => { element.dataset.e2eInvoker = "yes"; });

let ids;
try {
  ids = await seed(app);
  const base = app.baseUrl;

  // ---- Camera list: ArrowUp/Down/Home/End are deterministic at every position
  {
    const { context, page } = await open();
    await page.goto(`${base}/#timeline`);
    await page.waitForSelector("[data-cam-toggle]", { state: "attached" });
    const toggles = page.locator("[data-cam-toggle]");
    const count = await toggles.count();
    check("timeline lists the three seeded cameras", count === 3, `count=${count}`);
    const indexOfFocus = () => page.evaluate(() => [...document.querySelectorAll("[data-cam-toggle]")].indexOf(document.activeElement));
    const expected = (key, from, last) => (key === "Home" ? 0 : key === "End" ? last : key === "ArrowDown" ? Math.min(last, from + 1) : Math.max(0, from - 1));
    for (const key of ["ArrowDown", "ArrowUp", "Home", "End"]) {
      for (let from = 0; from < count; from += 1) {
        await toggles.nth(from).focus();
        await page.keyboard.press(key);
        const landed = await indexOfFocus();
        check(`camera ${key} from position ${from + 1} of ${count}`, landed === expected(key, from, count - 1), `landed=${landed}`);
      }
    }
    await context.close();
  }

  // ---- Dialogs: focus in, Tab contained, Escape closes, focus restored, page inert
  {
    const { context, page, errors } = await open();
    await page.goto(`${base}/#areas`);
    const edit = page.locator('.resource-actions button:has-text("Edit")').first();
    await edit.waitFor();
    await edit.focus();
    await mark(page, edit);
    await page.keyboard.press("Enter");
    await page.waitForSelector(".dialog");
    let info = await focusInfo(page);
    check("editor dialog: focus moves into the dialog", info.inDialog, JSON.stringify(info));
    check("editor dialog: the first field has focus", info.tag === "INPUT", JSON.stringify(info));
    check("editor dialog: the page behind is inert", (await isInert(page, "#sidebar")) && (await isInert(page, "main")));

    let stayedInside = true;
    for (let step = 0; step < 14; step += 1) {
      await page.keyboard.press("Tab");
      stayedInside &&= (await focusInfo(page)).inDialog;
    }
    check("editor dialog: Tab cycles inside the dialog", stayedInside);
    stayedInside = true;
    for (let step = 0; step < 14; step += 1) {
      await page.keyboard.press("Shift+Tab");
      stayedInside &&= (await focusInfo(page)).inDialog;
    }
    check("editor dialog: Shift+Tab cycles inside the dialog", stayedInside);

    await page.keyboard.press("Escape");
    await page.waitForSelector(".dialog", { state: "detached" });
    info = await focusInfo(page);
    check("editor dialog: Escape closes it", true);
    check("editor dialog: focus returns to the button that opened it", info.marker === "yes", JSON.stringify(info));
    check("editor dialog: the page is live again", !(await isInert(page, "#sidebar")) && !(await isInert(page, "main")));

    // Confirmation-only dialog: no field, so focus must still land on a control.
    const remove = page.locator('.resource-actions button:has-text("Delete")').first();
    await remove.focus();
    await mark(page, remove);
    await page.keyboard.press("Enter");
    await page.waitForSelector(".dialog");
    info = await focusInfo(page);
    check("confirmation dialog: receives focus", info.inDialog, JSON.stringify(info));
    check("confirmation dialog: focus is on the safe action (Cancel)", /cancel/i.test(info.label), JSON.stringify(info));
    await page.keyboard.press("Escape");
    await page.waitForSelector(".dialog", { state: "detached" });
    info = await focusInfo(page);
    check("confirmation dialog: Escape closes it and focus returns", info.marker === "yes", JSON.stringify(info));
    const areas = await (await fetch(`${base}/api/v1/areas`)).json();
    check("confirmation dialog: Escape does not delete anything", areas.length === 2, `areas=${areas.length}`);

    // Nested: opening a confirmation from inside the editor replaces it, and Escape
    // still returns focus to the page control that opened the very first dialog.
    await edit.focus();
    await mark(page, edit);
    await page.keyboard.press("Enter");
    await page.waitForSelector(".dialog");
    await page.evaluate(() => window.deleteArea("back"));
    await page.waitForFunction(() => document.querySelector("#dialog-title")?.textContent?.includes("Delete"));
    check("nested confirmation: it replaces the editor with focus inside", (await focusInfo(page)).inDialog);
    await page.keyboard.press("Escape");
    await page.waitForSelector(".dialog", { state: "detached" });
    info = await focusInfo(page);
    check("nested confirmation: Escape returns focus to the control that opened the first dialog", info.marker === "yes", JSON.stringify(info));
    check("nested confirmation: the page is live again", !(await isInert(page, "#sidebar")));

    // Route change while a dialog is open: no stranded modal, no inert page.
    await edit.focus();
    await page.keyboard.press("Enter");
    await page.waitForSelector(".dialog");
    await page.evaluate(() => { location.hash = "#devices"; });
    await page.waitForSelector(".dialog", { state: "detached" });
    check("route change: the open dialog is closed", true);
    check("route change: the page is interactive again", !(await isInert(page, "#sidebar")) && !(await isInert(page, "main")));
    await page.goto(`${base}/#areas`);
    await edit.waitFor();

    // Escape is ignored while a save is in flight.
    await page.route("**/api/v1/areas/*", async route => {
      if (route.request().method() === "PUT") await pause(1500);
      await route.continue();
    });
    await edit.focus();
    await page.keyboard.press("Enter");
    await page.waitForSelector(".dialog");
    await page.keyboard.press("Enter"); // submits the form from the first field
    await pause(200);
    check("pending save: the form reports it is busy", await page.evaluate(() => document.querySelector(".dialog-form")?.getAttribute("aria-busy") === "true"));
    await page.keyboard.press("Escape");
    await pause(200);
    check("pending save: Escape does not close the dialog", (await page.locator(".dialog").count()) === 1);
    await page.waitForSelector(".dialog", { state: "detached", timeout: 8000 });
    check("pending save: the dialog closes once the save completes", true);
    check("dialogs produced no page errors", errors.length === 0, errors.join(" | "));
    await context.close();
  }

  // ---- Delivery viewer and evidence carousel use the same contract
  {
    const { context, page, errors } = await open();
    await page.goto(`${base}/#event/${ids.eventId}`);
    const view = page.locator('button:has-text("View original")').first();
    await view.waitFor();
    await view.focus();
    await mark(page, view);
    await page.keyboard.press("Enter");
    await page.waitForSelector(".delivery-viewer-dialog");
    let info = await focusInfo(page);
    check("delivery viewer: focus moves into the viewer", info.inDialog, JSON.stringify(info));
    let inside = true;
    for (let step = 0; step < 10; step += 1) {
      await page.keyboard.press("Tab");
      inside &&= (await focusInfo(page)).inDialog;
    }
    check("delivery viewer: Tab stays inside the viewer", inside);
    await page.keyboard.press("Escape");
    await page.waitForSelector("#delivery-viewer.hidden", { state: "attached" });
    info = await focusInfo(page);
    check("delivery viewer: Escape closes it and focus returns to the invoker", info.marker === "yes", JSON.stringify(info));

    await page.goto(`${base}/#evidence`);
    const card = page.locator(".evidence-item, .evidence-archive-item").first();
    await card.waitFor();
    await card.focus();
    await mark(page, card);
    await page.keyboard.press("Enter");
    await page.waitForSelector("#evidence-carousel:not(.hidden)");
    info = await focusInfo(page);
    check("carousel: focus moves into the viewer", info.inDialog, JSON.stringify(info));
    inside = true;
    for (let step = 0; step < 8; step += 1) {
      await page.keyboard.press("Tab");
      inside &&= (await focusInfo(page)).inDialog;
    }
    check("carousel: Tab stays inside the viewer", inside);
    check("carousel: the page behind is inert", await isInert(page, "#sidebar"));
    await page.keyboard.press("Escape");
    await page.waitForSelector("#evidence-carousel.hidden", { state: "attached" });
    info = await focusInfo(page);
    check("carousel: Escape closes it and focus returns to the card", info.marker === "yes", JSON.stringify(info));
    check("viewers produced no page errors", errors.length === 0, errors.join(" | "));
    await context.close();
  }

  // ---- Timeline shortcuts do not steal typing, modified keys or a modal
  {
    const { context, page } = await open();
    await page.goto(`${base}/#timeline`);
    await page.waitForSelector("[data-tl-zoom-label]");
    const zoom = () => page.locator("[data-tl-zoom-label]").textContent();
    // The shortcuts listen on the timeline view, so focus has to be inside it; the
    // player stage is the element designed to hold it.
    const focusStage = () => page.evaluate(() => document.querySelector(".tl-player-video")?.focus());
    await focusStage();
    const start = await zoom();
    await page.keyboard.press("=");
    await pause(150);
    const zoomed = await zoom();
    check("shortcut: '=' zooms the timeline", zoomed !== start, `${start} -> ${zoomed}`);
    await page.keyboard.press("-");
    await pause(150);
    check("shortcut: '-' zooms back out", (await zoom()) === start);

    await page.keyboard.press("Control+=");
    await pause(150);
    check("shortcut: Ctrl+= is left to the browser", (await zoom()) === start);
    await page.keyboard.press("Meta+=");
    await pause(150);
    check("shortcut: Cmd+= is left to the browser", (await zoom()) === start);

    const date = page.locator("[data-tl-date]");
    await date.focus();
    await date.press("=");
    await pause(150);
    check("shortcut: typing in the date field is not a shortcut", (await zoom()) === start);

    // The control bar only shows once a recording is loaded, and the seed has none, so focus
    // retention across its re-renders is covered by tests/ui/player-controls.test.mjs instead.
    const control = name => page.locator(`[data-ctl="${name}"]`);
    check("player controls: fullscreen is a toggle that reports its state", (await control("fullscreen").getAttribute("aria-pressed")) === "false");
    check("status messages: the toast area is a polite live region from page load",
      (await page.locator('#toast-host[role="status"][aria-live="polite"]').count()) === 1);

    await focusStage();
    await page.evaluate(() => window.addArea());
    await page.waitForSelector(".dialog");
    await page.keyboard.press("=");
    await pause(150);
    check("shortcut: nothing fires under an open modal", (await zoom()) === start);
    await context.close();
  }

  // ---- Mobile navigation sheet
  {
    const { context, page, errors } = await open({ viewport: { width: 375, height: 667 } });
    await page.goto(`${base}/#areas`);
    const toggle = page.locator("#sidebar-toggle");
    await toggle.waitFor();
    check("mobile menu: the toggle reports collapsed", (await toggle.getAttribute("aria-expanded")) === "false");
    check("mobile menu: the closed sheet is inert", await isInert(page, "#sidebar"));
    await toggle.focus();
    let reachedSidebar = false;
    for (let step = 0; step < 8; step += 1) {
      await page.keyboard.press("Tab");
      reachedSidebar ||= (await focusInfo(page)).inSidebar;
    }
    check("mobile menu: the closed sheet's links are not in the Tab order", !reachedSidebar);

    await toggle.focus();
    await page.keyboard.press("Enter");
    await page.waitForSelector("#sidebar.open");
    check("mobile menu: the toggle reports expanded", (await toggle.getAttribute("aria-expanded")) === "true");
    let info = await focusInfo(page);
    check("mobile menu: focus moves into the navigation", info.inSidebar, JSON.stringify(info));
    let inside = true;
    for (let step = 0; step < 14; step += 1) {
      await page.keyboard.press("Tab");
      inside &&= (await focusInfo(page)).inSidebar;
    }
    check("mobile menu: Tab cycles inside the sheet", inside);
    await page.keyboard.press("Escape");
    await page.waitForFunction(() => !document.querySelector("#sidebar").classList.contains("open"));
    info = await page.evaluate(() => document.activeElement?.id);
    check("mobile menu: Escape closes it and focus returns to the toggle", info === "sidebar-toggle", String(info));
    check("mobile menu: the label follows the state", (await toggle.getAttribute("aria-label")) === "Open navigation");

    await toggle.focus();
    await page.keyboard.press("Enter");
    await page.waitForSelector("#sidebar.open");
    await page.mouse.click(360, 400);
    await page.waitForFunction(() => !document.querySelector("#sidebar").classList.contains("open"));
    check("mobile menu: tapping the overlay closes it", true);
    await toggle.focus();
    await page.keyboard.press("Enter");
    await page.waitForSelector("#sidebar.open");
    await page.locator('#sidebar nav a[href="#devices"]').focus();
    await page.keyboard.press("Enter");
    await page.waitForFunction(() => !document.querySelector("#sidebar").classList.contains("open"));
    check("mobile menu: following a link closes the sheet and keeps the page interactive",
      (await toggle.getAttribute("aria-expanded")) === "false" && !(await isInert(page, "main")));
    check("mobile menu produced no page errors", errors.length === 0, errors.join(" | "));
    await context.close();
  }

  // ---- Narrow viewports and zoom: a dialog stays usable
  for (const [label, viewport] of [["320 px wide (400% zoom)", { width: 320, height: 480 }], ["640 px wide at 2x (200% zoom)", { width: 640, height: 400, deviceScaleFactor: 2 }]]) {
    const { context, page } = await open({ viewport: { width: viewport.width, height: viewport.height }, deviceScaleFactor: viewport.deviceScaleFactor ?? 1 });
    await page.goto(`${base}/#areas`);
    await page.waitForSelector("main");
    await page.evaluate(() => window.addArea());
    await page.waitForSelector(".dialog");
    const fit = await page.evaluate(() => {
      const dialog = document.querySelector(".dialog").getBoundingClientRect();
      return { overflowX: document.documentElement.scrollWidth - window.innerWidth, left: dialog.left, right: dialog.right, width: window.innerWidth };
    });
    check(`${label}: no horizontal page scroll`, fit.overflowX <= 1, JSON.stringify(fit));
    check(`${label}: the dialog fits the viewport width`, fit.left >= -1 && fit.right <= fit.width + 1, JSON.stringify(fit));
    const submit = page.locator('.dialog-footer button[type="submit"]');
    await submit.scrollIntoViewIfNeeded();
    const box = await submit.boundingBox();
    check(`${label}: the primary action is reachable`, Boolean(box) && box.x >= -1 && box.x + box.width <= viewport.width + 1, JSON.stringify(box));
    await page.keyboard.press("Escape");
    await context.close();
  }

  // ---- Reduced motion
  {
    const { context, page } = await open({ viewport: { width: 375, height: 667 }, reducedMotion: "reduce" });
    await page.goto(`${base}/#areas`);
    await page.waitForSelector("main");
    const duration = await page.evaluate(() => getComputedStyle(document.querySelector("aside")).transitionDuration);
    const seconds = Number.parseFloat(duration);
    check("reduced motion: the sheet does not animate", seconds <= 0.001, duration);
    await context.close();
    const normal = await open({ viewport: { width: 375, height: 667 } });
    await normal.page.goto(`${base}/#areas`);
    await normal.page.waitForSelector("main");
    const regular = await normal.page.evaluate(() => getComputedStyle(document.querySelector("aside")).transitionDuration);
    check("reduced motion: the sheet animates when motion is allowed", Number.parseFloat(regular) > 0.05, regular);
    await normal.context.close();
  }
} catch (error) {
  // A journey that cannot even run is a failure, and the results so far still matter.
  check("every journey ran to completion", false, String(error?.message ?? error).split("\n")[0]);
} finally {
  await browser.close();
  await app.cleanup();
}

console.log(results.join("\n"));
console.log(failed ? `\n${failed} CHECK(S) FAILED` : "\nALL CHECKS PASSED");
process.exit(failed ? 1 : 0);
