# syntax=docker/dockerfile:1
#
# Sandbox base image, Node.js (SPEC §9.3). Build one major per image:
#
#   docker build --build-arg NODE_MAJOR=20 -t mpilot/node:20 images/node
#
# Every FROM line is pinned by the digest of the multi-arch image index, looked up from the
# registry (`docker buildx imagetools inspect <tag>`) on 2026-11-21; never typed from memory.
# To refresh a pin, re-run that command for its tag and replace the digest here and in
# images/digests.lock (P2-07). BuildKit pulls only the stage NODE_MAJOR selects.
ARG NODE_MAJOR=22

FROM node:18-bookworm-slim@sha256:f9ab18e354e6855ae56ef2b290dd225c1e51a564f87584b9bd21dd651838830e AS base-18
FROM node:20-bookworm-slim@sha256:2cf067cfed83d5ea958367df9f966191a942351a2df77d6f0193e162b5febfc0 AS base-20
FROM node:22-bookworm-slim@sha256:e9f565d32859f0cbfb52125eafe8be39390f24dac302dc3cdf566e8ba3ab21ee AS base-22

FROM base-${NODE_MAJOR} AS final

# tree-sitter CLI: a pinned GitHub release binary, checked against its published SHA-256.
# (Image builds may reach GitHub release tarballs; running containers never do.)
ARG TARGETARCH
ARG TREE_SITTER_VERSION=v0.25.10
ARG TREE_SITTER_SHA256_AMD64=8283ddba69253c698f6e987ba0e2f9285e079c8db4d36ebe1394b5bb3a0ebdfd
ARG TREE_SITTER_SHA256_ARM64=07fbff8ae0eeb0d3e496e14fc1a30dcc730cc2c97d70e601e5357f2e51958af5

# Package managers (P2-07): npm and yarn classic ship with the base image; pnpm is installed
# here at a pinned version so a work container with no network can still run it. A repo's own
# yarn berry (.yarn/releases via .yarnrc.yml) installs in the work container; the ones here, the
# last of each major version on npm, are for the fetch (P2-22g), which runs nothing of the repo.
# `yarn` is a script of ours: for a repo that has corepack download its yarn it starts the one the
# fetch has put into the package cache (P2-22j). pnpm must not try to download
# a different version named by a repo's `packageManager` field, which would fail offline.
ARG PNPM_VERSION=10.34.9
ARG YARN2_VERSION=2.4.2
ARG YARN2_SHA256=7790fe7edbdbc694fce37930914b3450d9454baf2934a906868ef2be7f3cb801
ARG YARN3_VERSION=3.8.7
ARG YARN3_SHA256=fc06b5df6ee5f43580f7b786cf4bdfcd6de4108827ba7cf85776608b3ab34207
ARG YARN4_VERSION=4.19.0
ARG YARN4_SHA256=96a5c3ec72472c44e16042caded154ad4c5cf267ab42ed337a9aa1f501a4f735
ENV npm_config_manage_package_manager_versions=false

# The sandbox user's uid must equal the host user's uid (§9.3); the driver also passes
# --user uid:gid at run time, so this build arg only has to match for a clean /workspace owner.
ARG SANDBOX_UID=1000
ARG SANDBOX_GID=1000

RUN set -eux; \
    case "${TARGETARCH:-amd64}" in \
        amd64) ts_arch=x64;   ts_sha="${TREE_SITTER_SHA256_AMD64}" ;; \
        arm64) ts_arch=arm64; ts_sha="${TREE_SITTER_SHA256_ARM64}" ;; \
        *) echo "unsupported architecture: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl git ripgrep; \
    curl -fsSL --retry 3 -o /tmp/tree-sitter.gz \
        "https://github.com/tree-sitter/tree-sitter/releases/download/${TREE_SITTER_VERSION}/tree-sitter-linux-${ts_arch}.gz"; \
    echo "${ts_sha}  /tmp/tree-sitter.gz" | sha256sum -c -; \
    gunzip -c /tmp/tree-sitter.gz > /usr/local/bin/tree-sitter; \
    chmod 0755 /usr/local/bin/tree-sitter; \
    rm -f /tmp/tree-sitter.gz; \
    mkdir /opt/yarn-berry; \
    for yarn in "2 ${YARN2_VERSION} ${YARN2_SHA256}" "3 ${YARN3_VERSION} ${YARN3_SHA256}" \
            "4 ${YARN4_VERSION} ${YARN4_SHA256}"; do \
        set -- $yarn; \
        curl -fsSL --retry 3 -o /tmp/yarn.tgz \
            "https://registry.npmjs.org/@yarnpkg/cli-dist/-/cli-dist-$2.tgz"; \
        echo "$3  /tmp/yarn.tgz" | sha256sum -c -; \
        tar -xzOf /tmp/yarn.tgz package/bin/yarn.js > "/opt/yarn-berry/$1.js"; \
        rm -f /tmp/yarn.tgz; \
    done; \
    apt-get purge -y --auto-remove curl; \
    rm -rf /var/lib/apt/lists/*; \
    npm install --global --no-audit --no-fund "pnpm@${PNPM_VERSION}"; \
    npm cache clean --force; \
    rm -rf /root/.npm; \
    # The official node image ships a `node` user at uid 1000; replace it with the sandbox user.
    userdel -r node; \
    groupadd --gid "${SANDBOX_GID}" sandbox; \
    useradd --uid "${SANDBOX_UID}" --gid "${SANDBOX_GID}" --no-create-home \
        --home-dir /tmp --shell /bin/bash sandbox; \
    mkdir /workspace; \
    chown "${SANDBOX_UID}:${SANDBOX_GID}" /workspace

# Over the links of the base image, which lead to yarn classic.
RUN rm /usr/local/bin/yarn /usr/local/bin/yarnpkg
COPY --chmod=0555 yarn.js /usr/local/bin/yarn
COPY --chmod=0555 yarn.js /usr/local/bin/yarnpkg

USER sandbox
WORKDIR /workspace
CMD ["sleep", "infinity"]
