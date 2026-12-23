#!/usr/bin/env python3
"""Check, activate or roll back the registration flow. Python 3.9+, stdlib only."""

import argparse
import getpass
import json
import os
import re
import secrets
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

PLUGIN = "technical-login-registration"
BUILTIN = "registration-user-creation"
USER_ATTRIBUTE = "user-attribute-ldap-mapper"
FULL_NAME = "full-name-ldap-mapper"
FLAGS = {
    "registrationEmailAsUsername": False,
    "loginWithEmailAllowed": True,
    "duplicateEmailsAllowed": False,
    "editUsernameAllowed": False,
}


def check(ok, reason):
    if not ok:
        raise SystemExit(reason)


def one(items, reason):
    items = list(items)
    check(len(items) == 1, reason)
    return items[0]


def enc(text):
    return quote(text, safe="")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Admin:
    def __init__(self, args):
        self.opener = build_opener(NoRedirect())
        self.base = args.url.rstrip("/")
        url = urlsplit(self.base)
        check(
            url.hostname
            and not (url.username or url.password or url.query or url.fragment)
            and (
                url.scheme == "https" or (url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1"))
            ),
            "Нужен HTTPS URL Keycloak",
        )
        self.root = self.base + "/admin/realms/" + enc(args.realm)
        if args.admin:
            form = {
                "client_id": "admin-cli",
                "grant_type": "password",
                "username": args.admin,
                "password": getpass.getpass("Пароль администратора master: "),
            }
            if args.otp:
                form["totp"] = getpass.getpass("OTP: ")
            req = Request(
                self.base + "/realms/master/protocol/openid-connect/token", urlencode(form).encode()
            )
            self.token = self.send(req)["access_token"]
        else:
            self.token = getpass.getpass("Access token администратора: ").strip()

    def send(self, request):
        with self.opener.open(request, timeout=30) as response:
            data = response.read()
            return json.loads(data) if data else None

    def __call__(self, path="", method="GET", data=None):
        body = json.dumps(data).encode() if data is not None else None
        return self.send(
            Request(
                self.root + path,
                body,
                method=method,
                headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"},
            )
        )

    def executions(self, alias):
        return self("/authentication/flows/" + enc(alias) + "/executions")


def read_settings(realm):
    return {k: realm[k] for k in ["registrationFlow", *FLAGS]}


def attr(component, key, fallback=""):
    return (component["config"].get(key) or [fallback])[0]


def check_mappers(mappers):
    # Report only mapping metadata. Never dump a component, its defaults or credentials.
    by_target = {}
    delayed = []
    for mapper in mappers:
        kind = mapper["providerId"]
        if kind == USER_ATTRIBUTE:
            target = attr(mapper, "ldap.attribute")
            source = attr(mapper, "user.model.attribute")
            if (
                source.lower() != "username"
                and attr(mapper, "is.mandatory.in.ldap").lower() == "true"
                and attr(mapper, "attribute.force.default", "true").lower() == "false"
                and not attr(mapper, "attribute.default.value").strip()
            ):
                delayed.append(target)
        elif kind == FULL_NAME:
            target = attr(mapper, "ldap.full.name.attribute", "cn")
            source = "Full Name"
        elif kind == "hardcoded-ldap-attribute-mapper":
            target = attr(mapper, "ldap.attribute.name")
            source = "Hardcoded"
        else:
            continue
        by_target.setdefault(target.lower(), []).append(mapper)
        if target.lower() in ("samaccountname", "cn", "mail", "userprincipalname"):
            print(f"LDAP {source} → {target} • {kind} • read.only={attr(mapper, 'read.only', 'false')}")

    def unique(target):
        matches = by_target.get(target.lower(), [])
        check(matches, f"Нет маппера для {target}. Проверьте LDAP → Mappers.")
        return one(matches, f"Несколько мапперов для {target}. Проверьте конфликт в LDAP → Mappers.")

    def maps_from(mapper, model):
        return (
            mapper["providerId"] == USER_ATTRIBUTE
            and attr(mapper, "user.model.attribute").lower() == model
            and attr(mapper, "is.binary.attribute", "false").lower() == "false"
        )

    def writable(mapper):
        return attr(mapper, "read.only", "false").lower() == "false"

    for model, target in [("username", "sAMAccountName"), ("email", "mail")]:
        mapper = unique(target)
        check(maps_from(mapper, model) and writable(mapper), f"Нет доступного для записи {model} → {target}")

    cn = unique("cn")
    if maps_from(cn, "username"):
        # Keycloak includes read-only attributes on LDAP ADD, but skips them on UPDATE.
        print("LDAP cn при создании совпадает с техническим логином.")
        return
    check(
        cn["providerId"] == FULL_NAME and writable(cn),
        "Для cn нужен username → cn или доступный для записи Full Name → cn.",
    )
    # Full Name falls back to username only while the profile has no first/last name.
    # A deferred LDAP ADD might skip that initial DN, which Directory.finish verifies.
    check(
        not delayed,
        "Full Name → cn несовместим с отложенным созданием записи. Проверьте обязательные атрибуты "
        + ", ".join(delayed),
    )
    print("LDAP Full Name → cn. После создания Keycloak может переименовать CN по имени и фамилии.")
    print("Проверьте право переименования в OU=Clients. Логином остаётся sAMAccountName.")


def settings(api, realm, args):
    providers = api("/components?type=org.keycloak.storage.UserStorageProvider")

    ldap = one(
        (
            p
            for p in providers
            if p["providerId"] == "ldap"
            and attr(p, "enabled", "true") == "true"
            and attr(p, "syncRegistrations") == "true"
            and attr(p, "editMode") == "WRITABLE"
        ),
        "Ожидался один LDAP с WRITABLE и Sync Registrations",
    )
    check(ldap["name"] == args.ldap and ldap["parentId"] == realm["id"], "Другой провайдер регистрации")
    for key, expected in {
        "vendor": "ad",
        "usernameLDAPAttribute": "sAMAccountName",
        "rdnLDAPAttribute": "cn",
        "uuidLDAPAttribute": "objectGUID",
        "importEnabled": "true",
    }.items():
        check(attr(ldap, key).lower() == expected.lower(), "Проверьте LDAP " + key)
    check(attr(ldap, "connectionUrl").lower().startswith("ldaps://"), "Нужен LDAPS")
    base = attr(ldap, "usersDn")
    check(
        re.fullmatch(r"(?i)DC=[a-z0-9-]+(?:,DC=[a-z0-9-]+)+", base),
        "Users DN должен совпадать с корнем домена",
    )
    relative = attr(ldap, "relativeCreateDn").rstrip(",")
    check(relative.lower() == "ou=clients", "Ожидается создание только в OU=Clients")
    group = one(
        re.findall(r"(?i)\(memberOf=([^()]+)\)", attr(ldap, "customUserSearchFilter")),
        "В фильтре ожидается одно условие memberOf",
    )
    check(
        args.group
        and group.lower().startswith("cn=" + args.group.lower() + ",")
        and group.lower().endswith("," + base.lower()),
        "Проверьте имя группы и домен",
    )
    check_mappers(api("/components?parent=" + enc(ldap["id"])))
    return {
        "ldapId": ldap["id"],
        "creationDn": relative + "," + base,
        "groupDn": group,
        "suffix": ".".join(part[3:] for part in base.split(",")).lower(),
    }


def execution(steps, provider):
    return one((s for s in steps if s.get("providerId") == provider), "Ожидался один шаг " + provider)


def signature(steps):
    return [(s["level"], s.get("providerId"), s["requirement"], s["priority"]) for s in steps]


def prepare(api, source, target, original, config):
    api("/authentication/flows/" + enc(source) + "/copy", "POST", {"newName": target})
    copied = api.executions(target)
    check(signature(copied) == signature(original), "Список шагов при копировании изменился")
    old = execution(copied, BUILTIN)
    parent = api("/authentication/executions/" + old["id"])["parentFlow"]
    api(
        "/authentication/executions",
        "POST",
        {
            "parentFlow": parent,
            "authenticator": PLUGIN,
            "authenticatorFlow": False,
            "priority": old["priority"] - 1,
            "requirement": "REQUIRED",
        },
    )
    new = execution(api.executions(target), PLUGIN)
    api(
        "/authentication/executions/" + new["id"] + "/config",
        "POST",
        {"alias": target + "-settings", "config": config},
    )
    # Only remove the stock creation step from the unbound copy.
    api("/authentication/executions/" + old["id"], "DELETE")
    verify_flow(api, target, original, config)


def verify_flow(api, target, original, config):
    new = api.executions(target)
    expected = [
        (level, PLUGIN if p == BUILTIN else p, req, prio - (p == BUILTIN))
        for level, p, req, prio in signature(original)
    ]
    check(signature(new) == expected, "Проверьте порядок и состав шагов в копии")
    cfg = api("/authentication/config/" + execution(new, PLUGIN)["authenticationConfig"])
    check(cfg["config"] == config, "Конфигурация копии отличается")


def run(args):
    api = Admin(args)
    realm = api()
    current = read_settings(realm)
    identity = {"url": api.base, "realm": args.realm, "realmId": realm["id"]}
    state = None
    if args.state.exists():
        state = json.loads(args.state.read_text())
        check(state["identity"] == identity, "Файл отката принадлежит другому realm или серверу")
        check(
            current in (state["before"], state["after"]),
            "Привязка или флаги уже изменены другим администратором",
        )
    if args.rollback:
        check(state, "Нет сохранённых настроек для отката")
        if current == state["after"]:
            api("", "PUT", state["before"])
        check(read_settings(api()) == state["before"], "Проверьте откат вручную")
        print("Восстановлены исходная привязка и флаги. Пользователи и копия потока сохранены.")
        return
    check(
        realm["registrationAllowed"] and not realm["duplicateEmailsAllowed"],
        "Требуется включённая регистрация и уникальный email",
    )
    check(
        any(p["id"] == PLUGIN for p in api("/authentication/form-action-providers")),
        "Провайдер отсутствует. Проверьте установку JAR на обоих узлах.",
    )
    config = settings(api, realm, args)
    check(not state or state["config"] == config, "LDAP или целевая группа изменились")
    before = state["before"] if state else current
    source = before["registrationFlow"]
    original = api.executions(source)
    old = execution(original, BUILTIN)
    check(
        old["requirement"] == "REQUIRED" and old["index"] == 0, "Проверьте первый шаг создания пользователя"
    )
    check(not any(s.get("providerId") == PLUGIN for s in original), "В исходном потоке уже есть расширение")
    print("Realm", args.realm, "• все регистрации через форму • LDAP", args.ldap)
    print("OU", config["creationDn"], "• UPN @" + config["suffix"], "• прямое членство", config["groupDn"])
    print("Исходные настройки", before, "→", FLAGS, "• verifyEmail", realm.get("verifyEmail"))
    if state:
        verify_flow(api, state["after"]["registrationFlow"], original, config)
    if not args.apply:
        print("Проверка завершена без записи. Права AD на запись проверяются при тестовой регистрации.")
        return
    if not state:
        target = "technical-login-" + secrets.token_hex(5)
        prepare(api, source, target, original, config)
        state = {
            "identity": identity,
            "before": before,
            "after": dict(FLAGS, registrationFlow=target),
            "config": config,
        }
        with os.fdopen(os.open(args.state, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
            json.dump(state, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
    if current != state["after"]:
        check(
            read_settings(api()) == before and signature(api.executions(source)) == signature(original),
            "Настройки изменились в процессе подготовки",
        )
        api("", "PUT", state["after"])
    check(read_settings(api()) == state["after"], "Проверьте итоговые настройки и файл отката")
    print("Активен", state["after"]["registrationFlow"], "• файл отката", args.state)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--realm", required=True)
    parser.add_argument("--ldap")
    parser.add_argument("--group")
    parser.add_argument("--state", type=Path, default=Path(".technical-login-state.json"))
    parser.add_argument(
        "--admin", help="Логин администратора master. Без этого аргумента запрашивается токен."
    )
    parser.add_argument("--otp", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--rollback", action="store_true")
    try:
        run(parser.parse_args())
    except HTTPError as exc:
        raise SystemExit(f"Keycloak HTTP {exc.code} {exc.reason}. Проверьте права, журнал и файл отката.")
    except URLError as exc:
        raise SystemExit(f"Ошибка связи с Keycloak: {exc.reason}")
