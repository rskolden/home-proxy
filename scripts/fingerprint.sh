#!/usr/bin/env bash
# Prints a fingerprint of everything that goes into the image: the program, the Dockerfile and
# the current base image for each platform we build. Same fingerprint = nothing new to publish.
set -euo pipefail
cd "$(dirname "$0")/.."

base=$(awk 'toupper($1) == "FROM" { print $2; exit }' Dockerfile)
manifests=$(docker buildx imagetools inspect "$base" --raw |
  jq -er '[.manifests[] | select(.platform.os == "linux" and (.platform.architecture == "amd64" or .platform.architecture == "arm64")) | .digest]
          | if length == 2 then sort[] else error("expected one amd64 and one arm64 base image") end')

{ sha256sum Dockerfile parking_proxy.py; echo "$manifests"; } | sha256sum | cut -d' ' -f1
