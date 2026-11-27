# Aurral Sync

Sync albums and M3U playlists from Aurral to a Snowsky Disc over USB. The web app tracks each card in SQLite and reuses audio already on the device.

1. Sign in with your Aurral account. Aurral supplies its own albums, playlists and original audio through its OpenSubsonic endpoint. Choose **Remember this connection** to store a derived Aurral credential in the host SQLite database and keep this browser signed in for up to 180 days. **Sign out** revokes the saved login. Use the LAN endpoint on a trusted network or put it behind HTTPS.
2. Choose the card if several are connected. Returning cards show the last completed sync and its collections. **Scan and match card** hashes existing audio, searches Aurral by size, and compares SHA-256 content, including tracks stored under other names. Allow time for the first scan. Matching candidates requires reading original audio over the LAN.
3. Select albums and playlists, then **Review changes**. **View track list** shows what will be copied and where existing tracks matched. The selection and diff survive a container restart. Select **Copy to SD card** to apply that saved selection. New audio is organized in `Music/Artist/Album/`. The activity panel updates every second with the current phase, title, average throughput, bytes, and estimated time remaining. Open **SD card files** to navigate folders and inspect names and sizes. Shared tracks are reused and each collection gets an ordered root-level UTF-8 M3U. Deselecting a collection leaves existing files on the card.
4. Wait for **Sync complete**. For NAS storage, click **Safely remove** and wait for **safe to unplug**. If the card is busy, close any open files and retry. Refresh the player's music index and import the M3U.

## Deployment

On a Linux host with Docker Compose, systemd and udev, install the USB mount helper and create the persistent state directory from this checkout:

```sh
sudo install -m 0644 host/91-disc-sync.rules /etc/udev/rules.d/
sudo install -m 0644 host/disc-card@.service /etc/systemd/system/
sudo install -m 0644 host/disc-eject.socket host/disc-eject@.service /etc/systemd/system/
sudo install -m 0755 host/disc-card-mount host/disc-card-eject /usr/local/sbin/
sudo install -d /mnt/disc-cards
sudo install -d -o 1000 -g 1000 -m 0700 state
sudo systemctl daemon-reload
sudo systemctl enable --now disc-eject.socket
sudo udevadm control --reload
```

Run `docker compose up -d --build` and open `http://localhost:8787`. On first login enter the Aurral server URL reachable from the container, your username, and password. A successful login saves the server URL for this installation. You can also preconfigure the server with `SUBSONIC_URL`. To allow trusted LAN clients, set `DISC_BIND_IP` to the host's LAN address. The mount helper and container use UID/GID 1000. The optional safe-removal helper uses Python 3 and a UID-restricted socket in the mounted parent directory. If using a different UID, adjust the socket chown command to the UID as mapped on the NAS. Connect the Disc in USB mass storage mode after installing the rule. The mount parent must support shared propagation for hot-plug events.

## Standalone filesystem CLI

The original Python script also runs directly on Linux without the web app or an Aurral account. Its SQLite index and marker are specific to the CLI.

## First connection

Put the Disc in USB storage mode or use a card reader. Mount the card, use `lsblk -o NAME,LABEL,SIZE,FSTYPE,MOUNTPOINTS` to identify it, then run these commands from this directory. Replace the example mountpoint with the filesystem root shown for the card.

```sh
export CARD_PATH=/media/your-user/DISC
findmnt --mountpoint "$CARD_PATH"
./sync.py init --card "$CARD_PATH"
```

Initialize once per card. The marker ties subsequent runs to the card's own SQLite records.

## Manual run

```sh
./sync.py sync --library "$HOME/Music" --card "$CARD_PATH" --dry-run
./sync.py sync --library "$HOME/Music" --card "$CARD_PATH"
```

Omit selections to sync the entire audio library with one playlist. Repeat `--select` to pick folders, individual tracks, or existing M3U/M3U8 files. Each selection gets a playlist. Source playlists may reference local audio anywhere inside the library. Relative entries resolve from the source playlist's directory. Use relative entries if the library is mounted at different paths in Docker. Playlist order and duplicates survive, and shared tracks are copied once.

```sh
./sync.py sync --library "$HOME/Music" --card "$CARD_PATH" \
  --select 'Artist/Album' --select 'Playlists/Driving.m3u'
```

For another library, run again with its own stable label, e.g. `--library "$HOME/Downloads/Music" --label Aurral`. Labels and selections determine the output names. A folder playlist uses sorted folder and filename order. Audio is copied in its original format.


Repeat comparisons reuse source hashes while track metadata matches and card hashes while size and modification time match. Use **Scan and match existing music** for a full content check after replacing audio with identical metadata.

The SD card also carries a portable SQLite manifest under `.disc-sync/`, scoped to the Aurral server and login. A successful sync or full scan atomically replaces the manifest. Reconnecting restores the last sync, fingerprints and known album membership. Disc Sync checks indexed file sizes and timestamps once per mount to populate **Already on Disc**. A full scan discovers music copied outside the app. Click a sleeve to add or remove its album from the queue. The manifest contains library metadata, with no login token or password.

### Connecting a Disc to your Mac or PC

With no NAS-mounted card, select **Connect USB Disc on this computer** in desktop Chrome or Edge, choose the mounted card's root, and grant read/write access. Use a trusted HTTPS origin (for example an Nginx Proxy Manager proxy host with SSL) or localhost. The folder picker uses the File System Access API for USB mass storage. Firefox and Safari users can use NAS-connected storage. Keep the tab open until the transfer finishes, then eject the volume through the operating system.

Local mode supports the library queue, file browser, reviewed diffs, original audio downloads, M3Us and portable SQLite manifests. Review changes inventories the selected volume and matches selected songs by content. SQL.js 1.17.0 is bundled for offline manifest processing; its license is in `vendor/sql.js/LICENSE`. The browser remembers the directory handle when possible. **Disconnect local Disc** forgets it.
