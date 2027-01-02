import { api, apiRequest } from "./api.js";
import { closeDialog, openDialog } from "./dialogs.js";
import { escHtml } from "./dom.js";
import { fmtBytes, fmtShort, plural } from "./format.js";

const STALE_AFTER_MS = 5 * 60 * 1000;
const REFRESHED = "This count was refreshed. Review it and confirm again.";
const PREVIEW_FAILED = "The preview could not be loaded.";
// A save refused with 409 means the stored policy no longer matches the previewed one.
const POLICY_CHANGED = "The retention policy changed after this preview. Review the new preview before confirming.";
const CONFLICT = 409;

/** Policy notices shared by System → Storage and the confirmation dialog. */
export function renderRetentionNotices(policy) {
  const warnings = policy.warnings || [];
  return [
    policy.policy_state === "unconfirmed"
      ? '<div class="field-span notice notice-warning"><strong>Retention policy not yet confirmed</strong><span>The 30-day default is already active and removes eligible material; confirm it or choose another period.</span></div>'
      : "",
    policy.policy_state === "disabled"
      ? '<div class="field-span notice notice-danger"><strong>Automatic deletion is disabled</strong><span>Managed visual Evidence will remain until manually removed.</span></div>'
      : "",
    warnings.includes("policy_unreadable")
      ? '<div class="field-span notice notice-warning"><span>The stored retention policy could not be read. The 30-day default is in effect. Review and confirm the policy.</span></div>'
      : "",
  ].join("");
}

// API values are rendered as numbers or fixed text; anything else is never echoed.
const num = value => (Number.isFinite(Number(value)) ? Number(value) : 0);

function policyLabel(enabled, days, unconfirmed = false) {
  const label = enabled ? `${num(days)} days` : "Automatic deletion disabled";
  return unconfirmed ? `${label} (not yet confirmed)` : label;
}

function consequenceText(preview) {
  switch (preview.consequence) {
    case "deletes_more":
      return "Shortening the period makes more material eligible for permanent deletion.";
    case "starts_deletion":
      return `Enabling retention makes material older than ${num(preview.proposed.retention_days)} days eligible for permanent deletion.`;
    case "deletes_less":
      return "Lengthening the period makes no new material eligible; material already deleted is not restored.";
    case "stops_deletion":
      return "Automatic deletion stops. Visual Evidence will accumulate and use storage until removed manually.";
    default:
      return "The period is unchanged.";
  }
}

const sum = (first, second, key) => num(first?.[key]) + num(second?.[key]);

// "a", "a and b", "a, b and c".
const joinList = parts => (parts.length > 1 ? `${parts.slice(0, -1).join(", ")} and ${parts.at(-1)}` : parts[0]);

function impactText(preview) {
  if (preview.result_state === "unavailable") {
    return "The impact could not be calculated in time. You can still confirm, but the amount is unknown.";
  }
  const { already_eligible: already, newly_eligible: newly } = preview;
  if (!already || !newly) return "";
  const alreadyCount = num(already.items) + num(already.pictures);
  const newlyCount = num(newly.items) + num(newly.pictures);
  const total = alreadyCount + newlyCount;
  const counted = `Counted at ${escHtml(fmtShort(preview.computed_at))}.`;
  if (total === 0) return `Confirming deletes nothing right now. ${counted}`;

  const partial = preview.result_state === "partial";
  const bytes = fmtBytes(
    sum(already, newly, "known_bytes") + sum(already, newly, "picture_bytes"),
  );
  let text = `Confirming deletes ${partial ? "at least" : "about"} ${plural(total, "item")} (${escHtml(bytes)} or more): ${alreadyCount} already eligible and waiting for cleanup, ${newlyCount} newly eligible.`;
  const unassigned = sum(already, newly, "unassigned_items");
  const incomplete = sum(already, newly, "incomplete_recordings");
  const pictures = sum(already, newly, "pictures");
  const included = [
    unassigned && `${unassigned} without an Episode`,
    incomplete && plural(incomplete, "incomplete recording"),
    pictures && plural(pictures, "event picture"),
  ].filter(Boolean);
  if (included.length) text += ` Includes ${joinList(included)}.`;
  const unknown = sum(already, newly, "unknown_size_items") + sum(already, newly, "mismatched_bundle_items");
  const shared = sum(already, newly, "shared_file_items");
  if (unknown || shared) {
    const excluded = [
      unknown && `${plural(unknown, "item")} ${unknown === 1 ? "has" : "have"} no recorded size`,
      shared && `${plural(shared, "item")} ${shared === 1 ? "shares" : "share"} files that are removed only when every reference expires`,
      "time-lapse files are not counted",
    ].filter(Boolean);
    text += ` ${excluded.join("; ")}.`;
  }
  if (partial) text += " This is a partial count; the archive was too large to count fully.";
  return `${text} ${counted}`;
}

function statusText(preview) {
  const next = preview.proposed.enabled
    ? `Next cleanup: ${preview.next_cleanup_at ? escHtml(fmtShort(preview.next_cleanup_at)) : "unknown"}.`
    : "Nothing is deleted automatically while retention is disabled.";
  const run = preview.last_run;
  const last = run
    ? `Last cleanup: ${escHtml(fmtShort(run.finished_at))} — ${num(run.expired)} removed, ${num(run.skipped)} skipped, ${num(run.failed)} failed.`
    : "No cleanup has run yet.";
  return `${next} ${last}`;
}

/** The preview block for one API preview response; every API value is escaped. */
export function renderRetentionPreview(preview) {
  const current = preview.current;
  const proposed = preview.proposed;
  const paragraphs = [
    `Current: ${escHtml(policyLabel(current.enabled, current.retention_days, current.policy_state === "unconfirmed"))}. Proposed: ${escHtml(policyLabel(proposed.enabled, proposed.retention_days))}.`,
    escHtml(consequenceText(preview)),
  ];
  if (preview.deletes_on_confirm) paragraphs.push(impactText(preview));
  if (preview.newly_eligible) {
    const protectedItems = num(preview.newly_eligible.protected_items);
    const more = preview.newly_eligible.protected_partial === true ? "+" : "";
    paragraphs.push(
      `Items in Episodes that are still open are protected (${protectedItems}${more} now) and are rechecked when cleanup runs.`,
    );
  }
  paragraphs.push("Deleted items leave a record of their expiry.");
  if (preview.deletes_on_confirm) paragraphs.push("Deletion starts as soon as you confirm.");
  paragraphs.push(statusText(preview));
  return `${renderRetentionNotices({ ...current, warnings: preview.warnings })}<div class="retention-preview">${paragraphs
    .filter(Boolean)
    .map(text => `<p>${text}</p>`)
    .join("")}</div>`;
}

const previewPath = (enabled, retentionDays) =>
  `/settings/retention/preview?enabled=${enabled ? "true" : "false"}&retention_days=${encodeURIComponent(retentionDays)}`;

/**
 * Confirm a retention change against a read-only impact preview.
 *
 * The preview grants no authority: saving an enabled policy sends its fingerprint, the API
 * refuses a missing or outdated one, and cleanup still rechecks every item when it runs.
 */
export function openRetentionConfirm({
  enabled,
  retentionDays,
  existingMessage,
  title,
  confirmLabel,
  onSaved,
  now = Date.now,
}) {
  const intro = `<p class="dialog-message">${escHtml(existingMessage)}</p>`;
  let preview = null;
  // When this browser received the preview. Staleness is measured on one clock (ours), so a
  // browser clock that disagrees with the server's cannot make a fresh count look stale.
  let loadedAt = 0;
  let failed = false;
  let notice = "";
  let token = 0;

  const overlay = openDialog({
    title,
    content: `${intro}<div class="retention-preview-state" aria-live="polite"><p>Calculating the impact…</p></div>`,
    submitLabel: confirmLabel,
    danger: true,
    onSubmit: async () => {
      if (enabled && (failed || !preview)) throw new Error(PREVIEW_FAILED);
      if (enabled && now() - loadedAt > STALE_AFTER_MS) {
        notice = REFRESHED;
        await load();
        submit.disabled = failed && enabled;
        return;
      }
      try {
        await apiRequest("/settings/retention", {
          method: "PUT",
          body: {
            enabled,
            retention_days: retentionDays,
            ...(enabled ? { preview_fingerprint: preview.fingerprint } : {}),
          },
        });
      } catch (error) {
        if (error.status !== CONFLICT) throw error;
        notice = POLICY_CHANGED;
        await load();
        submit.disabled = failed && enabled;
        return;
      }
      closeDialog();
      await onSaved();
    },
  });
  const body = overlay.querySelector(".dialog-body");
  const submit = overlay.querySelector('[type="submit"]');
  submit.disabled = true;
  body.addEventListener("click", event => {
    if (event.target.closest?.("[data-retention-retry]")) load();
  });

  function show(html) {
    const message = notice ? `<p class="notice notice-warning">${escHtml(notice)}</p>` : "";
    body.innerHTML = `${intro}${message}${html}`;
  }

  async function load() {
    const current = ++token;
    show('<div class="retention-preview-state" aria-live="polite"><p>Calculating the impact…</p></div>');
    submit.disabled = true;
    let result = null;
    try {
      result = await api(previewPath(enabled, retentionDays));
      if (!result || typeof result.fingerprint !== "string") result = null;
    } catch {
      result = null;
    }
    if (current !== token) return;
    failed = result === null;
    preview = result;
    loadedAt = now();
    if (failed) {
      show(
        `<div class="retention-preview-state"><p class="notice notice-warning">${PREVIEW_FAILED}</p><button type="button" class="button button-ghost" data-retention-retry>Retry</button></div>`,
      );
    } else {
      show(renderRetentionPreview(result));
    }
    notice = "";
    submit.disabled = failed && enabled;
  }

  return load();
}
