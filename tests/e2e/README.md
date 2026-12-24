# Real-browser keyboard tests

`keyboard.e2e.mjs` drives the application in Chromium with keyboard events only and
asserts where focus goes. It covers EPI-18: dialogs, camera keys, the evidence
carousel, the delivery viewer, timeline shortcut scope, the mobile navigation sheet,
narrow viewports and zoom, and reduced motion.

It is **optional and not part of CI**. It needs a browser, so it is run by hand.

## Run it

```bash
# once: Playwright and a Chromium, anywhere you like
mkdir -p ~/.local/share/episode-e2e && cd ~/.local/share/episode-e2e
npm init -y && npm install playwright && npx playwright install chromium

# from the repository root
EPISODE_E2E_PLAYWRIGHT=~/.local/share/episode-e2e node tests/e2e/keyboard.e2e.mjs
```

The script starts the application itself, on a free port, with a throwaway data
directory, seeds it through the API (plus one snapshot Evidence record), and removes
everything afterwards. It never touches a real installation. It exits non-zero when a
check fails.

| Variable | Meaning |
| --- | --- |
| `EPISODE_E2E_PLAYWRIGHT` | Directory containing `node_modules/playwright` (default: normal resolution). |
| `EPISODE_E2E_CHROMIUM` | Path to a Chromium executable, when Playwright's own download is not available. |
| `EPISODE_E2E_PYTHON` | Python used to start the application (default: `uv run python`). |

## What the automated checks cover

- Camera ArrowUp/ArrowDown/Home/End from every position (the ArrowUp-from-second-camera jump).
- Editor and confirmation dialogs: focus moves in (Cancel for a destructive confirmation),
  Tab and Shift+Tab stay inside, the page behind is inert, Escape closes, focus returns to
  the invoker, Escape does nothing while a save is in flight.
- Delivery viewer and evidence carousel under the same contract.
- Timeline shortcuts do not fire for Ctrl/Cmd combinations, while typing, or under a modal.
- Mobile navigation: `aria-expanded`, a closed sheet out of the Tab order, focus in and out,
  Escape and overlay close.
- Reflow at 320 CSS px (400% zoom) and 640 CSS px at 2x (200% zoom): no horizontal scroll,
  the dialog fits, the primary action is reachable.
- `prefers-reduced-motion: reduce` removes the sheet transition.
- Nested confirmations (a confirmation replacing the editor keeps the original invoker), a route
  change while a dialog is open, and a save that is slow.
- The toast area is a live region from page load, and fullscreen is a toggle with `aria-pressed`.

Not in the browser run: keyboard focus across the playback control bar's re-renders. The bar only
appears once a recording is loaded and the seed has none (Chromium's headless build also lacks
H.264). It is covered by `tests/ui/player-controls.test.mjs` through the real `mountPlayer`.

## What still needs a manual review

These cannot be judged from DOM state and need a person with a screen reader
(NVDA or JAWS on Windows, VoiceOver on macOS and iOS, Orca on Linux). None of it has
been done yet.

- The dialog title and description are announced when a dialog opens, and the form error
  (`role="alert"`) is announced when a save fails.
- The toast status messages are announced while a modal is open (they are exempt from the
  inert background) and not announced twice.
- The camera list, the playback toolbar (play, mute and fullscreen state) and the timeline
  axis read sensibly, and `aria-pressed` on fullscreen is spoken.
- The mobile menu announces expanded and collapsed, and its links are reachable by swiping.
- Real browser zoom (not emulated), high-contrast mode and Safari and Firefox behaviour.
- Whether an operator can tell a slow save from a hung one while Escape is ignored.

## Findings so far

- Camera ArrowUp from the second camera jumped to the last camera (`index - 1 || last`).
- Dialogs had no Escape handling, no focus containment or restoration, and no initial focus
  for confirmation-only dialogs.
- The timeline shortcuts took Ctrl/Cmd combinations such as browser find and zoom.
- Opening the evidence carousel with Enter closed it again immediately: the card's key
  handler moved focus into the viewer without cancelling the key, so the same Enter pressed
  its Close button. Enter on a detection tile also activated it twice.
- The control bar lost keyboard focus on every state change.
- The timeline shortcuts only respond while focus is inside the timeline view. That is how
  the page was built and is unchanged; a keyboard user has to Tab into the player stage first.
