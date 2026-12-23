#!/bin/bash
# Local, isolated smoke test using a clean Keycloak distribution and UnboundID.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
dist=$(realpath "${1:?Keycloak distribution ZIP}")
sdk=$(realpath "${2:?UnboundID LDAP SDK JAR}")
work=$(mktemp -d)
cleanup() {
  if [[ -n ${keycloak_pid:-} ]]; then kill "$keycloak_pid" || true; fi
  if [[ -n ${ldap_pid:-} ]]; then kill "$ldap_pid" || true; fi
  wait || true
  rm -rf "$work"
}
trap cleanup EXIT
umask 077
cd "$work"
unzip -q "$dist"
kc=$(realpath keycloak-*)
sh "$here/../build.sh" "$kc" "$kc/providers/technical-login.jar"
python3 -c 'import secrets; print(secrets.token_hex(24))' >secret
keytool -genkeypair -alias ldap -keyalg RSA -keysize 2048 -validity 1 -dname CN=localhost \
    -ext 'SAN=IP:127.0.0.1,DNS:localhost' -keystore ldap.p12 -storetype PKCS12 -storepass:file secret
keytool -exportcert -alias ldap -keystore ldap.p12 -storepass:file secret -file ldap.crt -rfc
java -XX:TieredStopAtLevel=1 --class-path "$sdk" "$here/TestDirectory.java" >ad.log 2>&1 &
ldap_pid=$!
# Limit resource use of the temporary dev server. No production config is imported.
JAVA_OPTS_APPEND="-XX:ActiveProcessorCount=3 -XX:TieredStopAtLevel=1 -Xmx768m" \
KC_BOOTSTRAP_ADMIN_USERNAME=admin KC_BOOTSTRAP_ADMIN_PASSWORD=$(cat secret) KC_TRUSTSTORE_PATHS="$work/ldap.crt" \
    "$kc/bin/kc.sh" start-dev --http-host=127.0.0.1 --http-port=18380 --db=dev-mem >server.log 2>&1 &
keycloak_pid=$!
for i in {1..100}; do
    kill -0 "$ldap_pid" "$keycloak_pid"
    if grep -q '^Ready' ad.log && grep -q 'Listening on: http://127.0.0.1:18380' server.log; then
        python3 "$here/smoke.py" || { tail -n 40 server.log; exit 1; }
        exit 0
    fi
    sleep 1
done
echo 'Test servers did not start' >&2
exit 1
