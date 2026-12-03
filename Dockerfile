# syntax=docker/dockerfile:1
ARG DEBIAN=bookworm

FROM debian:${DEBIAN} AS toolchain
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential ca-certificates cmake git \
    libboost-chrono-dev libboost-system-dev libboost-thread-dev libcurl4-openssl-dev libssl-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /build

# Wingxtra forks of the DroneEngage modules, pinned to reviewed commits
FROM toolchain AS de_comm
ARG DE_COMM_REPO=https://github.com/Wingxtra-Aerospace/droneengage_communication.git
ARG DE_COMM_COMMIT=c18c07c97579890f85b7391263499de81175743c
RUN git init -q de_comm && cd de_comm \
    && git fetch -q --depth 1 "$DE_COMM_REPO" "$DE_COMM_COMMIT" && git checkout -q FETCH_HEAD \
    && git submodule update -q --init --recursive --depth 1 \
    && cmake -S . -B build -D CMAKE_BUILD_TYPE=RELEASE && cmake --build build -j"$(nproc)"

FROM toolchain AS de_mavlink
ARG DE_MAVLINK_REPO=https://github.com/Wingxtra-Aerospace/droneengage_mavlink.git
ARG DE_MAVLINK_COMMIT=d17bc5f5f9bee02586401f3cc49c482161077791
RUN git init -q de_mavlink && cd de_mavlink \
    && git fetch -q --depth 1 "$DE_MAVLINK_REPO" "$DE_MAVLINK_COMMIT" && git checkout -q FETCH_HEAD \
    && git submodule update -q --init --recursive --depth 1 \
    && cmake -S . -B build -D CMAKE_BUILD_TYPE=RELEASE && cmake --build build -j"$(nproc)"

# The camera module needs a full WebRTC tree to build, so use DroneEngage's own arm64 release
FROM debian:${DEBIAN} AS camera
ARG TARGETARCH
ARG DE_CAMERA_URL=https://cloud.ardupilot.org/downloads/RPI/48/de_camera_20261012.tar.gz
ARG DE_CAMERA_SHA256=af45636762cb53ec236097ddd0aa0b82895030264ee39a686596a3d53ebc8deb
ADD --checksum=sha256:${DE_CAMERA_SHA256} ${DE_CAMERA_URL} /de_camera.tar.gz
RUN mkdir /de_camera && if [ "$TARGETARCH" = arm64 ]; then tar xzf /de_camera.tar.gz -C /; fi

FROM debian:${DEBIAN}-slim AS runtime
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl python3 v4l-utils \
    libboost-chrono1.74.0 libboost-system1.74.0 libboost-thread1.74.0 libcurl4 libssl3 \
    libjpeg62-turbo libjsoncpp25 libv4l-0 libvpx7 libopus0 libx11-6 libxext6 libxtst6 libxrandr2 libxcomposite1 \
    libxdamage1 libxfixes3 libdrm2 libglib2.0-0 libasound2 libpulse0 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=de_comm /build/de_comm/bin/ /opt/droneengage/de_comm/
COPY --from=de_mavlink /build/de_mavlink/bin/ /opt/droneengage/de_mavlink/
COPY --from=camera /de_camera/ /opt/droneengage/de_camera/
COPY app/ /opt/flightos-droneengage/
ENV DE_DATA_DIR=/data DE_HOME=/opt/droneengage DE_WEB_PORT=8078 PYTHONUNBUFFERED=1

ARG VERSION=0.0.0
ENV DE_EXTENSION_VERSION=${VERSION}
LABEL version="${VERSION}" \
      type="device-integration" \
      tags='["communication","telemetry","video","cloud"]' \
      authors='[{"name":"Wingxtra Aerospace Ltd.","email":"hello@wingxtra.com"}]' \
      company='{"name":"Wingxtra Aerospace Ltd.","about":"DroneEngage cloud link for FlightOS","email":"hello@wingxtra.com"}' \
      readme="https://raw.githubusercontent.com/Wingxtra-Aerospace/flightos-droneengage/main/README.md" \
      links='{"github":"https://github.com/Wingxtra-Aerospace/flightos-droneengage"}' \
      org.opencontainers.image.title="DroneEngage" \
      org.opencontainers.image.description="DroneEngage communicator, MAVLink and camera modules for FlightOS" \
      org.opencontainers.image.source="https://github.com/Wingxtra-Aerospace/flightos-droneengage" \
      permissions='{"ExposedPorts":{"8078/tcp":{}},"HostConfig":{"NetworkMode":"host","Binds":["/usr/blueos/extensions/droneengage:/data","/dev:/dev"],"DeviceCgroupRules":["c 81:* rmw","c 189:* rmw"],"RestartPolicy":{"Name":"unless-stopped"}}}'
EXPOSE 8078
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8078/health || exit 1
CMD ["python3", "/opt/flightos-droneengage/main.py"]
