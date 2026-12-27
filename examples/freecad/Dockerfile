ARG BASE_IMAGE=snapweave-osworld-rootfs:local
FROM cube-sandbox-cn.tencentcloudcr.com/cube-sandbox/sandbox-code@sha256:743d264fad8c9dc9a49f07e931166d24d025363360ae770ca4b70e3f19540944 AS cube
FROM ${BASE_IMAGE}

USER root
ENV DEBIAN_FRONTEND=noninteractive
# Xvfb supplies the display normally provided by the QEMU desktop device.
RUN apt-get -o Dir::Etc::sourceparts=- update \
 && apt-get -o Dir::Etc::sourceparts=- install -y --no-install-recommends \
      freecad xvfb x11-utils \
 && rm -rf /var/lib/apt/lists/*
COPY --from=cube /usr/bin/envd /usr/bin/envd
COPY start-desktop.sh /usr/local/bin/cube-desktop-start
RUN chmod 755 /usr/bin/envd /usr/local/bin/cube-desktop-start
ENV DISPLAY=:0 HOME=/home/user XDG_RUNTIME_DIR=/run/user/1000 \
    DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus
ENTRYPOINT ["/usr/local/bin/cube-desktop-start"]
