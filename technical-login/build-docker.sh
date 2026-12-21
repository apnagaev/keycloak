#!/bin/sh
# Build from the exact image ID resolved by Ansible. No live container or secrets mounted.
set -eu
cd "$(dirname "$0")"
image=${1:?missing Keycloak image ID}
builder=${2:-eclipse-temurin:21-jdk}
work=$(mktemp -d)
container=
cleanup() {
  if [ -n "$container" ]; then docker rm -v "$container" >/dev/null; fi
  rm -rf "$work"
}
trap cleanup EXIT
mkdir -p "$work/kc/lib/lib" "$work/out"
container=$(docker create "$image")
docker cp "$container:/opt/keycloak/lib/lib/." "$work/kc/lib/lib/"
docker cp "$container:/opt/keycloak/version.txt" "$work/kc/"
cat "$work/kc/version.txt"
worker="$(id -u):$(id -g)"
if [ "$(id -u)" = 0 ]; then
  worker=65534:65534
  chown "$worker" "$work/out"
fi
chmod -R a+rX "$work/kc"
docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
  --user "$worker" --entrypoint /bin/sh --tmpfs /tmp:rw,nosuid,nodev,size=256m \
  -v "$PWD:/src:ro" -v "$work/kc:/kc:ro" -v "$work/out:/output" \
  "$builder" /src/build.sh /kc /output/technical-login.jar
install -m 0644 "$work/out/technical-login.jar" technical-login.jar
