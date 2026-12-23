# Connecting to a Spark

[Back to the documentation](README.md)

Everything binds to loopback on the Spark. A small **local gateway** on your own computer does the
rest, so there is no tunnel to open and no token to copy. The apps for Mac and Windows start it; from the project's
folder on a Mac it is

```bash
./open-dashboard.command        # or: PYTHONPATH=src python3 -m asaw.gateway
```

It is the same program on both systems, needs nothing installed (standard-library Python 3.9 or later) and does this:

1. **Finds DGX Sparks.** Sparks this computer already signs in to (NVIDIA Sync writes them into the
   SSH configuration) are recognised by their pinned SSH host key wherever they are on the network;
   new ones that announce themselves are listed too. "Search again" also tries every address on the
   network, and "Add by address" covers a Spark it still cannot see. A Spark added by its address
   is shown by its own name (for example spark-1a2b) once it has been signed in to.
2. **Signs in once.** If a saved key works, nothing is asked. Otherwise the dashboard asks for your
   user name and password on the Spark one time, installs an access key there and forgets the
   password. With **"Set up the AI Workforce on it if it is not there"** ticked (the default), a
   Spark without the app is set up right after the sign-in, with no further question: see below.
3. **Takes care of the API keys.** It reads the Spark's two keys over SSH (creating them the way
   `scripts/bootstrap.sh` does if they are missing), keeps them in the macOS keychain or in
   Windows Credential Manager, opens the tunnel itself and adds the keys to each request on the way to the Spark. The browser gets a
   session cookie that page scripts cannot read. No key is ever in the page, its storage or its
   address.
4. **Starts the system if the Spark was restarted** and shows the
   progress.
5. **Keeps you signed in.** The browser stays signed in for up to 30 days (7 days unused), across
   restarts of the gateway; a dropped connection is found again and reopened by itself.
6. **Restarts the Spark when you ask.** **Restart this Spark…** (in the gear menu, the command
   palette and Spark health) first says what a restart would cut off: runs queued or running and
   background tasks such as a scan or a benchmark; it goes ahead over those only when you tick
   "Stop it and restart anyway". With the password of your account on the Spark, `sudo` checks the
   password and then sets `systemctl reboot` for three seconds later (`systemd-run`); a wrong
   password or an account that is not an administrator changes nothing and says so. The gateway
   then watches the Spark's boot id until it has really started again (also at a new address),
   starts the AI Workforce and the active model as after any restart, and reopens the dashboard.
   It gives up with a message if the Spark is still running after 3 minutes or is not back after
   15. Closing the page meanwhile does not stop any of this.

   **Puts the Spark in a Tailscale network when you ask.** The **Tailscale** page (under System in
   the sidebar) shows whether Tailscale is installed and connected, the network and the Spark's addresses there.
   **Connect to Tailscale…** asks for the auth key you were given (`tskey-auth-…`). If Tailscale is
   missing, the gateway installs it from Tailscale's own package repository (pkgs.tailscale.com),
   the way its install script does, starts its service, and runs `tailscale up` with the key and
   `--operator=<your account>`. That first time needs the password of your account on the Spark,
   for `sudo`; after it, connecting and disconnecting need no password. The key reaches
   `tailscale up` as a file in a private folder that is removed right after (never on a command
   line), and neither the key nor the password is stored or logged. **Disconnect…** either
   disconnects for now (Reconnect needs no key) or leaves the network (`tailscale logout`), and can
   also turn the Tailscale service off. Devices in that network can reach the Spark, for example
   over SSH.

   Ubuntu installs nothing while an earlier system update that was cut off is unfinished ("dpkg was
   interrupted"). The page says so and Connect offers to finish that update first
   (`sudo dpkg --configure -a`), only when you tick it: it can take several minutes, restarts
   Docker (a loaded model stops), and a new kernel or driver in it needs a restart of the Spark.

   If a file `team_ssh_key.pub` with one SSH public key is in the gateway's
   [private folder](installation.md#what-the-app-puts-on-your-computer), Connect and Reconnect also offer, unticked, to let that key log in to your
   account on the Spark. It is added only after the Spark has joined, and every Disconnect removes it first. Without
   that file nothing of this is shown.

   On the Spark itself, the installation puts **Disconnect VPN** on the Desktop of the account it
   runs as (a Spark set up earlier gets it the next time the app starts). A double-click runs
   `scripts/disconnect_vpn.sh` in a terminal window: it removes that extra SSH key, if there
   is one, then disconnects Tailscale (`tailscale down`, so Reconnect needs no key), VPN and WireGuard
   connections of NetworkManager, `wg-quick` tunnels and OpenVPN or ZeroTier services, asks for the
   password only when one of those needs `sudo`, and says what it did and what it could not do. If
   GNOME does not start it, right-click it once and choose Allow Launching. A shortcut you delete
   stays deleted; installing again puts it back.
7. **Updates the app on the Spark when you ask.** See [Updates](updates.md).

## The gateway

Decisions that need an approver (staging, approving, activating, rejecting and rolling back a model, deciding an
approval, deleting a run, allowing a command of the system assistant) are confirmed where they are made. The gateway
attaches the approver key to that one confirmed request only.

```bash
python3 -m asaw.gateway status      # what it is connected to, which browsers are signed in
python3 -m asaw.gateway start       # start it in the background without opening a browser
python3 -m asaw.gateway doctor      # will a first connection work? touches no key
python3 -m asaw.gateway url         # a one-time sign-in link for another browser
python3 -m asaw.gateway stop        # stop it
python3 -m asaw.gateway restart     # stop it and start it again; browsers stay signed in
python3 -m asaw.gateway forget ID   # remove a Spark's saved keys from this computer
python3 -m asaw.gateway erase       # remove everything it keeps on this computer
```

The gateway listens on `http://localhost:8780`, on this computer only, or on the next free port. Its state is in its
[private folder](installation.md#what-the-app-puts-on-your-computer), which only your account can open. No API key is stored there.

What only Windows needs is in `src/asaw/gateway/windows.py`.

**Without the gateway** the dashboard still works the direct way: open a tunnel
(`ssh -N -L 8700:127.0.0.1:8700 my-spark`), open `http://localhost:8700/`
and paste the API token (`grep ASAW_API_TOKEN .env` on the Spark). The page then asks for the
approver token at each such decision.
