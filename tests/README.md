# Tests

Standard library `unittest` plus python-evdev; no root, stick, display or network needed.

```bash
python3 -B -m unittest discover -s tests          # all (about a second)
python3 -B -m unittest discover -s tests -p 'test_hotplug.py' -v
```

`-B` keeps `__pycache__` out of the source tree (`tests/support.py` also sets that).

| File | Covers |
|---|---|
| `test_common.py` | config file, selectors, mapping schema; a fuzz test that any JSON gives a clean profile or a `ValueError` |
| `test_mapper.py` | `Mapper` / `PhysState`: buttons, hats 1-4, cross-mapping, two-stage triggers, axes, deadzone, held Slider, HID report sizes and descriptors, the simulated non-VKB models |
| `test_daemon.py` | `Daemon` with simulated sticks: attaching, modes, swapping, malformed control commands, uhid failures and retries, read errors, the mapping file, the real control socket and `run()` loop |
| `test_hotplug.py` | unplug/replug, a USB hub reset, suspend/resume (both ways it can look), sticks with the same VID:PID, non-VKB sticks through the whole daemon |
| `test_hider.py` | the udev hiding rule, mode record/restore, crash cleanup, `HiderWorker` (udevadm off the event loop) |
| `test_mapper_server.py` | HOTAS Mapper's server: token and Host guards, mapping and layout round trips, validator fuzzing |

`tests/support.py` loads the hyphenated scripts and reuses `dev/fake-daemon.py`'s fakes. Its
`Stick` can be unplugged the way the kernel does it (the fd hangs up) and replugged as a new
device. `Daemon.step(max_timeout=0)` runs one round of the event loop.

What only real hardware can check (root, uhid, udev, the USB stack) is below.

## Suspend and resume (real hardware)

The daemon handles a resume either way it can look: sticks that stay (USB persist) or sticks that
are re-enumerated like a replug. Both are simulated in `test_hotplug.py`. To check a real machine:

1. Start a game that reads the sticks (or `evtest` on the virtual T.16000M), then suspend:
   `systemctl suspend`.
2. Wake it, move the sticks and press a button. Input should work in the game without restarting it.
3. `journalctl -u vkb-hotas -b --since "-5 min"`: either nothing (the sticks stayed), or a
   `disconnected` line per stick followed by an `-> Thrustmaster ...` line (re-attached). No
   `error in ...` lines.
4. `vkb-mapper --status` shows both sticks attached; `tools/vkb-check.py` passes, in particular no
   real stick visible to the session.

## A stick that isn't a VKB (real hardware)

Simulated layouts (`--model extreme3d|multihat`) are tested; real ones never have been. With the
stick plugged in:

1. `sudo ./install.sh --list`, then `sudo ./install.sh --device VID:PID`.
2. HOTAS Mapper's live view: every axis, hat and button moves when you move it, and button numbers
   match the order your stick's own software uses.
3. The default profile put the throttle on the T.16000M Slider (`ABS_Z` or `ABS_THROTTLE`) and the
   twist on Rz (`ABS_RZ` or `ABS_RUDDER`).
4. `tools/vkb-check.py` passes, and a game sees only the T.16000M.
