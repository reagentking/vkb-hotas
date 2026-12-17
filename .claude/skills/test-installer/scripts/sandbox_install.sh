#!/bin/bash
# Run install.sh (then uninstall.sh) without root, against a throwaway root directory.
# System paths are redirected into the sandbox and systemctl/udevadm/modprobe are stubbed,
# so nothing on the real system is touched. Verifies every installed file against its source.
#
#   sandbox_install.sh [--keep] [install.sh args...]
#       default args: --device 231d:3200 --throttle 231d:3201@usb-0000:00:14.0-2 --user $USER
#   SANDBOX_CONFIG=FILE sandbox_install.sh ...   start from an existing /etc/default/vkb-hotas (an upgrade)
#   SANDBOX_SCENARIO=fresh|upgrade|disabled      fresh install (default); upgrade from the pre-2026-12 layout
#       (static unit + udev rule in /etc, system-wide tray autostart); or a reinstall over a disabled service
# The desktop user's home is $R/home (getent and runuser are stubbed), never the real one.
set -u
here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../../../.." && pwd)
keep=0; [[ ${1:-} == --keep ]] && { keep=1; shift; }
scenario=${SANDBOX_SCENARIO:-fresh}
args=("$@"); [[ ${#args[@]} -eq 0 ]] && args=(--device 231d:3200 --throttle 231d:3201@usb-0000:00:14.0-2 --user "$USER")
export PYTHONDONTWRITEBYTECODE=1

R=$(mktemp -d)
cleanup() { (( keep )) && echo "sandbox kept: $R" || rm -rf "$R"; rm -f "$repo/.sandbox-install.sh" "$repo/.sandbox-uninstall.sh"; }
trap cleanup EXIT
# directories that always exist on a real systemd system
mkdir -p "$R"/{shims,home,etc/modules-load.d,etc/udev/rules.d,etc/systemd/system,etc/default,usr/local/bin,usr/local/share/applications,run/vkb-hotas}
for c in udevadm modprobe; do
    printf '#!/bin/sh\necho "[shim] %s $*" >> "%s/shims.log"\n' "$c" "$R" > "$R/shims/$c"; chmod +x "$R/shims/$c"
done
# systemctl: logs; "is-enabled" fails in the disabled scenario
cat > "$R/shims/systemctl" <<SH
#!/bin/sh
echo "[shim] systemctl \$*" >> "$R/shims.log"
case " \$* " in *" is-enabled "*) [ "$scenario" != disabled ] ;; esac
SH
# getent passwd NAME -> a home inside the sandbox; runuser -u NAME -- CMD -> CMD as ourselves
printf '#!/bin/sh\necho "$3:x:1000:1000::%s/home:/bin/sh"\n' "$R" > "$R/shims/getent"
printf '#!/bin/sh\necho "[shim] runuser $*" >> "%s/shims.log"\nwhile [ "$1" != "--" ]; do shift; done; shift; exec "$@"\n' "$R" > "$R/shims/runuser"
chmod +x "$R/shims/"*
case $scenario in
    upgrade)
        git -C "$repo" show 307e91d:service/vkb-hotas.service > "$R/etc/systemd/system/vkb-hotas.service"
        git -C "$repo" show 307e91d:service/72-vkb-hotas.rules > "$R/etc/udev/rules.d/72-vkb-hotas.rules"
        mkdir -p "$R/etc/xdg/autostart"
        git -C "$repo" show 307e91d:mapper/vkb-tray.desktop > "$R/etc/xdg/autostart/vkb-tray.desktop" ;;
    disabled)
        mkdir -p "$R/usr/local/lib/systemd/system"
        cp "$repo/service/vkb-hotas.service" "$R/usr/local/lib/systemd/system/" ;;
esac
sandbox() {  # rewrite a repo script so it runs inside $R; keep it in the repo dir so $here resolves
    sed -e "s#/usr/local#$R/usr/local#g" -e "s#/etc/#$R/etc/#g" -e "s#/run/vkb-hotas#$R/run/vkb-hotas#g" \
        -e "s#/run/udev/#$R/run/udev/#g" \
        -e 's#\[\[ \$EUID -eq 0 \]\] ||#true ||#' "$repo/$1" > "$repo/$2"
}
fail=0
[[ -n ${SANDBOX_CONFIG:-} ]] && cp "$SANDBOX_CONFIG" "$R/etc/default/vkb-hotas"

echo "== install.sh ${args[*]}  (scenario: $scenario)"
sandbox install.sh .sandbox-install.sh
if PATH="$R/shims:$PATH" bash "$repo/.sandbox-install.sh" "${args[@]}" > "$R/install.out" 2>&1; then
    echo "  exit 0"
else
    echo "  FAILED (exit $?):"; sed 's/^/    /' "$R/install.out"; exit 1
fi

echo "== installed files"
(cd "$R" && find usr etc \( -type f -o -type l \) | sort | sed 's/^/  /')

echo "== each installed file identical to its repo source"
while read -r f; do
    name=$(basename "$f")
    src=$(cd "$repo" && git ls-files --cached --others --exclude-standard | grep -E "(^|/)$name$" \
          | awk -F/ '{print NF "\t" $0}' | sort -n | head -1 | cut -f2-)  # shallowest: README.md, not tests/README.md
    if [[ -z $src ]]; then echo "  (no source) $f"; continue; fi
    if cmp -s "$repo/$src" "$R/$f"; then echo "  ok        $src -> /$f"; else echo "  MISMATCH  $src -> /$f"; fail=1; fi
done < <(cd "$R" && find usr/local/lib etc/systemd etc/udev usr/local/share -type f | sort)

echo "== generated files"
rules=$R/usr/local/lib/udev/rules.d/72-vkb-hotas.rules
udevadm verify "$rules" >/dev/null 2>&1 && echo "  ok        udev rule verifies" || { echo "  FAIL      udevadm verify"; fail=1; }
grep -E '^VKB_HOTAS_(DEVICE|THROTTLE|USER|ARGS)=' "$R/etc/default/vkb-hotas" | sed 's/^/  config    /'
grep -i 'removed from' "$R/install.out" | sed 's/^/  note      /'
for k in VKB_HOTAS_DEVICE VKB_HOTAS_THROTTLE VKB_HOTAS_USER; do
    [[ $(grep -c "^$k=" "$R/etc/default/vkb-hotas") == 1 ]] || { echo "  FAIL      config has no single $k line"; fail=1; }
done
link=$R/usr/local/bin/vkb-mapper
if [[ -L $link ]] && python3 "$link" --help >/dev/null 2>&1; then echo "  ok        launcher symlink runs"; else echo "  FAIL      launcher"; fail=1; fi
if python3 "$R/usr/local/lib/vkb-hotas/vkb-hotas.py" --help >/dev/null 2>&1; then echo "  ok        installed daemon imports (flat layout)"; else echo "  FAIL      installed daemon"; fail=1; fi
echo "  shim calls: $(cut -d' ' -f2 "$R/shims.log" | sort | uniq -c | tr '\n' ' ')"

echo "== systemd unit, old copies, tray autostart"
unit=$R/usr/local/lib/systemd/system/vkb-hotas.service
grep -q '^WantedBy=multi-user.target' "$unit" && echo "  ok        unit has an [Install] section" || { echo "  FAIL      unit not enable-able"; fail=1; }
for f in etc/systemd/system/vkb-hotas.service etc/udev/rules.d/72-vkb-hotas.rules etc/xdg/autostart/vkb-tray.desktop; do
    [[ ! -e $R/$f ]] && echo "  ok        no /$f" || { echo "  FAIL      /$f left behind"; fail=1; }
done
if grep -q 'systemctl enable' "$R/shims.log"; then en=enabled; else en="not enabled"; fi
want=enabled; [[ $scenario == disabled ]] && want="not enabled"
[[ $en == "$want" ]] && echo "  ok        service $en ($scenario)" || { echo "  FAIL      service $en, expected $want"; fail=1; }
auto=$R/home/.config/autostart/vkb-tray.desktop
if [[ -f $auto ]] && grep -q '^Exec=vkb-mapper --tray --autostart' "$auto" && [[ -e $R/home/.config/vkb-hotas/tray-autostart-chosen ]]; then
    echo "  ok        tray autostart set up for the user"
else echo "  FAIL      tray autostart not set up in the user's home"; sed 's/^/    /' "$R/install.out" | tail -5; fail=1; fi

echo "== uninstall.sh"
sandbox uninstall.sh .sandbox-uninstall.sh
PATH="$R/shims:$PATH" bash "$repo/.sandbox-uninstall.sh" > "$R/uninstall.out" 2>&1 || { echo "  FAILED:"; sed 's/^/    /' "$R/uninstall.out"; fail=1; }
left=$(cd "$R" && find usr etc home \( -type f -o -type l \) ! -path 'etc/default/vkb-hotas' | sort)
if [[ -z $left ]]; then echo "  ok        everything removed (config in etc/default kept, as intended)"; else echo "  LEFT BEHIND:"; echo "$left" | sed 's/^/    /'; fail=1; fi

(( fail )) && echo "RESULT: FAIL" || echo "RESULT: OK"
exit $fail
