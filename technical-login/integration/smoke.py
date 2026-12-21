"""Only run from run.sh against the freshly created local servers."""

import getpass
import os
import pathlib
import re
import secrets
import sys
import time

import requests
from bs4 import BeautifulSoup

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import configure  # noqa: E402

url = "http://127.0.0.1:18380"
secret = pathlib.Path("secret").read_text().strip()
admin = requests.Session()


def token():
    tok = requests.post(
        url + "/realms/master/protocol/openid-connect/token",
        data={"client_id": "admin-cli", "username": "admin", "password": secret, "grant_type": "password"},
    ).json()["access_token"]
    admin.headers["Authorization"] = "Bearer " + tok
    return tok


token()
realm = "lab"
root = url + "/admin/realms/" + realm


def req(method, path, **options):
    r = admin.request(method, root + path, **options)

    r.raise_for_status()
    if r.content:
        return r.json()


def get(path):
    return req("GET", path)


def init():
    if admin.get(root).status_code == 404:
        r = admin.post(
            url + "/admin/realms",
            json={
                "realm": realm,
                "enabled": True,
                "registrationAllowed": True,
                "registrationEmailAsUsername": True,
                "loginWithEmailAllowed": True,
                "duplicateEmailsAllowed": False,
                "loginTheme": "keycloak.v2",
                "eventsEnabled": True,
            },
        )
        r.raise_for_status()
        req(
            "POST",
            "/clients",
            json={
                "clientId": "sample",
                "publicClient": True,
                "enabled": True,
                "standardFlowEnabled": True,
                "redirectUris": ["http://127.0.0.1:18780/done"],
            },
        )
    if not get("/components?type=org.keycloak.storage.UserStorageProvider"):
        cfg = {
            "enabled": "true",
            "vendor": "ad",
            "connectionUrl": "ldaps://127.0.0.1:16360",
            "usersDn": "dc=example,dc=org",
            "relativeCreateDn": "OU=Clients",
            "authType": "simple",
            "bindDn": "CN=service,dc=example,dc=org",
            "bindCredential": secret,
            "userObjectClasses": "person, organizationalPerson, user",
            "usernameLDAPAttribute": "sAMAccountName",
            "rdnLDAPAttribute": "cn",
            "uuidLDAPAttribute": "objectGUID",
            "editMode": "WRITABLE",
            "importEnabled": "true",
            "syncRegistrations": "true",
            "useTruststoreSpi": "always",
            "searchScope": "2",
            "connectionPooling": "false",
            "cachePolicy": "NO_CACHE",
            "customUserSearchFilter": "(&(objectCategory=user)(memberOf=cn=registration,ou=Groups,dc=example,dc=org))",
            "validatePasswordPolicy": "true",
            "priority": "0",
        }
        req(
            "POST",
            "/components",
            json={
                "name": "testldap",
                "providerId": "ldap",
                "providerType": "org.keycloak.storage.UserStorageProvider",
                "parentId": get("")["id"],
                "config": {k: [v] for k, v in cfg.items()},
            },
        )


def configure_flow(**changes):
    from argparse import Namespace

    args = Namespace(
        url=url,
        realm=realm,
        ldap="testldap",
        group="registration",
        admin=None,
        state=pathlib.Path("state.json"),
        apply=False,
        rollback=False,
    )
    vars(args).update(changes)
    getpass.getpass = lambda _: token()
    configure.run(args)


def configure_test_cn(provider, mode):
    """Vary the CN mapper only inside the disposable lab realm."""
    mappers = get("/components?parent=" + provider["id"])
    cn = next(m for m in mappers if m["name"] == "username-cn")
    path = "/components/" + cn["id"]
    if mode == "read-only":
        cn["config"]["read.only"] = ["true"]
        req("PUT", path, json=cn)
    elif mode == "full-name":
        req("DELETE", path)
        req(
            "POST",
            "/components",
            json={
                "name": "full name",
                "providerId": "full-name-ldap-mapper",
                "providerType": cn["providerType"],
                "parentId": provider["id"],
                "config": {
                    "ldap.full.name.attribute": ["cn"],
                    "read.only": ["false"],
                    "write.only": ["false"],
                },
            },
        )
    else:
        assert mode == "username"


def page(session, action, selector):
    resp = session.get(
        f"{url}/realms/{realm}/protocol/openid-connect/" + action,
        params={
            "client_id": "sample",
            "redirect_uri": "http://127.0.0.1:18780/done",
            "response_type": "code",
            "scope": "openid",
        },
    )
    resp.raise_for_status()
    # requests lacks browsers' secure-context exception for the local HTTP loopback.
    for cookie in session.cookies:
        cookie.secure = False
    return BeautifulSoup(resp.content, "html.parser").select_one(selector)


def auth(addr, pwd):
    with requests.Session() as s:
        form = page(s, "auth", "#kc-form-login")
        response = s.post(form["action"], data={"username": addr, "password": pwd}, allow_redirects=False)
        assert response.status_code == 302 and "code=" in response.headers["Location"]


def register(addr, pwd, bad=False, duplicate=False):
    with requests.Session() as s:
        form = page(s, "registrations", "#kc-register-form")
        assert form.select_one('input[name="email"]') and form.select_one('input[name="password"]')
        assert not form.select_one('input[name="username"]')
        data = {
            "email": addr,
            "firstName": "Example",
            "lastName": "Customer",
            "password": pwd,
            "password-confirm": ("invalid" if bad else pwd),
            "username": "untrusted",
            "user.attributes.username": "override",
        }
        response = s.post(form["action"], data=data, allow_redirects=False)
        if bad or duplicate:
            assert response.status_code == 200 and "kc-register-form" in response.text
            assert 'name="username"' not in response.text
            return
        assert response.status_code == 302 and "code=" in response.headers["Location"]


def run():
    init()
    provider = get("/components?type=org.keycloak.storage.UserStorageProvider")[0]
    mode = os.getenv("TEST_CN_MAPPING", "username")
    configure_test_cn(provider, mode)
    path = "/components?parent=" + provider["id"]
    mappings = get(path)
    initial = configure.read_settings(get(""))
    configure_flow()
    assert configure.read_settings(get("")) == initial
    configure_flow(apply=True)
    configure_flow(apply=True)
    addr = "very.long.registration.address@example.org"
    pwd = secrets.token_urlsafe(18) + "4!"
    register(addr, pwd, bad=True)
    assert not get("/users?email=" + addr)
    register(addr, pwd)
    auth(addr, pwd)
    register(addr, pwd, duplicate=True)
    users = get("/users?email=" + addr)
    assert len(users) == 1
    user = users[0]
    name = user["username"]
    assert re.fullmatch("cl_[0-9a-f]{16}", name)
    time.sleep(1.1)
    entries = pathlib.Path("ldap-check.txt").read_text().lower()
    assert entries.count("samaccountname:") == 1
    cn = "example customer" if mode == "full-name" else name
    for field in (
        "samaccountname: " + name,
        "mail: " + addr,
        "userprincipalname: " + name + "@example.org",
        "memberof: cn=registration,ou=groups,dc=example,dc=org",
        "dn: cn=" + cn + ",ou=clients,",
        "member: cn=" + cn + ",ou=clients,",
    ):
        assert field in entries, field
    sync = req("POST", "/user-storage/" + provider["id"] + "/sync?action=triggerFullSync")
    assert sync["failed"] == 0 and sync["updated"] == 1
    synced = get("/users?email=" + addr)[0]
    assert synced["id"] == user["id"] and synced["username"] == name
    assert synced["firstName"] == "Example" and synced["lastName"] == "Customer"
    auth(addr, pwd)
    configure_flow(rollback=True)
    assert configure.read_settings(get("")) == initial
    configure_flow(apply=True)
    auth(addr, pwd)
    assert {m["id"]: m for m in get(path)} == {m["id"]: m for m in mappings}
    print(
        f"PASS: CN={mode}, registration, duplicate, confirmation, UPN, membership, email login, sync and rollback"
    )


if __name__ == "__main__":
    run()
