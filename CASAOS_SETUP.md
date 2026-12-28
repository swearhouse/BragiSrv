# Setting up BragiSrv on CasaOS

This guide gets BragiSrv running on **CasaOS** as a **native app icon** on your CasaOS desktop (with a Web UI launch button, icon, and editable ports/volumes in CasaOS's app settings), writing MP3s straight to your **NFS music share**.

## How the pieces fit together

```
YouTube  ──►  BragiSrv container (Docker on CasaOS, port 8080)
                 └─ saves MP3 + sidecar JSON into /music (inside container)
                        │
                        ▼  bind mount (- /mnt/music:/music)
                 NFS music share mounted on the CasaOS host at /mnt/music
```

Because CasaOS's web-UI compose installer looks for an **`image:`** to run (it doesn't have a source folder to run `build: .`), we use a clean two-part flow that needs **no Docker Hub / registry account**:

1. Build a **local Docker image** named `bragisrv:local` **once on the CasaOS host over SSH** (the Dockerfile installs Python packages, ffmpeg, and Deno for you).
2. Paste a tiny compose YAML referencing `image: bragisrv:local` into **CasaOS → Install a customized App**. CasaOS then manages BragiSrv like any other store app (start/stop/restart from the app tile, icon on desktop).

> Already have BragiSrv's files on GitHub (or a GHCR image `ghcr.io/<you>/bragisrv`)? You can skip building locally on CasaOS and use that published `image:` in the YAML instead.

---

## Step 0: What you need on your Windows PC

Everything needed is already in `C:\vsprojects\BragiSrv`:

- **`BragiSrv-casaos.zip`** — small zip (~100 KB) containing only the files needed to build BragiSrv in Docker (no `.venv` or Windows ffmpeg binaries).
  - To regenerate it after editing code, run:
    ```powershell
    powershell -NoProfile -ExecutionPolicy Bypass -File .\build-deploy-zip.ps1
    ```
- **`icon.png`** — the amber music-note icon to upload as the CasaOS app icon.

---

## Step 1: Mount your NFS share on the CasaOS host

CasaOS is Debian-based. The simplest, most reliable way for Docker bind-mounts is mounting the NFS export on the host at `/mnt/music`.

1. **Find your NFS server IP and export path** (from your NAS admin UI, e.g. `/volume1/music` on Synology or `/mnt/Pool/Music` on TrueNAS). Also check the NFS export settings on the NAS allow your CasaOS server's IP.

2. **SSH into CasaOS** from Windows PowerShell (use your CasaOS username; default admin user or the user created during CasaOS install):
   ```powershell
   ssh <your-casaos-user>@<casaos-ip>
   ```
   Then run with `sudo` (or as `root`):

   ```bash
   sudo mkdir -p /mnt/music
   sudo mount -t nfs <NAS_IP>:/path/to/music /mnt/music
   # Verify it really is the NFS mount (and not just an empty local folder):
   mountpoint /mnt/music
   ls -la /mnt/music
   ```

   > **`mountpoint /mnt/music` must print `is a mountpoint`.** This is the single most important check — if NFS isn't mounted there, Docker would happily write MP3s onto CasaOS's internal disk instead of your NAS!

3. **Make the NFS mount persistent across reboots** and protect against Docker starting before NFS is mounted:
   - Add to `/etc/fstab` (`sudo nano /etc/fstab`):
     ```fstab
     <NAS_IP>:/path/to/music  /mnt/music  nfs  defaults,_netdev,nofail,x-systemd.automount,x-systemd.mount-timeout=30  0  0
     ```
     (`x-systemd.automount` mounts it automatically on first access or boot; `nofail` prevents boot hanging if NAS is offline.)
   - Prevent Docker from starting containers before `/mnt/music` is mounted (avoids writing into an unmounted empty directory over the mount point after reboot):
     ```bash
     sudo mkdir -p /etc/systemd/system/docker.service.d
     sudo tee /etc/systemd/system/docker.service.d/bragi-nfs.conf >/dev/null <<'EOF'
     [Unit]
     RequiresMountsFor=/mnt/music
     EOF
     sudo systemctl daemon-reload
     sudo systemctl restart docker
     ```
     > Restarting Docker briefly restarts other containers — CasaOS apps with `restart: unless-stopped` come right back.

   > **Alternative — CasaOS Files network storage:** CasaOS's **Files → Network Storage** mounts SMB/NFS shares through its file manager. That's handy for browsing files, but those mount points aren't guaranteed before Docker starts on boot. For Docker apps that write to NFS, a host `/etc/fstab` mount at `/mnt/music` is strongly recommended.

---

## Step 2: Copy BragiSrv to CasaOS and build the image

1. **Upload `BragiSrv-casaos.zip` using CasaOS's Files web app** (easiest — no SCP needed):
   - Open CasaOS in your browser → **Files** → open **`/DATA`** (or **`/DATA/AppData`**).
   - Create a folder named **`bragisrv`** and upload `BragiSrv-casaos.zip` into it.
   - Click the uploaded zip in CasaOS Files and choose **Extract** (or extract over SSH in the next step with `unzip`).

   *(Alternative from Windows PowerShell: `scp BragiSrv-casaos.zip <user>@<casaos-ip>:/tmp/`.)*

2. **SSH back into CasaOS and unzip + build the Docker image:**

   ```bash
   # Find where your zip landed (CasaOS DATA lives at /DATA or /mnt/<disk>/DATA depending on setup):
   ls -la /DATA/bragisrv   # or /mnt/<your-disk>/DATA/bragisrv

   cd /DATA/bragisrv
   # If you extracted in CasaOS Files into a subfolder, cd into that folder instead.
   # Files must sit directly alongside Dockerfile (app.py, requirements.txt, templates/, static/, schemas/, ...).
   ls Dockerfile app.py

   # Build the image (installs Python packages, ffmpeg, and Deno inside the image):
   sudo docker build -t bragisrv:local .
   ```

   - The first build takes a few minutes (downloads Python image, ffmpeg, Deno).
   - Confirm the image exists:
     ```bash
     sudo docker images bragisrv
     # Should list: bragisrv   local   <IMAGE ID>   ...
     ```

---

## Step 3: Install BragiSrv into CasaOS via the Web UI

1. In the **CasaOS web UI** desktop, look at the **Apps** area and click the **"+" (Add an App)** button.
2. In the dialog that opens, click **"Install a customized App"** (on CasaOS 0.4.x it is in the top-right corner of the "App Store / Add App" modal — sometimes labeled **Custom Install** or behind a small settings/gear icon).
3. The **"Install a Customized App"** dialog opens. Fill in:
   - **Name:** `BragiSrv`
   - **Icon:** click the icon box and upload **`C:\vsprojects\BragiSrv\icon.png`** from your PC.
   - **Docker Compose:** paste the **entire contents** of **`casaos/docker-compose.casaos.yml`** (also shown below for convenience):

     ```yaml
     services:
       bragisrv:
         image: bragisrv:local
         container_name: bragisrv
         restart: unless-stopped
         ports:
           - "8080:8080"
         environment:
           - MUSIC_DIR=/music
           - PORT=8080
           - HOST=0.0.0.0
           - MAX_CONCURRENT_DOWNLOADS=2
         volumes:
           - /mnt/music:/music
         # If NFS uses root_squash (container root cannot write), uncomment and set UID:GID:
         # user: "1000:1000"
     ```

   - Click **"Query"** (or **Load/Save** — button wording varies slightly by CasaOS version) so CasaOS parses the compose YAML into form fields below.
4. Check the auto-populated fields:
   - **Volumes:** find the row mapping to container path **`/music`** — set the **Host Path** (left side) to `/mnt/music` (or your actual NFS mount point from Step 1). Container Path must stay `/music`.
   - **Ports:** container port **`8080`** → host port **`8080`** (change host port if 8080 is already used on CasaOS).
   - **Web UI:** set to port **`8080`** (or your chosen host port) so clicking the BragiSrv icon opens BragiSrv automatically.
5. Click **Install** (or **Submit**).

CasaOS creates a **BragiSrv tile** on your desktop and starts the container. Click the icon (or open `http://<casaos-ip>:8080`) to open BragiSrv!

---

## Step 4: Verify it's working

1. In the BragiSrv page header:
   - **ffmpeg ready** should be **green**.
   - **Share: /music** should be **green** (it tests writing a file to the share — catching NFS permission problems immediately!).
2. Paste a YouTube link and click **Add to library**.
3. Check the MP3 really arrived on your **NAS** (not just on CasaOS):
   - Look in your NAS music folder from another PC, **or**
   - On CasaOS over SSH: `ls -la /mnt/music` — you should see `trk_<videoId>.mp3` and `trk_<videoId>.mp3.json`.

---

## Permissions & NFS gotchas

### "Share is not writable" (`root_squash`)
By default BragiSrv's container runs as `root`. Many NAS devices use NFS **`root_squash`**, which turns root into `nobody` and denies writes.

Pick one of these fixes:
- **Recommended:** run the container as a UID:GID that already has write access to the share:
  1. On CasaOS over SSH, find your user's IDs:
     ```bash
     id
     # e.g. uid=1000(ich) gid=1000(ich)
     ```
  2. In CasaOS, open **BragiSrv app → Settings (gear icon) → Docker Compose**, uncomment/add the `user` line under `services.bragisrv`:
     ```yaml
     services:
       bragisrv:
         # ...existing lines...
         user: "1000:1000"
     ```
  3. Click **Save / Update** so CasaOS recreates the container.
- **Or** adjust your NAS NFS export permissions for CasaOS's IP (e.g. allow write for everyone, or `no_root_squash` / appropriate squash mappings — less secure on untrusted networks, but common on home LANs).

### Avoiding "empty mount point" writes after reboot
If you skipped the `RequiresMountsFor` step in Step 1, Docker can mount the empty underlying `/mnt/music` folder before NFS mounts. Verify with `findmnt /mnt/music` after a reboot and keep the `docker.service.d/bragi-nfs.conf` drop-in in place.

### YouTube "Sign in to confirm you're not a bot"
Server/NAS IPs are sometimes bot-checked by YouTube:
1. Export `cookies.txt` from a logged-in browser (extension **"Get cookies.txt LOCALLY"**, or yt-dlp CLI on PC).
2. Put `cookies.txt` on CasaOS in a folder, e.g. `/DATA/AppData/bragisrv/cookies.txt` (upload via CasaOS Files!).
3. In CasaOS app **Settings → Docker Compose**, add to `volumes:` and `environment:`:
   ```yaml
   volumes:
     - /mnt/music:/music
     - /DATA/AppData/bragisrv/cookies.txt:/config/cookies.txt:ro
   environment:
     - MUSIC_DIR=/music
     - YTDLP_COOKIES_FILE=/config/cookies.txt
   ```
   Adjust `/DATA/AppData/...` to where you actually uploaded the file. Save to recreate the container.

> Keep `cookies.txt` private (it holds your YouTube session). Mounting it `:ro` prevents the container from modifying it.

---

## Updating BragiSrv / yt-dlp later

Because we used a local image (`bragisrv:local`), **don't use CasaOS's "Check then update" button** (that tries to pull `bragisrv:local` from Docker Hub). Instead:

1. Run `build-deploy-zip.ps1` on your Windows PC to make a fresh zip, upload & unzip over the project folder on CasaOS (via CasaOS Files or `scp`/`ssh`).
2. SSH into CasaOS and rebuild the image (use `--no-cache` to also pull the latest `yt-dlp` fixes):
   ```bash
   cd /DATA/bragisrv   # folder containing Dockerfile
   sudo docker build --no-cache -t bragisrv:local .
   ```
3. Recreate the container with the new image:
   - Either in CasaOS: **BragiSrv Settings → Docker Compose → Save/Update** (recreates the container with the rebuilt local image), **or**
   - Via SSH:
     ```bash
     sudo docker rm -f bragisrv
     # Then start it from the compose file CasaOS saved (path shown in CasaOS settings or /var/lib/casaos/apps/bragisrv.yml):
     sudo docker compose -f $(sudo find /var/lib/casaos -name '*bragisrv*.yml' | head -n 1) up -d
     ```
   - Or keep a copy of the compose YAML on the host (e.g. `/opt/bragisrv/compose.yml`) and simply run `sudo docker compose -f /opt/bragisrv/compose.yml up -d --force-recreate` — CasaOS still discovers the running container.

## Alternative: pure SSH Docker Compose (no CasaOS app tile)

If you just want it running and don't care about a CasaOS desktop icon, you can also skip Step 3 and run straight from the build folder:

```bash
cd /DATA/bragisrv   # contains Dockerfile and docker-compose.yml
# Set NFS_MOUNT_PATH=/mnt/music so docker-compose.yml maps it to /music
sudo NFS_MOUNT_PATH=/mnt/music docker compose up -d --build
```

Open `http://<casaos-ip>:8080`. (Note: CasaOS treats UI-installed apps and manually-started compose projects slightly differently for icons/updates — the Step 3 method gives the best CasaOS integration.)

## Troubleshooting

| Symptom | Cause & Fix |
| --- | --- |
| CasaOS install fails with `pull access denied for bragisrv` | Step 2 wasn't done on the **same** CasaOS machine (or image tag typo). Run `sudo docker build -t bragisrv:local .` on CasaOS and verify with `sudo docker images bragisrv`. |
| Port 8080 already in use | Change host port in CasaOS Volume/Port settings from `8080` to e.g. `8085` (container port stays `8080`, and set Web UI port to `8085`). |
| UI opens but Share pill is red | Host NFS path is wrong, NFS isn't mounted (`mountpoint /mnt/music`), or `root_squash` permissions block writing (see Permissions above). |
| `docker: Error response from daemon: ... no such file or directory` on `templates` during build | Zip was extracted into a nested subfolder. `cd` into the folder that directly contains `Dockerfile` and re-run `docker build`. |
| Can't open logs in CasaOS UI | Over SSH run `sudo docker logs -f bragisrv` (Ctrl+C to exit logs without stopping container). |
