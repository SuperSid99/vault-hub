#!/bin/bash
# Where the vault lives (run with sudo). Never formats or erases a drive.
#
#   sudo hub/storage.sh USER folder PATH
#       a plain folder, e.g. /home/USER/vaults/main
#   sudo hub/storage.sh USER drive UUID [SIZE_GB]
#       an existing USB drive, kept as it is and mounted at /mnt/hub-drive. If the drive is exFAT/FAT/NTFS
#       (which can't hold Linux permissions or git reliably), the vault goes in an ext4 image file on the
#       drive, mounted at /mnt/vault; your other files on the drive are untouched. On ext4 drives the vault
#       is a plain folder on the drive.
#
# Find a drive's UUID with: lsblk -f
set -euo pipefail
. "$(dirname "$0")/lib.sh"
need_root
U="${1:-}"; MODE="${2:-}"
id "$U" >/dev/null 2>&1 || die "usage: sudo $0 USER folder PATH | sudo $0 USER drive UUID [SIZE_GB]"
G="$(id -gn "$U")"; UID_N="$(id -u "$U")"; GID_N="$(id -g "$U")"

add_fstab() {   # add_fstab MATCH LINE: only if no line matches yet; backs up fstab first
  if ! grep -qF "$1" /etc/fstab; then
    cp /etc/fstab "/etc/fstab.bak.$(date +%F-%H%M%S)"
    echo "$2" >> /etc/fstab
    info "added to /etc/fstab: $2"
  fi
}

case "$MODE" in
folder)
  DIR="${3:?folder PATH}"
  mkdir -p "$DIR"
  chown "$U:$G" "$DIR"
  VAULT="$DIR"
  ;;
drive)
  UUID="${3:?drive UUID (see lsblk -f)}"; SIZE="${4:-20}"
  DEV="$(blkid -U "$UUID" || true)"
  [ -n "$DEV" ] || die "no drive with UUID $UUID (see lsblk -f)"
  FS="$(blkid -s TYPE -o value "$DEV")"
  say "Drive $DEV ($FS), kept as it is"
  mkdir -p /mnt/hub-drive
  case "$FS" in
    exfat|vfat|ntfs|ntfs3)
      add_fstab "UUID=$UUID" "UUID=$UUID  /mnt/hub-drive  $FS  defaults,nofail,uid=$UID_N,gid=$GID_N,umask=022,x-systemd.device-timeout=10s  0  2" ;;
    ext4|ext3|xfs|btrfs)
      add_fstab "UUID=$UUID" "UUID=$UUID  /mnt/hub-drive  $FS  defaults,nofail,noatime,x-systemd.device-timeout=10s  0  2" ;;
    *) die "unsupported filesystem $FS" ;;
  esac
  systemctl daemon-reload
  findmnt /mnt/hub-drive >/dev/null || mount /mnt/hub-drive

  case "$FS" in
  exfat|vfat|ntfs|ntfs3)
    IMG=/mnt/hub-drive/obsidian-vault.ext4.img
    if [ -e "$IMG" ]; then
      info "$IMG exists, using it as it is"
    else
      AVAIL="$(df --output=avail -B1G /mnt/hub-drive | tail -1 | tr -d ' ')"
      [ "$AVAIL" -gt $((SIZE + 5)) ] || die "only ${AVAIL} GB free on the drive; need $((SIZE + 5))"
      say "Creating a ${SIZE} GB vault image on the drive (your files are not touched)"
      fallocate -l "${SIZE}G" "$IMG" 2>/dev/null || dd if=/dev/zero of="$IMG" bs=4M count=$((SIZE * 256)) status=progress
      mkfs.ext4 -q -F -L obsidian-vault "$IMG"
    fi
    mkdir -p /mnt/vault
    add_fstab "$IMG" "$IMG  /mnt/vault  ext4  loop,noatime,nofail,x-systemd.requires-mounts-for=/mnt/hub-drive  0  0"
    systemctl daemon-reload
    findmnt /mnt/vault >/dev/null || mount /mnt/vault
    VAULT=/mnt/vault/main
    ;;
  *)
    VAULT=/mnt/hub-drive/vaults/main ;;
  esac
  mkdir -p "$VAULT"
  chown "$U:$G" "$VAULT" "$(dirname "$VAULT")"
  ;;
*) die "usage: sudo $0 USER folder PATH | sudo $0 USER drive UUID [SIZE_GB]" ;;
esac

HUB_ENV="$(getent passwd "$U" | cut -d: -f6)/.config/vault-hub/hub.env"
set_env VAULT_DIR "$VAULT"
chown -R "$U:$G" "$(dirname "$HUB_ENV")"
say "Vault folder: $VAULT  (saved in $HUB_ENV)"
df -h "$VAULT" | tail -1
