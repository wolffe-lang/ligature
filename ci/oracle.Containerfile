FROM docker.io/library/ubuntu:24.04@sha256:534baea6a22c03a63003dbc8dbe78fe34bc0d7e595d9a9dc9834884ff530eb55
# Binary packages only. No linker, binutils or libc source is fetched/built.
# Every package is Ubuntu's as all four noble apt pockets stood in the snapshot archive at
# 20261125T000000Z; a live archive retires pins. The image fetches nothing: it is built with
# no network. Every .deb it installs is a file of oracle-inputs.lock, which names each by its
# size and SHA512 from Ubuntu's signed Packages index; ci/oracle-inputs fetches them into
# inputs/debs/ first (the Actions cache, the archive's pool, Launchpad's librarian or the
# snapshot) and takes no other bytes. The packages asked for were: build-essential=12.10ubuntu1
# binutils=2.42-4ubuntu2.10 lld-17=1:17.0.6-9ubuntu1 clang-17=1:17.0.6-9ubuntu1
# musl-dev=1.2.4-2 musl-tools=1.2.4-2 ca-certificates curl python3.
COPY inputs/debs/ /pins/debs/
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends /pins/debs/*.deb && rm -rf /var/lib/apt/lists/* /pins
RUN ln -s /usr/bin/ld.lld-17 /usr/local/bin/ld.lld
ENV LC_ALL=C CARGO_INCREMENTAL=0 WOLF_CLANG=/usr/bin/clang-17
WORKDIR /work
