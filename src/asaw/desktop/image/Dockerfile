# The desktop an agent may use: a virtual screen, a few office programs and a browser, with NVIDIA NOCA's
# computer and browser controllers as its hands and eyes. It runs with no network, as an ordinary account and on a
# read-only system (src/asaw/desktop/box.py); what is written here is only what the picture of it holds.
#
# NOCA is used for its controllers alone. Its agent, its command line, its terminal controller and NVIDIA OpenShell
# are not installed: planning, permissions, approvals and the record of a run stay with this project.
FROM debian:trixie-slim

RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      python3 python3-venv python3-gi gir1.2-atspi-2.0 at-spi2-core dbus dbus-x11 \
      xvfb openbox wmctrl x11-utils xauth openssl ca-certificates \
      chromium mousepad libreoffice-calc libreoffice-writer libreoffice-gtk3 \
      fonts-dejavu-core fonts-liberation fonts-noto-core \
    && rm -rf /var/lib/apt/lists/*

COPY controllers /opt/noca/controllers
# --system-site-packages: the accessibility bindings (python3-gi) come from the distribution
RUN python3 -m venv --system-site-packages /opt/noca/venv \
    && /opt/noca/venv/bin/pip install --no-cache-dir -r /opt/noca/controllers/requirements.txt \
    && /opt/noca/venv/bin/pip freeze --local > /opt/noca/installed.txt

COPY start.sh screen.sh relay.py adapt.py /opt/desktop/
RUN python3 /opt/desktop/adapt.py /opt/noca/controllers && chmod 755 /opt/desktop/start.sh /opt/desktop/screen.sh
ENTRYPOINT ["/opt/desktop/start.sh"]
