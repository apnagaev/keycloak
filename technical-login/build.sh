#!/bin/sh
# Use the API jars of the target distribution, never shade Keycloak into the provider.
set -eu
cd "$(dirname "$0")"
kc=${1:?Usage: ./build.sh /opt/keycloak [output.jar]}
out=${2:-technical-login.jar}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp=$(printf "%s:" "$kc"/lib/lib/main/*.jar "$kc"/lib/lib/boot/*.jar)
cp=${cp%:}
javac() { java -m jdk.compiler/com.sun.tools.javac.Main -proc:none -source 21 -target 21 -encoding UTF-8 "$@"; }
javac -cp "$cp" -d "$work/classes" src/*.java
javac -cp "$work/classes:$cp" -d "$work/tests" tests/*.java
java -ea -cp "$work/tests:$work/classes:$cp" biz.nagaev.keycloak.registration.Checks
java -m jdk.jartool/sun.tools.jar.Main --create --date=2026-01-01T00:00:00Z --file "$out" -C "$work/classes" . META-INF/services
