# Connecting your devices

Each device runs Syncthing (or an app built on it), shares one folder with the hub, and opens that folder
in Obsidian. You need the hub's **device ID**: `hub/syncthing.sh` prints it, or run
`syncthing cli show system | grep myID` on the hub.

Adding a device takes two steps, one on each side: add the hub on the device, then accept the device on the
hub (in the hub's Syncthing GUI, a banner asks you to accept it and to share the vault folder with it).

> **Start empty.** On every device, sync the vault into a new, empty folder (or an empty Obsidian vault).
> If a device already has its own copy of the notes, let the hub's copy arrive first, then add anything
> missing. Two different copies merging at once is how sync conflicts start.

## Mac

1. `brew install syncthing && brew services start syncthing`, then open <http://127.0.0.1:8384>.
2. **Add Remote Device** → paste the hub's device ID.
3. On the hub, accept the Mac and share the vault folder with it.
4. Back on the Mac, accept the shared folder and set its path, e.g. `~/Documents/Obsidian Vault`.
5. In Obsidian: **Open folder as vault** → that folder.

## Windows

Install [Syncthing](https://syncthing.net/downloads/) (the Windows setup offers to start it at login), then
follow the Mac steps from 1.

## iPhone and iPad

iOS has no official Syncthing app; **Möbius Sync** is a Syncthing client for iOS. To sync into Obsidian's
folder you need its **Pro** upgrade (a one-time purchase), because syncing into another app's folder is a
Pro feature.

1. In **Obsidian**, create a new, empty vault stored **on My iPhone/iPad** (not iCloud).
2. In **Möbius Sync**: add the hub's device ID, accept the device on the hub and share the vault folder.
3. When Möbius offers the shared folder, choose **pick an external folder** and select the Obsidian vault
   folder from step 1.
4. Open Obsidian.

iOS stops apps running in the background, so **open Möbius before Obsidian** to pull in changes, and switch
back to it for a few seconds after editing so your changes go up. To make it automatic: **Shortcuts** →
**Automation** → **App** → *Obsidian* → *Is Opened* → **Open App: Möbius Sync**, set to **Run Immediately**.

## Android

Install **Syncthing-Fork** (F-Droid or Play Store; the original Syncthing Android app is discontinued), add
the hub's device ID, accept it on the hub, and sync the folder into a new folder that you then open as a vault
in Obsidian. Give Syncthing-Fork permission to access all files, or it can't write where Obsidian reads.

## Away from home

With `hub/tailscale.sh`, devices on your tailnet reach the hub from anywhere. Install Tailscale on each
device and sign in with the same account; Syncthing finds the hub over it automatically.

## Obsidian settings that differ per device

The vault's `.obsidian/` folder (themes, plugins, settings) syncs too, which is usually what you want.
Window layout (`workspace.json`) is kept per device. If a new device's default settings overwrite yours, look
for `*.sync-conflict-*` files: they hold the other version.
