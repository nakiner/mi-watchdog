FROM python:3.13-alpine

# python-miio  : local LAN control of the Xiaomi plug (miio protocol, UDP 54321)
# pyghmi       : pure-python IPMI 2.0/RMCP+ client for the Supermicro BMC
# alpine's busybox already provides `ping`, used by the watchdog's host check
# netifaces (direct dep of python-miio 0.5.12) has no wheels and its 2017 C code
# trips GCC 14's int-conversion *error* on musl -> downgrade that one check to a
# warning via CFLAGS. Build tools are needed at pip time only, then dropped.
RUN apk add --no-cache --virtual .build-deps gcc musl-dev linux-headers \
 && CFLAGS="-Wno-error=int-conversion" pip install --no-cache-dir \
      python-miio==0.5.12 pyghmi==1.6.19 \
 && apk del .build-deps

COPY mi-plug-watchdog.py /usr/local/bin/mi-plug-watchdog.py

# Persisted cooldown state (WATCHDOG_STATE_FILE): keep /data across restarts.
RUN mkdir -p /data
VOLUME /data

# All configuration is passed via WATCHDOG_* env vars (see the script's --help).
ENTRYPOINT ["python", "/usr/local/bin/mi-plug-watchdog.py"]
