# syntax=docker/dockerfile:1
# Mac-only Linux build/test tool. The export stage produces native Linux
# artifacts; none of these stages is a supported emulator runtime.
FROM --platform=$BUILDPLATFORM debian:trixie-slim AS source
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl patch python3
WORKDIR /src
COPY scripts/runtime/prepare.py scripts/runtime/
RUN python3 scripts/runtime/prepare.py /qemu && rm /qemu/qemu-10.1.0.tar.xz

FROM rust:1.96.1-trixie AS qemu
ARG BUILD_JOBS=6
ARG QEMU_VNC=on
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential clang libavcodec-dev libavdevice-dev libavformat-dev libavutil-dev libswscale-dev libfdt-dev libglib2.0-dev \
    libjpeg-dev libpixman-1-dev libpulse-dev libusbredirparser-dev llvm meson ninja-build pkgconf python3-venv zlib1g-dev \
    && rustup target add armv7r-none-eabi
WORKDIR /src
COPY --from=source /qemu /qemu
COPY scripts/runtime/build.py scripts/runtime/apply_*.py scripts/runtime/
COPY scripts/toolchain.py scripts/
COPY runtime/qemu/ runtime/qemu/
COPY runtime/bootstub/ runtime/bootstub/
RUN case "$QEMU_VNC" in on) vnc=--vnc ;; off) vnc=--no-vnc ;; *) exit 2 ;; esac \
    && (python3 scripts/runtime/build.py /qemu --jobs "$BUILD_JOBS" "$vnc" \
        || { tail -n 100 /qemu/configure.log /qemu/qemu-build.log 2>/dev/null; exit 1; })

FROM swift:6.2.4-bookworm AS supervisor
ARG BUILD_JOBS=6
RUN apt-get update && apt-get install -y --no-install-recommends libarchive-dev libssl-dev libusb-1.0-0-dev libusbredirhost-dev libusbredirparser-dev pkgconf
WORKDIR /src
COPY supervisor/Package.swift supervisor/Package.resolved ./
COPY supervisor/Sources/CFirmware/ Sources/CFirmware/
COPY supervisor/Sources/CLinux/ Sources/CLinux/
COPY supervisor/Sources/CUSBRedir/ Sources/CUSBRedir/
COPY supervisor/Sources/Gen5WControl/ Sources/Gen5WControl/
COPY supervisor/Sources/Gen5WCore/ Sources/Gen5WCore/
COPY supervisor/Sources/Gen5WRemote/ Sources/Gen5WRemote/
COPY supervisor/Sources/Gen5WLinux/ Sources/Gen5WLinux/
COPY supervisor/Tests/Gen5WCoreTests/ Tests/Gen5WCoreTests/
RUN swift test -j "$BUILD_JOBS" \
    && swift build -c release --product gen5w -j "$BUILD_JOBS" -Xlinker -rpath -Xlinker '$ORIGIN/../lib/gen5w' \
    && mkdir -p /out/bin /out/lib/gen5w /out/share/doc/swift \
    && cp .build/release/gen5w /out/bin/ \
    && cp /usr/share/swift/LICENSE.txt /out/share/doc/swift/ \
    && cp .build/checkouts/swift-crypto/LICENSE.txt /out/share/doc/swift/swift-crypto.txt \
    && cp .build/checkouts/swift-asn1/LICENSE.txt /out/share/doc/swift/swift-asn1.txt \
    && cp .build/checkouts/Yams/LICENSE /out/share/doc/swift/Yams.txt \
    && ldd /out/bin/gen5w | awk '$3 ~ "^/usr/lib/swift/" {print $3}' | xargs -r cp -L -t /out/lib/gen5w

FROM rust:1.96.1-trixie AS micom
ARG BUILD_JOBS=6
WORKDIR /src
COPY runtime/micom/ ./
RUN cargo test --locked --release --jobs "$BUILD_JOBS" \
    && cargo build --locked --release --jobs "$BUILD_JOBS"

FROM debian:trixie-slim AS host-runtime
RUN apt-get update && apt-get install -y --no-install-recommends \
    e2fsprogs libarchive13t64 libavcodec61 libavdevice61 libavformat61 libavutil59 libswscale8 libfdt1 libglib2.0-0t64 \
    libjpeg62-turbo libpixman-1-0 libpulse0 libssl3t64 libstdc++6 libusb-1.0-0 libusbredirhost1t64 libusbredirparser1t64 zlib1g \
    && rm -rf /var/lib/apt/lists/*
COPY --from=qemu /qemu/build/qemu-system-aarch64 /qemu/build/qemu-img /qemu/build/qemu-io /qemu/build/bootrom_r5.bin /opt/gen5w/bin/
COPY --from=qemu /qemu/build/bootstub-manifest.json /opt/gen5w/share/gen5w/
COPY runtime/bootstub/COPYING /opt/gen5w/share/doc/gen5w-bootstub/
COPY --from=qemu /qemu/source/pc-bios/keymaps /opt/gen5w/share/qemu/keymaps
COPY --from=qemu /qemu/build-manifest.json /opt/gen5w/share/gen5w/
COPY --from=qemu /qemu/source/LICENSE /qemu/source/COPYING /qemu/source/COPYING.LIB /opt/gen5w/share/doc/qemu/
COPY --from=supervisor /out/ /opt/gen5w/
COPY --from=micom /src/target/release/gen5w-micom /opt/gen5w/bin/
COPY runtime/micom/LICENSE-Icicle-* runtime/micom/spec/LICENSE-Ghidra /opt/gen5w/share/doc/gen5w-micom/
ENV PATH=/opt/gen5w/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
RUN gen5w --help

FROM host-runtime AS host-test
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential openssl python3 python3-cryptography \
    && rm -rf /var/lib/apt/lists/*
ENV PYTHONDONTWRITEBYTECODE=1
WORKDIR /src
COPY scripts/ scripts/
COPY tests/ tests/
COPY runtime/qemu/ runtime/qemu/
COPY supervisor/linux/smoke.sh supervisor/linux/smoke_firmware.py supervisor/linux/
RUN python3 -m unittest discover -s tests -p 'test_*.py' \
    && supervisor/linux/smoke.sh \
    && python3 tests/qemu/test_camera.py /opt/gen5w/bin/qemu-system-aarch64 /tmp/gen5w-camera-test \
    && python3 tests/qemu/test_shared_supervisor.py /opt/gen5w/bin/gen5w /opt/gen5w/bin

FROM scratch AS export
COPY --from=host-test /opt/gen5w/ /
