# Run it on any cloud

The app is one Python program plus a `data/` folder (database and media). It runs anywhere Linux runs.
Two ways to host it:

## A. A small server (VM): same steps everywhere

`deploy/setup.sh` works on any **Debian or Ubuntu** server. It installs everything, sets up free HTTPS,
and starts the app.

| Cloud | Cost | Notes |
|---|---|---|
| **Google Cloud** e2-micro | Free tier | Step-by-step guide: [GOOGLE_CLOUD.md](GOOGLE_CLOUD.md) |
| **Oracle Cloud** Always Free | Free | More memory than Google's free server. Sign-up sometimes refuses cards or has no free capacity. Choose an **Ubuntu** image, and open ports 80 and 443 in the VCN security list. The setup script opens the server's own firewall. |
| **Hetzner**, **DigitalOcean**, **AWS Lightsail**, **Vultr** | Roughly $4–6 a month for the smallest server | No free tier, but simple and reliable. Pick Ubuntu or Debian with at least 1 GB of memory. |

On any of them:
1. Create the server with **Ubuntu 24.04 or Debian 12**, and allow web traffic (HTTP 80 and HTTPS 443).
2. Open its terminal (SSH) and run the same 5 lines as in [GOOGLE_CLOUD.md](GOOGLE_CLOUD.md), step 4.
3. Open the link it prints.

The free address `<your-ip>.sslip.io` works on every cloud. If you own a domain, run
`DOMAIN=agent.yourdomain.com bash deploy/setup.sh` after pointing the domain at the server's IP.

## B. A container host

Use the included `Dockerfile` on Railway, Render, Fly.io, or any server with Docker (`docker compose up -d`).
- Add a **persistent volume mounted at `/data`**. Without it, your posts and photos disappear on every restart.
- Run **one instance only**. Publishing, syncing and the nightly plan run inside the app.
- Set your settings as environment variables (the same names as in `.env.example`), including
  `PUBLIC_BASE_URL` = the https address the host gives you, and `APP_PASSWORD`.

## Moving from one server to another

Everything that matters is in `data/` and `.env`.

1. **On the old server:**
   ```bash
   sudo systemctl stop publisher
   sudo tar czf ~/publisher-move.tgz -C /opt/publisher data .env
   ```
   Download `publisher-move.tgz`: in the browser SSH window use ⚙ → Download file, path
   `/home/<you>/publisher-move.tgz`.
2. **On the new server:** clone the repository into `/opt/publisher` (step 4 of the guide). Upload the
   file, then:
   ```bash
   tar xzf ~/publisher-move.tgz -C /opt/publisher
   cd /opt/publisher && bash deploy/setup.sh
   ```
   The setup keeps your settings and data, and updates the address to the new server.
3. **Turn the old server off or delete it.** Two copies running means double posts.
