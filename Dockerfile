FROM debian:bookworm-slim AS build
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential ca-certificates cmake git libattr1-dev libbz2-dev libfuse3-dev python3-dev python3-pip zlib1g-dev

COPY patches /src/patches
RUN git clone https://github.com/0x09/hfsfuse /src/hfsfuse \
    && cd /src/hfsfuse \
    && git checkout -q ce2a8b2af544ab5ab06f77614f059cc5a58393d0 \
    && git apply /src/patches/hfsfuse-lzvn-slack.patch \
    && make install PREFIX=/usr/local

RUN git clone https://github.com/sgan81/apfs-fuse /src/apfs-fuse \
    && cd /src/apfs-fuse \
    && git checkout -q 66b86bd525e8cb90f9012543be89b1f092b75cf3 \
    && git apply /src/patches/apfs-fuse-xattr-slices.patch \
    && git submodule update --init \
    && cmake -B build \
    && cmake --build build --parallel --target apfs-fuse apfsutil \
    && install build/apfs-fuse build/apfsutil /usr/local/bin/

# from PyPI, so that the import names are the ones pip users get (Debian renames them)
RUN pip install --break-system-packages \
    fusepy==3.0.1 libfmos-python==20260520 libfshfs-python==20260922 pycryptodome==3.23.0

FROM debian:bookworm-slim
# libfuse2 is for fusepy, fuse3 for hfsfuse and apfs-fuse
RUN apt-get update && apt-get install -y --no-install-recommends \
    attr fuse3 libbz2-1.0 libfuse2 python3 python3-pytest zlib1g \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /usr/local/bin/ /usr/local/bin/
COPY --from=build /usr/local/lib/python3.11/dist-packages/ /usr/local/lib/python3.11/dist-packages/
COPY tmreader /opt/tm-reader/tmreader
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/opt/tm-reader
ENTRYPOINT ["python3", "-m", "tmreader.cli"]
