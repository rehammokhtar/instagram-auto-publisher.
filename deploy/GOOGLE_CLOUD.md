# Put your agent online: Google Cloud free server

About 30 minutes, once. Everything can be done from a phone browser, but a tablet or laptop is easier.
When you're done, you open your app at a link like `https://34-12-56-78.sslip.io` from anywhere.

## 1. Google Cloud account (5 min)

1. Go to **console.cloud.google.com** and sign in with your Google account.
2. Accept the terms and add billing (a card is required for sign-up). The server below fits in the
   **free tier**, so you shouldn't be charged.
3. **Safety net:** Billing → **Budgets & alerts** → Create budget → amount **$1** → keep the email alerts.
   If anything ever costs money, you get an email.

## 2. Create the free server (5 min)

**Compute Engine → VM instances → Create instance**. Enable the API if asked. Then set:

| Setting | Value |
|---|---|
| Name | `publisher` |
| Region | **us-central1**, **us-east1** or **us-west1** (only these are free) |
| Machine type | **e2-micro** |
| Boot disk → Change | **Debian 12**, **Standard persistent disk**, **30 GB** |
| Firewall | ✅ Allow HTTP traffic, ✅ Allow HTTPS traffic |

Tap **Create**. Wait for the green check.

## 3. A read-only GitHub key for the server (3 min)

The repository is private, so the server needs a key to download it:
github.com → your photo → **Settings → Developer settings → Personal access tokens → Fine-grained tokens →
Generate new token**:
- Repository access: **Only select repositories** → `instagram-auto-publisher.`
- Permissions → Repository → **Contents: Read-only**
- Expiration: 1 year

Copy the token (starts with `github_pat_`).

## 4. Install (10 min)

On the VM instances page, tap **SSH** next to `publisher`. A black terminal window opens.

**Optional, for the approved Drive folder:** in that window tap **⚙ / Upload file** and upload your
`service-account.json` first.

Paste these lines one by one. When git asks, the **username** is your GitHub username and the **password**
is the token from step 3:

```bash
sudo mkdir -p /opt/publisher && sudo chown $USER /opt/publisher
git config --global credential.helper store
git clone https://github.com/rehammokhtar/instagram-auto-publisher. /opt/publisher
[ -f ~/service-account.json ] && mv ~/service-account.json /opt/publisher/
cd /opt/publisher && bash deploy/setup.sh
```

The setup asks for:
- an app password (you'll use it to log in from your phone)
- your Anthropic key
- your Instagram ID and token
- optionally: your Gemini key, Facebook Page ID and Drive folder ID

If you used the GitHub version before, it also offers to bring your saved posts over. You'll need your
`STATE_KEY` for that.

At the end it prints your link.

## 5. Turn off the GitHub version (1 min, important)

Otherwise every post goes out twice. On GitHub, open your repo → **Actions → Instagram publisher → ⋯ →
Disable workflow**. The **Tests** workflow stays on.

## 6. Use it like an app

Open the link in Chrome on your phone and log in. Then tap **⋮ → Add to Home screen**, and it opens
full-screen like an app.

| Screen | What it does |
|---|---|
| 🗂️ Posts | What needs your approval, what's scheduled; open a post to edit, swap the hook, approve or publish now |
| 📊 Performance | Followers, reach, saves, shares, best/worst posts, best format, day and hour |
| 💬 Inbox | Comments and DMs, with ✨ suggested replies you check before sending |
| 🤖 Agent | Ask anything about your account; it can suggest posts you create with one tap |

The server publishes on time, refreshes numbers and inbox every 6 hours, and creates new posts for
empty slots every night (`AUTO_PLAN`).

## Instagram permissions for the new screens

Your access token needs these permissions, in addition to the ones in the README:
- `instagram_manage_insights` for the performance numbers
- `instagram_manage_comments` for the comments inbox
- `instagram_manage_messages` and `pages_manage_metadata` for DMs, plus `FB_PAGE_ID` (the
  Facebook Page linked to your Instagram). DMs need a **Page** access token.

## Everyday maintenance

| To... | Run in the SSH window |
|---|---|
| Get the newest version | `cd /opt/publisher && bash deploy/update.sh` |
| Change a setting or key | `nano /opt/publisher/.env`, save with Ctrl+O, Enter, Ctrl+X, then `sudo systemctl restart publisher` |
| See errors | `sudo journalctl -u publisher -n 100` |
| Check it's running | `systemctl status publisher` |

A copy of the database is saved every night in `/opt/publisher/data/backups` (the last 14 days).

## If something goes wrong

- **The link doesn't open:** check both firewall boxes in step 2 (VM → Edit). Wait a minute after setup:
  the HTTPS certificate is issued on the first visit.
- **Instagram can't fetch media:** `PUBLIC_BASE_URL` in `.env` must be your https link.
- **The server's IP changed** (only after a stop/start): run `bash deploy/setup.sh` again, and it updates the link.
- **"Killed" or out of memory:** the setup adds swap. Keep `MAX_GENERATED_VIDEOS` low.
