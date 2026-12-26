#!/bin/sh
# Opens (mounts) a plugged-in USB drive so the Backup page can use it. install.sh puts this on
# the Pi as /usr/local/sbin/pi-nomad-usb, and systemd runs it when a drive comes or goes:
#   pi-nomad-usb add sda1      pi-nomad-usb remove sda1
# Raspberry Pi OS with the desktop opens USB drives by itself, so there this does nothing.
# Raspberry Pi OS Lite leaves them closed.
set -u
MEDIA="${MEDIA:-/media/pi-nomad}"         # command-center looks for drives under /media
RUN="${RUN:-/run/pi-nomad-usb}"           # remembers where each drive was opened
action="${1:-}"
name="${2:-}"
case "$name" in ""|*[!a-zA-Z0-9]*) echo "Not a drive name: '$name'" >&2; exit 1 ;; esac
dev="/dev/$name"

disk_of() { d="$(lsblk -dno PKNAME "$1" 2>/dev/null)"; echo "${d:-${1#/dev/}}"; }     # sda1 -> sda

case "$action" in
add)
  if [ "$(systemctl get-default)" = graphical.target ] && systemctl cat display-manager.service >/dev/null 2>&1; then
    echo "Leaving $dev to the desktop"; exit 0
  fi
  # Never the drive the Pi runs from, one with its own line in /etc/fstab, or one already open.
  if [ "$(disk_of "$dev")" = "$(disk_of "$(findmnt -no SOURCE /)")" ]; then echo "$dev is the system drive"; exit 0; fi
  if findmnt --fstab --evaluate -n -S "$dev" >/dev/null; then echo "$dev is listed in /etc/fstab"; exit 0; fi
  if findmnt -n -S "$dev" >/dev/null; then echo "$dev is already open"; exit 0; fi

  label="$(lsblk -dno LABEL "$dev" | tr -cd 'A-Za-z0-9 ._-' | sed 's/^[. ]*//; s/ *$//')"
  dir="$MEDIA/${label:-USB drive}"
  if mountpoint -q "$dir"; then dir="$dir ($name)"; fi        # two drives with the same name
  opts=nosuid,nodev,noexec,noatime
  # Without utf8 a FAT drive refuses notes with accents in their names; "flush" writes promptly.
  if [ "$(lsblk -dno FSTYPE "$dev")" = vfat ]; then opts="$opts,utf8,flush,shortname=mixed"; fi
  mkdir -p "$dir" "$RUN"
  if ! mount -o "$opts" "$dev" "$dir"; then rmdir "$dir"; exit 1; fi
  printf '%s\n' "$dir" > "$RUN/$name"
  echo "Opened $dev as $dir"
  ;;
remove)
  [ -f "$RUN/$name" ] || exit 0           # not opened by us
  dir="$(cat "$RUN/$name")"
  rm -f "$RUN/$name"
  umount "$dir" 2>/dev/null || umount -l "$dir" 2>/dev/null || true
  rmdir "$dir" 2>/dev/null || true        # only ever removes an empty folder
  ;;
*)
  echo "Usage: $0 add|remove <drive>" >&2; exit 1 ;;
esac
