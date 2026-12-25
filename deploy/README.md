# Deploying Singerist (transposition app)

The production domain is `singerist.com` (and `www.singerist.com`) through the existing Cloudflare Tunnel to `http://localhost:8800`. The original Singerist Karaoke application and its services remain separate. The `tunerange` internal package and unit names are intentional. The ngrok URL can remain a secondary origin for recordings saved there.

## Install

The owner key comes first: without it the app runs, but nothing can change.
It is generated and written straight into a root-only file, never printed:

    sudo install -d -m 700 /etc/tunerange
    python3 -c 'import secrets; print("TUNERANGE_OWNER_KEY=" + secrets.token_urlsafe(32))' \
      | sudo tee /etc/tunerange/owner.env > /dev/null
    sudo chmod 600 /etc/tunerange/owner.env

systemd reads that file as root before the service drops to its own user, so
the key never needs to be readable by anyone else. To see it:
`sudo cat /etc/tunerange/owner.env`. To change it, write a new one and
restart the service.

    sudo cp deploy/tunerange.service /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now tunerange.service
    systemctl status tunerange.service
    curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8800/   # expect 200

The unit sets `PYTHONPATH` rather than relying on an editable install, so the
venv holds third-party packages only and stays independent of which checkout is
in use.

## Publishing it

The ngrok free tier admits **one agent at a time** against the reserved
domain. A rival agent fails with `ERR_NGROK_334`, so the tunnel is moved,
never doubled.

    # Hand the domain over (tradingbot-ngrok is already stopped and disabled)
    systemctl --user stop tradingbot-ngrok.service

    mkdir -p ~/.config/systemd/user
    cp deploy/tunerange-ngrok.service ~/.config/systemd/user/
    systemctl --user daemon-reload
    systemctl --user enable --now tunerange-ngrok.service

    # The public URL
    curl -s http://127.0.0.1:4040/api/tunnels \
      | python3 -c 'import sys,json; print(json.load(sys.stdin)["tunnels"][0]["public_url"])'

Free ngrok domains show a click-through warning page to browsers first. Click
"Visit Site" once per browser session.

The user unit starts at boot because lingering is enabled for this account
(`loginctl show-user reymarkfallorina -p Linger` → `Linger=yes`). That is why
`tradingbot-ngrok` had to be *disabled* and not just stopped: otherwise it
would reclaim the reserved domain on the next reboot and tunerange's tunnel
would fail with `ERR_NGROK_334`.

## Giving the dashboard back to the trading bot

    systemctl --user disable --now tunerange-ngrok.service
    systemctl --user enable --now tradingbot-ngrok.service

The `tradingbot-paper` container was never stopped, so the dashboard is still
being served on `127.0.0.1:8787`; only its public tunnel was taken away.

## Restoring Singerist

Singerist was stopped (not disabled) to free RAM and CPU, so a reboot brings it
back by itself. To start it now:

    sudo systemctl start singerist-api.service singerist-worker.service

Note that the original karaoke app and the transposition app both want several gigabytes for torch. On
15 GB of RAM, running both while analysing a song is tight.

## Memory

`MemoryMax=6G` means a runaway analysis is killed rather than the desktop.
Measured headroom: chord recognition on a 285 s song peaked at 1178 MB, so the
cap is roughly five times what a normal song needs.

If analyses start failing with no error, check:

    journalctl -u tunerange.service -n 50
    systemctl show tunerange.service -p MemoryPeak

## Updating

    cd /mnt/external/Projects/tunerange
    git pull
    .venv/bin/pip install -r requirements-dev.txt     # only if deps changed
    sudo systemctl restart tunerange.service

## Optional single Google sign-in

Use a dedicated Singerist Supabase project. Enable Google Auth in Supabase with a dedicated Google OAuth Web client, and add the Supabase callback URL from its Google provider settings to Google’s authorized redirect URIs. Set Supabase Site URL to `https://singerist.com` and add the exact redirect URL `https://singerist.com/auth/callback`. In the private project `.env`, set `SUPABASE_URL`, `SUPABASE_ANON_KEY` (publishable or legacy anon key, never service role), and `SINGERIST_AUTH_ENABLED=1`. Restart `tunerange.service`. Verify sign-in in an actual browser. The Google client secret belongs in Supabase, not the app.

Sign-in is optional and disabled until configured. It creates a 24-hour opaque app session with an HttpOnly Secure cookie. It grants no admin or upload access; user-owned songs and per-user quotas are a separate implementation. Original public playback and browser-local recordings are unchanged.
