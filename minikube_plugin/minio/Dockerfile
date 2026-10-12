# Build our own MinIO image from source, pinned to a tag we previously ran.
#
# MinIO archived github.com/minio/minio and stopped serving anonymous pulls of `minio/minio` from
# every public registry (Docker Hub AND quay.io both return 401 for any tag, including :latest) in
# their mid-2025 licensing retreat. The prebuilt community image is simply gone. The server source
# is still AGPLv3, so we fork it (YmerFlow/minio) and compile it ourselves — depending only on
# public Go/Alpine/git infra at build time, nothing MinIO controls.
#
# The pinned tag below MUST match the tag in MINIO_IMAGE (storage_protocol.py); they are the same
# version (RELEASE.2025-09-07T16-13-09Z, the one prod has been running). Bump both together.
FROM golang:1.24-alpine AS build
RUN apk add --no-cache git
RUN git clone --depth 1 --branch RELEASE.2025-09-07T16-13-09Z \
      https://github.com/YmerFlow/minio /src
WORKDIR /src
# Invoke `go build` directly (the flags the Makefile's `build:` target uses) rather than `make`,
# which depends on lint/check prereqs we neither have nor want in the builder. CGO_ENABLED=0 gives
# a fully static binary, so the runtime stage can be a bare Alpine. The embedded version string is
# cosmetic (MinIO runs fine without the Makefile's ldflags), so we skip it.
RUN CGO_ENABLED=0 go build -tags kqueue -trimpath -o /minio .

FROM alpine:3.20
RUN apk add --no-cache ca-certificates
COPY --from=build /minio /usr/bin/minio
# The Deployment runs the container with args `server /data ...`; MinIO's entrypoint prepends
# `minio` to those, so we keep their script as ENTRYPOINT rather than exec'ing minio directly.
COPY --from=build /src/dockerscripts/docker-entrypoint.sh /usr/bin/docker-entrypoint.sh
RUN chmod +x /usr/bin/docker-entrypoint.sh
ENTRYPOINT ["/usr/bin/docker-entrypoint.sh"]
VOLUME ["/data"]
CMD ["minio"]
