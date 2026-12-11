---
name: test-mapper-ui
description: Test HOTAS Mapper (mapper/vkb-mapper.py and mapper/vkb-mapper.html) end to end without root, a real stick or the user's data, using dev/fake-daemon.py plus an isolated mapper instance driven in the browser pane. Use this whenever you change the mapper page or server (stick map, pins, 5-way hats, zoom, button names, assign/learn, profiles, layout format), when the user reports a mapper bug you need to reproduce, or before telling the user a mapper feature works.
---

# Test HOTAS Mapper against a simulated stick

`dev/fake-daemon.py` runs the daemon's real `Daemon` event loop with two simulated Omni Throttles
(stick 0 = right `231d:3200`, stick 1 = left `231d:3201`). It has no uhid, grab or udev, so it needs
no root; device selection and exposing persist to the test dir's `config`.
`scripts/test_stack.sh` pairs it with a mapper instance that has its own socket, mapping file and
port, and `XDG_CONFIG_HOME=$XDG_RUNTIME_DIR/vkb-hotas-dev/xdg`, so tests can't touch
`~/.config/vkb-hotas`, the user's tray autostart entry or their running mapper. To test the tray
itself, start `mapper/vkb-tray.py` with the same `VKB_HOTAS_CTL` and `XDG_CONFIG_HOME`.

## Start, drive, stop

```bash
S=.claude/skills/test-mapper-ui/scripts/test_stack.sh
$S start [--button-count 32] [--layout ~/.config/vkb-hotas/layout.json] [--sweep] [--throttle 231d:3201] [--twin]
        [--model extreme3d|multihat] [--fresh]
$S press 17          # simulated press (held 0.6 s) on the stick role's stick; also hat:up|down|left|right
$S press 17 1        # ... on simulated stick 1 (the left one): cross-mapping, throttle role
$S unplug 1 / plug 1 # unplug / replug a simulated stick
$S url               # reprint the URL
$S stop              # always, when done
VKB_HOTAS_CTL=$XDG_RUNTIME_DIR/vkb-hotas-dev/ctl.sock mapper/vkb-mapper.py --expose throttle   # CLI against the fake
```

- **Run these outside Claude Code's Bash sandbox** (`dangerouslyDisableSandbox: true`): it blocks
  unix sockets and `$XDG_RUNTIME_DIR`.

- **`--layout`** copies a file into the test dir. Use a copy of the user's real layout to test
  on realistic data; the original is never touched.
- **`--model`** replaces simulated stick 0 (the stick role's) with a non-VKB layout: `extreme3d`
  (Logitech Extreme 3D Pro, `046d:c215`: throttle on `ABS_THROTTLE`, 12 buttons, one hat) or
  `multihat` (made-up `1209:0001`: four hats `hat:`/`hat2:`…`hat4:`, `ABS_RUDDER` twist, 24
  buttons). Press its extra hats with `$S press hat3:up`. Use them to check that nothing assumes
  a VKB. **`--fresh`** starts without a mapping file, to see the first-run defaults fitted to
  the stick (Slider ← `ABS_THROTTLE` on the Extreme 3D).
- **`--button-count`** (default 32) seeds the test dir's `mapping.json` with the built-in profile
  at that T.16000M button count, unless `--mapping` gives one.
- **`--sweep`** makes the axes move continuously. Leave it off (the default) for stable
  screenshots, and for axis "Learn", which would otherwise grab whichever axis moves first.
- **`start` refuses** to continue if the mapper handed over to another instance instead of
  starting an isolated one.

## Browser pane

- **Port:** the pane is allowed to open `127.0.0.1:8765`; other ports were refused. If the pane is
  closed, reopen it with `preview_start` and the URL.
- **Viewport:** use `resize_window` 1600×1000 for the two-column layout, and reset it to
  `desktop` when finished.
- **Screenshots:** they come back at half scale. Take one before any coordinate click, and
  convert page CSS pixels to the screenshot frame (divide by 2).
- **Don't scroll with `scrollIntoView` or `scrollTo` before a screenshot:** it produced blank or
  shifted captures. Scroll with the real wheel (`computer` scroll) instead.
- **A script that reloads the page loses its return value.** Reload in one call and inspect in
  the next.
- **Console errors from earlier sessions** ("ERR_CONNECTION_REFUSED" from old EventSources)
  aren't from your change. Judge by a fresh load.

## Driving the page

The page's globals are reachable from `javascript_tool`. That's faster and more reliable than
clicking for setup:
- **State:** `role` (current tab), `mapping`, `prof()` (that role's section), `profR(r)`,
  `layoutAll` / `layout` (that role's section), `hello`, `live`, `curView()`, `picKey(v)`,
  `curPins()`, `readOnly`.
- **Actions:** `setRole(r)`, `assign(kind, key, src, add)` (src may be `"throttle:7"`),
  `renderMap()`, `saveLayout(true)`, `renderDevices()`.
- **Dialogs:** answer them by setting `#mInput` and clicking `#mOk` or `#mCancel`.
- **Placement and drags:** use a real mouse click at least once, to prove the coordinate math.
  Synthetic `MouseEvent('click', {clientX, clientY})` on `#canvas` is fine after that.

**Check results on disk too.** Read `$XDG_RUNTIME_DIR/vkb-hotas-dev/layout.json` or
`mapping.json`, because the page's in-memory state can disagree with what was saved. A real bug
(edits silently lost after an autosave) was only visible this way.

**Live output:** connect to `$XDG_RUNTIME_DIR/vkb-hotas-dev/ctl.sock` and read `state` lines. For
example, press a button and check `out.b` has the mapped bit set, or send
`{"cmd":"pulse","button":N}` after reading the `hello` line.

## What to cover (pick what your change touches)

- **Roles and devices:** both tabs render; Devices selects, swaps and clears the throttle (check
  `DIR/config`); unplug/replug updates the tab and banner; the "Games see" switch (panel and Devices) and `--expose`
  flip the VIRTUAL/REAL tab badge and banner, and persist to `DIR/config`; switching tabs repaints live values.
- **Game defaults:** GAME lines on cards/axes for the selected set; Manage ▸ New from my notes /
  New empty / Copy to my sets / Edit on the cards / Export / Import / Delete (check
  `DIR/game-defaults/` on disk; Export is easiest to verify by intercepting `URL.createObjectURL`,
  Import by setting `#refFile.files` from a `DataTransfer`).
- **Mapping:** Assign (and Shift+Assign) moves a source off other slots *on both devices*; a press
  on the other stick saves a prefixed source (`throttle:7`) and shows a `THR`/`STK` chip tag;
  cross axes in the dropdown; labels persist; Test pulses light the right device's output.
- **Xbox mode:** the third tab shows "no stick set to Xbox" / OFF; its Games see switches (one per
  stick) and the stick tabs' three-way switch set the mode (badge XBOX, `DIR/config` gets
  `VKB_HOTAS_XBOX`), and the tab turns ACTIVE; cards are A…RS, LT/RT (full); LT/RT rows have a
  Back/Front half select and their bars fill from 0; Assign on an Xbox card leaves the T.16000M
  slot alone; the Xbox tab's source name opens a picker (configured sticks, ● on feeders, unused
  sticks "becomes the throttle stick"): picking the T.16000M's stick shows "Switch to Xbox mode?"
  (Cancel changes nothing), picking a feeder offers "Back to …", picking an unused stick attaches
  it straight to the pad (the daemon log shows no TWCS Throttle line in between); Devices has an
  "Xbox controller" section with the same choices as checkboxes (the confirm dialog opens on top); `state.xbox.out.b` follows `fake_press` on a stick in xbox mode only, and
  `{"cmd":"pulse","role":"xbox","button":"START"}` lights bit 7. CLI: `VKB_HOTAS_CTL=…
  mapper/vkb-mapper.py --xbox throttle / --hide all / --status`.
- **One throttle:** selecting a throttle stick (Devices or `selectDevice('throttle', '231d:3201', …)`)
  adds "CENTRED · throttle stick set" to the T.16000M SLIDER row and `live.roles.stick.out.a.SLIDER`
  goes to 127; the row's "With a throttle stick" dropdown switches to idle end (0, top with Invert,
  note "AT IDLE END") or keep live (no note, follows the lever) and saves `slider_with_throttle`;
  the dropdown only shows while the SLIDER source is the stick's own axis; a SLIDER sourced from
  `THR Z` or none is left alone; clearing the throttle removes the note and the lever drives SLIDER
  again. With `--throttle 231d:3201` and both sticks
  set to Xbox, the Xbox tab's LT/RT rows say "NOW FROM THR Z" (not with only the stick in Xbox);
  `hello.xbox.lever` is `{from: "stick:ABS_Z", to: "throttle:ABS_Z"}`.
- **Own window** (opens a real window on the user's desktop; run outside the Bash sandbox, against
  the fake daemon): `VKB_HOTAS_CTL=$DIR/ctl.sock mapper/vkb-mapper.py --mapping $SCRATCH/mapping.json &`
  logs "window: page loaded"; a second identical launch logs "already open … brought its window to
  the front" and exits 0; `--no-browser` meanwhile reuses the window's URL; SIGTERM to the app's
  own pid (not a `timeout` wrapper) exits 0 and removes `$XDG_RUNTIME_DIR/vkb-mapper/url-<key>`;
  `env -u WAYLAND_DISPLAY -u DISPLAY …` falls back to the browser. Export/Photo/Import dialogs need a
  person to click.
- **Built-in photos:** start the stack with `--layout` pointing at a copy of a layout that has
  5-way hats (e.g. the user's, copied read-only) so hat seeding can match. The drawing dropdown
  has "… Omni Throttle R (photos)" and "… L (photos)" groups; picking R "Front" shows the WebP
  (`/api/picture/vkb-otr-front`), toasts "Placed 11 pins…", and `layout.pins["draw:vkb-otr-front"]`
  has 3, 23-29, `hat` and `c:<id>` for the hats whose dirs are 11-15 and 6-10; picking it again
  places nothing new; L photos place none. Zoom in (`zstate()`, `applyZoom()`) to check each pin
  sits on its control. `GET /api/layout` keeps the view's `schematic` and the `draw:vkb-*` pins.
  A fresh stack (no `--layout`; the fake sticks are "VKBsim Gladiator EVO OT R/L", 3200/3201)
  starts both tabs on the four photos of their hand (Front / Trigger side / Thumb side / Logo
  side) with the default pins but no hat pins.
- **Tray** (puts an icon in the user's tray; outside the Bash sandbox, against the fake daemon):
  `VKB_HOTAS_CTL=$DIR/ctl.sock mapper/vkb-mapper.py --tray &` (execs `vkb-tray.py`), then find `…/NotificationItem/vkb_hotas_tray`
  in `gdbus call --session --dest org.kde.StatusNotifierWatcher --object-path /StatusNotifierWatcher
  --method org.freedesktop.DBus.Properties.Get org.kde.StatusNotifierWatcher RegisteredStatusNotifierItems`.
  Read its menu with `com.canonical.dbusmenu.GetLayout (0, -1, [])` on `<item>/Menu` (radio items
  carry `toggle-state`), click with `com.canonical.dbusmenu.Event <id> clicked '<0>' 0`. Check: the
  ticked modes match the daemon; clicking "Real stick" writes `VKB_HOTAS_EXPOSE` to `DIR/config`
  and the item's `Status` becomes `NeedsAttention`; a `vkb-mapper --xbox throttle` from the CLI
  shows up in the menu; stopping the fake daemon disables the items and says so; a second copy
  prints "already running"; `--autostart` with a socket you can't open exits 0; a `quiet` client
  gets no `state` lines after its first.
- **Looks in the window:** WebKitGTK renders some controls differently from the browser pane (it
  once drew every dropdown white). After visual changes, load the test URL in a small GTK4 +
  WebKit 6.0 window and save `view.get_snapshot(WebKit.SnapshotRegion.VISIBLE, …)` as a PNG
  (`get_snapshot_finish(res).save_to_png(path)`), then look at it.
- **Two-stage triggers:** + Two-stage trigger adds a row (saved as the section's `stages` in
  `DIR/mapping.json`); a duplicate stage 1 or equal buttons shows a warning and the save fails
  cleanly; Remove and the Delay box persist across reload. Behaviour: open the socket, read
  `state` lines, send `fake_press` 1 then 2 within the hold time; `raw.b` should go `[1]`,
  `[1,2]`, `[2]` while `out.b` goes `1`, `2`, `2` (stage 1 dropped while stage 2 is held).
  Assign with a trigger set up: `press 1`, then `press 2` within the hold assigns BTN 2; `press 1`
  alone assigns BTN 1 only after the release (the learn hint names both stages meanwhile). For
  exact steps, call `detectLearn` in the page with fabricated `{roles:{stick:{raw:{b:[…],h:[0,0],a:{}}}}}`.
- **Stick map:**
  - pins land where clicked (also when zoomed);
  - each picture shows only its own pins;
  - switching a view's drawing and back restores its pins;
  - drag and × work;
  - hats: wizard, reject already-used buttons, "No center push", place the same hat on a second
    drawing, × only removes it from one drawing, delete-setup prompt.
- **Names and badges:** names follow a button when it's remapped; profiles share them; hat badges
  show on chips.
- **Robustness:**
  - reload persistence;
  - a version mismatch makes the page read-only with the restart message: copy an older
    `mapper/vkb-mapper.py` (`git show <rev>:...`) plus its `vkb_common.py` into a temp dir with
    the *new* page, start it on 8765, and confirm `mapping.json` is untouched after edits;
  - a layout older than format 7 is backed up (`layout.json.bak-v<N>`) before anything is saved;
  - the server rejects bad input (curl the API with the token).

## Cleanup

Run `$S stop`. It kills only processes carrying the private test directory, and deletes the test
data and `__pycache__`. Never use `pkill -f` here: it can match your own shell.
