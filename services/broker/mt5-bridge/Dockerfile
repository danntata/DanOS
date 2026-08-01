# MT5 bridge: MetaTrader 5 under Wine, exposed over RPyC.
#
#   DanOS (Linux) ──RPyC 18812──► [ Wine │ Python-for-Windows │ MetaTrader5 ]
#
# THIS CONTAINER IS THE RISKIEST THING IN DANOS. A Windows GUI application, under
# an emulation layer, driven over a socket, with no published production track
# record. It gets a 10-day proving window from the moment it first authenticates
# against the real IC Markets demo. If it does not hold, FX and metals route
# through IBKR and this directory is DELETED rather than nursed.
#
# ONE CONTAINER, ONE ACCOUNT. mt5.login() mutates the terminal's active account
# globally, so a shared terminal can fill an order on the wrong account. Running
# a second account means running a second container - never a second login.
#
# The terminal needs an X server even headless, hence Xvfb. noVNC is included
# because the FIRST login must be done by a human: MT5 shows a dialog, and
# AutoTrading has to be enabled by hand once.

# x86_64 ONLY. Wine on arm64 targets ARM Windows binaries; MT5 ships x86_64.
FROM --platform=linux/amd64 debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    WINEPREFIX=/wine \
    WINEDEBUG=-all \
    DISPLAY=:99 \
    PYTHONUNBUFFERED=1

RUN dpkg --add-architecture i386 && apt-get update && apt-get install -y --no-install-recommends \
        wine wine32 wine64 \
        xvfb x11vnc novnc websockify \
        xdotool \
        ca-certificates curl wget \
        procps \
        # python3 is used only to unzip the Windows Python (no `unzip` in the
        # image) and is never the interpreter that talks to MetaTrader.
        python3-minimal \
    && rm -rf /var/lib/apt/lists/*

# Python FOR WINDOWS, inside the Wine prefix. The MetaTrader5 package is a
# Windows-only IPC client - a Linux Python cannot import it, which is the whole
# reason this container exists.
#
# THE EMBEDDABLE ZIP, NOT THE .exe INSTALLER. The official installer is a
# bootstrapper that shells out to msiexec and wants elevation; under Wine it
# exits 1 IMMEDIATELY, printing nothing at all. The entrypoint then waited five
# minutes for a file that was never going to appear and blamed emulation. The
# zip is just files, so there is nothing to fail.
ARG PYTHON_WIN_VERSION=3.11.9
RUN wget -q "https://www.python.org/ftp/python/${PYTHON_WIN_VERSION}/python-${PYTHON_WIN_VERSION}-embed-amd64.zip" \
      -O /tmp/python-embed.zip \
 && wget -q https://bootstrap.pypa.io/get-pip.py -O /tmp/get-pip.py

COPY services/broker/mt5-bridge/entrypoint.sh /entrypoint.sh
COPY services/broker/mt5-bridge/rpyc_server.py /opt/rpyc_server.py
COPY services/broker/mt5-bridge/bridge_server.py /opt/bridge_server.py
RUN chmod +x /entrypoint.sh

# 18812 RPyC (bound to the compose network only, never published)
# 6080  noVNC, for the one-time manual login and enabling AutoTrading
EXPOSE 18812 6080

VOLUME ["/wine", "/config"]

HEALTHCHECK --interval=30s --timeout=10s --start-period=180s --retries=3 \
    CMD /entrypoint.sh healthcheck || exit 1

ENTRYPOINT ["/entrypoint.sh"]
CMD ["serve"]
