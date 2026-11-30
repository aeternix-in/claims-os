# Setting up the engine VM (India)

One small Linux VM runs the engine API, the worker and the claims mail server. Websites stay on Vercel.

1. **Create the VM**: Google Cloud `asia-south1` (Mumbai), e2-medium (2 vCPU, 4 GB), Ubuntu 24.04 LTS, 30 GB disk.
   Reserve a static external IP. Firewall: allow inbound TCP 25 (mail) and 443 (engine API) only; SSH through IAP.
2. **DNS** (at whoever manages aeternix.in):
   - `A    mx.in.aeternix.in   -> <VM IP>`
   - `MX   in.aeternix.in      -> 10 mx.in.aeternix.in`
   - `A    api.aeternix.in     -> <VM IP>` (the engine API, if not already elsewhere)
3. **Packages**: `sudo apt install -y python3.13 python3.13-venv poppler-utils tesseract-ocr nginx certbot python3-certbot-nginx`
4. **Code**: clone the repo to `/opt/aeternix`, then `python3.13 -m venv .venv && .venv/bin/pip install -r engine/requirements.txt`.
5. **Certificates**: `sudo certbot certonly --standalone -d mx.in.aeternix.in -d api.aeternix.in` (renews itself).
   Give the service user read access to the mail key, or copy it on renewal with a deploy hook.
6. **Secrets**: copy `engine/.env.example` to `engine/.env`, fill it in, `chmod 600`, owned by the service user.
7. **Services** (systemd, user `aeternix`, working directory `/opt/aeternix/engine`):
   - `aeternix-api`: `.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8080` behind nginx on 443 (`api.aeternix.in`)
   - `aeternix-worker`: `.venv/bin/python -m app.worker`
   - `aeternix-mail`: `.venv/bin/python -m app.mail_server` (port 25 needs `AmbientCapabilities=CAP_NET_BIND_SERVICE`)
8. **Meta webhook**: in the Meta app, webhook URL `https://api.aeternix.in/whatsapp/webhook`, verify token = `WHATSAPP_VERIFY_TOKEN`,
   subscribe to `messages`.
9. **Check**: `curl https://api.aeternix.in/health`; send a test mail from a registered address to `claims+<slug>@in.aeternix.in`
   and watch `journalctl -u aeternix-worker`.
