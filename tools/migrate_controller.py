#!/usr/bin/env python3
"""Consolidate an existing two-node Keycloak checkout on the Ansible controller only."""

import argparse
import ipaddress
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

try:
    import yaml
except ImportError:
    sys.exit("Нужен PyYAML. Запустите Python из окружения Ansible или установите python3-yaml.")


def require(ok, message):
    if not ok:
        raise SystemExit(message)


def exists(path):
    return os.path.lexists(path)


def git(repo, *args):
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    result = subprocess.run(["git", "-C", str(repo), *args], env=env, check=False, capture_output=True)
    if args[0] == "check-ignore" and result.returncode == 1:
        return b""
    require(result.returncode == 0, "Проверьте Git и права на " + str(repo))
    return result.stdout.strip()


def select_file(paths):
    paths = list(dict.fromkeys(paths))
    found = [p for p in paths if exists(p)]
    require(found, "Нет файла. Проверены пути\n  " + "\n  ".join(map(str, paths)))
    for p in found:
        require(
            p.is_file() and p.stat().st_size and p.resolve() == p,
            f"Нужен непустой обычный файл без символьных ссылок {p}",
        )
    require(
        all(p.read_bytes() == found[0].read_bytes() for p in found[1:]),
        "Разные версии одного файла. Сверьте локально\n  " + "\n  ".join(map(str, found)),
    )
    return found[0]


def settings(raw, version):
    try:
        config = yaml.safe_load(raw)
    except (yaml.YAMLError, UnicodeError):
        sys.exit("Не удалось прочитать vars/keycloak.yml. Нужен обычный YAML. Не публикуйте его содержимое.")
    require(isinstance(config, dict), "Проверьте формат vars/keycloak.yml")
    required = (
        "kc_hostname",
        "kc_db_url",
        "dns_server",
        "kc_timezone",
        "kc_nodes",
        "kc_proxies",
        "kc_monitoring",
        "kc_ca_cert",
        "kc_keytab",
    )
    missing = [k for k in required if k not in config]
    require(not missing, "В vars/keycloak.yml не хватает полей " + ", ".join(missing))
    # The observed running version and the image tag for future pulls are separate.
    # Keep an explicit pin only when it matches the operator's version check.
    tag = config.get("kc_version", "latest")
    require(
        tag in ("latest", version),
        "kc_version отличается от текущей версии. Сверьте тег в vars/keycloak.yml и обе версии узлов.",
    )
    require(
        config.get("kc_technical_login", True) is True,
        "В vars/keycloak.yml уже отключён плагин. Проверьте конфигурацию.",
    )
    additions = []
    if "kc_version" not in config:
        additions.append('kc_version: "latest"')
    if "kc_technical_login" not in config:
        additions.append("kc_technical_login: true")
    if additions:
        require(
            not re.search(rb"(?m)^[.]{3}(?:\s|$)", raw),
            "Добавьте kc_version и kc_technical_login перед концом документа YAML вручную.",
        )
        raw = raw.rstrip(b"\r\n") + b"\n\n" + ("\n".join(additions) + "\n").encode()
        try:
            expected = dict(config, kc_version=tag, kc_technical_login=True)
            require(yaml.safe_load(raw) == expected, "Не удалось безопасно дополнить vars/keycloak.yml.")
        except yaml.YAMLError:
            sys.exit("Не удалось безопасно дополнить vars/keycloak.yml.")
    return dict(config, kc_version=tag, kc_technical_login=True), raw


class LegacyLoader(yaml.SafeLoader):
    """Prevent silent key overrides, especially in the old environment block."""

    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise yaml.YAMLError("duplicate keys")
        return mapping


def legacy_yaml(path):
    # Never render an old Jinja template or include a YAML source line in an error.
    try:
        return yaml.load(path.read_bytes(), Loader=LegacyLoader)
    except (yaml.YAMLError, UnicodeError, ValueError):
        sys.exit(f"Проверьте YAML в {path}. Выражения и секреты переносите локально.")


def literal(value, field):
    require(
        isinstance(value, str)
        and value.strip()
        and value.isprintable()
        and not any(mark in value for mark in ("{{", "{%", "{#")),
        f"Нужно явное строковое значение {field}. Проверьте старые файлы локально.",
    )
    return value


def legacy_credentials(env):
    keys = ["KC_DB_USERNAME", "KC_DB_PASSWORD"]
    admin = ["KC_BOOTSTRAP_ADMIN_USERNAME", "KC_BOOTSTRAP_ADMIN_PASSWORD"]
    if any(key in env for key in admin):
        keys.extend(admin)
    lines = []
    for key in keys:
        value = literal(env.get(key), key)
        # Compose interpolated the old YAML. Avoid guessing the value of a variable.
        require(
            not re.search(r"\$[a-zA-Z_{]", value.replace("$$", ""))
            and "\\" not in value
            and value != "CHANGE_ME",
            f"Проверьте {key}. Подстановки и обратная косая черта требуют ручного переноса.",
        )
        escaped = value.replace("$$", "$").replace("'", "\\'")
        lines.append(f"{key}='{escaped}'\n")
    return "".join(lines).encode()


def legacy_mounts(service, env):
    mounts = service.get("volumes", [])
    require(isinstance(mounts, list), "Сверьте volumes в старом шаблоне.")
    result = {"kc_ca_cert": "", "kc_keytab": ""}
    for mount in mounts:
        parts = literal(mount, "volumes").split(":")
        require(
            parts[2:] in ([], ["ro"], ["rw"]) and len(parts) >= 2 and parts[0].startswith("./"),
            "Проверьте пути и параметры в volumes.",
        )
        name, dest = parts[0][2:], parts[1]
        if dest == "/etc/krb5.keytab":
            key = "kc_keytab"
        elif dest == "/opt/keycloak/" + name and dest == env.get("KC_TRUSTSTORE_PATHS"):
            key = "kc_ca_cert"
        else:
            sys.exit("Неизвестный путь в volumes. Сравните монтирования старого и нового шаблонов.")
        require(name and not result[key], f"Проверьте монтирование {key}.")
        result[key] = name
    require(
        bool(env.get("KC_TRUSTSTORE_PATHS")) == bool(result["kc_ca_cert"]),
        "Проверьте монтирование KC_TRUSTSTORE_PATHS.",
    )
    return result


def legacy_inputs(play, template):
    plays = legacy_yaml(play)
    require(
        isinstance(plays, list) and len(plays) == 1 and isinstance(plays[0], dict),
        "Ожидается старый плейбук с одним блоком vars на уровне play.",
    )
    variables = plays[0].get("vars")
    require(isinstance(variables, dict), "В старом плейбуке нет блока vars.")
    compose = legacy_yaml(template)
    try:
        service = compose["services"]["keycloak"]
        env = service["environment"]
        dns = service["dns"]
    except (TypeError, KeyError):
        sys.exit("Проверьте services.keycloak, environment и dns в старом шаблоне.")
    require(
        isinstance(env, dict) and "env_file" not in service,
        "Нужны параметры в environment старого шаблона без дополнительного env_file.",
    )
    # Ignore YAML comments and never match an incidental filename in a password.
    references = str(
        (
            plays[0].get("tasks"),
            service.get("volumes"),
            service.get("command"),
            env.get("KC_TRUSTSTORE_PATHS"),
            env.get("JAVA_OPTS_APPEND"),
            env.get("KC_CACHE_CONFIG_FILE"),
        )
    )
    for name in ("keycloak1.yaml", "keycloak2.yaml", "ca.jks", "cache-ispn-jdbc-ping.xml"):
        require(
            name not in references,
            f"Старая конфигурация ссылается на {name}. Сверьте его назначение перед переносом.",
        )
    if isinstance(dns, list):
        require(len(dns) == 1, "Нужен один DNS-сервер.")
        dns = dns[0]
    require(
        env.get("KC_DB") == "mariadb"
        and str(env.get("KC_HTTP_PORT")) in ("28080", "{{ kc_http_port }}")
        and str(variables.get("kc_http_port", 28080)) == "28080",
        "Новый шаблон рассчитан на MariaDB и порт 28080. Сверьте старую конфигурацию.",
    )
    cfg = {
        "kc_hostname": literal(env.get("KC_HOSTNAME"), "KC_HOSTNAME"),
        "kc_db_url": literal(env.get("KC_DB_URL"), "KC_DB_URL"),
        "kc_timezone": literal(env.get("TZ"), "TZ"),
        "dns_server": literal(dns, "dns"),
    }
    require(
        re.fullmatch(r"(?:https://)?[a-zA-Z0-9._-]+(?::[0-9]+)?(?:/[^\s]*)?", cfg["kc_hostname"])
        and cfg["kc_db_url"].startswith("jdbc:mariadb://")
        and not any(re.search(r"""['"\\$]""", v) for v in cfg.values())
        and not re.search(r"(@|[?;&](user(name)?|password)=)", cfg["kc_db_url"], re.IGNORECASE)
        and cfg["kc_hostname"].removeprefix("https://").rstrip("/")
        not in ("sso.keycloak.kk", "sso.example.org"),
        "Проверьте URL и TZ. Нужны рабочие параметры без подстановок и паролей в JDBC URL.",
    )
    try:
        ipaddress.ip_address(cfg["dns_server"])
        for key in ("kc_nodes", "kc_proxies", "kc_monitoring"):
            values = variables.get(key)
            require(
                isinstance(values, list) and values and all(isinstance(v, str) for v in values),
                f"Проверьте список адресов {key} в vars старого плейбука.",
            )
            for value in values:
                ipaddress.IPv4Network(value)
            cfg[key] = values
    except ValueError:
        sys.exit("Проверьте адрес DNS и списки IPv4 в старом плейбуке.")
    trusted = env.get("KC_PROXY_TRUSTED_ADDRESSES")
    if trusted != "{{ (kc_proxies + ['172.16.0.0/12']) | join(',') }}":
        trusted = literal(trusted, "KC_PROXY_TRUSTED_ADDRESSES")
        require(
            {ip.strip() for ip in trusted.split(",")} == set(cfg["kc_proxies"]) | {"172.16.0.0/12"},
            "KC_PROXY_TRUSTED_ADDRESSES отличается от kc_proxies с сетью Docker. Сверьте их локально.",
        )
    cfg.update(legacy_mounts(service, env))
    return yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False).encode(), legacy_credentials(env)


def plan(root, repo, version, from_legacy=False):
    legacy = root / "files/keycloak"
    paths = {}
    local_vars = Path("vars/keycloak.yml")
    locations = (repo, root, legacy)
    candidates = [base / local_vars for base in locations]
    if from_legacy:
        env_rel = Path("files/keycloak/keycloak.env")
        require(
            not any(exists(path) for path in candidates + [base / env_rel for base in locations]),
            "Уже есть vars/keycloak.yml или keycloak.env. Сверьте их перед переносом без --from-legacy.",
        )
        source = select_file([root / "install_keycloak.yaml", root / "install_keycloak.yml"])
        template = select_file([legacy / "keycloak.yaml.j2"])
        raw, env_data = legacy_inputs(source, template)
        paths[env_rel] = (template, env_data)
        print(
            "Источники настроек — старый плейбук и keycloak.yaml.j2. Перед деплоем сверьте их с работающими узлами."
        )
    else:
        require(
            any(exists(path) for path in candidates),
            "Нет vars/keycloak.yml. Если настройки в старом плейбуке и шаблоне, добавьте --from-legacy.",
        )
        source = select_file(candidates)
        raw = source.read_bytes()
    cfg, data = settings(raw, version)
    print("Тег для следующих запусков плейбука • kc_version=" + cfg["kc_version"])
    paths[local_vars] = (source, data)
    names = ["keycloak.env"]
    for key in ("kc_ca_cert", "kc_keytab"):
        name = cfg[key]
        if name == "":
            continue
        require(
            isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*", name),
            f"Проверьте {key}. Ожидается имя файла без пути или пустая строка.",
        )
        require(name not in names, "Совпадают имена файлов LDAP, Kerberos или окружения.")
        names.append(name)
    for name in names:
        relative = Path("files/keycloak") / name
        if relative in paths:
            continue
        source = select_file([repo / relative, root / relative, legacy / relative])
        paths[relative] = (source, source.read_bytes())
    for name in ("keycloak.yaml.j2", "keycloak.nft.j2"):
        for old in (legacy / name, legacy / "files/keycloak" / name):
            if old.is_file() and old.read_bytes() != (repo / "files/keycloak" / name).read_bytes():
                print(f"Внимание. Отличается {old}. Перед деплоем сравните его с шаблоном из Git.")
    for state in sorted(repo.glob(".technical-login-state*.json")):
        print("Сохранится файл отката", state.name)
    for rel, (src, _) in paths.items():
        dest = repo / rel
        require(
            dest.parent.resolve() == dest.parent and dest.parent.is_dir(),
            f"Небезопасный или отсутствующий каталог {dest.parent}",
        )
        require(
            not git(repo, "ls-files", "--", str(rel)), f"Файл отслеживается Git. Перенос остановлен {rel}"
        )
        require(git(repo, "check-ignore", "--", str(rel)), f"Файл не исключён из Git {rel}")
        print(f"{src} → {root / 'keycloak' / rel}")
    return paths


def backup(root, repo, paths, backup_dir):
    require(not backup_dir.is_relative_to(root), "Резервная копия должна находиться за пределами Ansible.")
    backup_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    private = Path(tempfile.mkdtemp(prefix="controller-", dir=backup_dir))
    archive = private / "before.tar.gz"
    print("Резервная копия", archive)
    sources = {src for src, _ in paths.values() if not src.is_relative_to(repo)}
    for old in (root / "install_keycloak.yaml", root / "files/keycloak"):
        if exists(old):
            sources.add(old)
    with tarfile.open(archive, "x:gz") as out:
        for path in [repo, *sorted(sources)]:
            if not any(path != other and path.is_relative_to(other) for other in sources):
                out.add(path, arcname=str(path.relative_to(root)))
    with tarfile.open(archive, "r:gz") as saved:
        saved.getmember(repo.name + "/.git/HEAD")
        for src, _ in paths.values():
            item = saved.extractfile(str(src.relative_to(root)))
            require(item is not None and item.read() == src.read_bytes(), "Ошибка проверки архива.")
    return archive


def write_file(path, data, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
            os.fchmod(out.fileno(), mode)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def migrate(root, repo, target, paths):
    # All writes are confined to ignored controller files. Restore them on a failed check.
    before = {}
    try:
        for rel, (source, data) in paths.items():
            dest = repo / rel
            require(not exists(dest) or source == dest, f"Файл появился после проверки {dest}")
            if exists(dest):
                before[dest] = (dest.read_bytes(), stat.S_IMODE(dest.stat().st_mode))
            else:
                before[dest] = None
            write_file(dest, data, 0o600)
        check = subprocess.run(
            [
                "ansible-playbook",
                "-i",
                str(root / "hosts"),
                str(repo / "install_keycloak.yaml"),
                "--syntax-check",
            ],
            cwd=root,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        require(check.returncode == 0, "Ошибка --syntax-check. Проверьте окружение Ansible и inventory.")
        require(not exists(target), f"Целевой каталог уже существует {target}")
        require(not git(repo, "status", "--porcelain"), "После переноса Git видит локальные изменения.")
        repo.rename(target)
    except BaseException:
        if repo.is_dir():
            for path, prior in reversed(list(before.items())):
                if prior is None:
                    path.unlink(missing_ok=True)
                else:
                    write_file(path, *prior)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("/ansible"))
    parser.add_argument("--backup-dir", type=Path, default=Path("/var/backups/keycloak-ansible"))
    parser.add_argument("--current-version", required=True, help="Одинаковая версия двух работающих узлов")
    parser.add_argument(
        "--from-legacy", action="store_true", help="Прочитать старый плейбук и шаблон Compose"
    )
    parser.add_argument("--apply", action="store_true", help="Сохранить резервную копию и выполнить перенос")
    args = parser.parse_args()
    os.umask(0o077)
    root = args.root.resolve()
    repo = root / "keycloak-technical"
    target = root / "keycloak"
    require(re.fullmatch(r"[0-9]+[.][0-9]+[.][0-9]+", args.current_version), "Версия должна иметь вид X.Y.Z.")
    require(not exists(target), f"Каталог {target} уже существует. Перенос не выполнялся.")
    require(
        (repo / ".git").is_dir() and repo.resolve() == repo and not (repo / ".git").is_symlink(),
        f"Нужен обычный клон Git в {repo}.",
    )
    require((root / "hosts").exists(), f"Не найден inventory {root / 'hosts'}")
    require(shutil.which("ansible-playbook"), "Не найден ansible-playbook.")
    require(git(repo, "branch", "--show-current") == b"main", "Нужна ветка main.")
    require(
        git(repo, "rev-parse", "HEAD") == git(repo, "rev-parse", "origin/main"),
        "Сначала синхронизируйте main с origin/main.",
    )
    require(
        not git(repo, "status", "--porcelain"),
        "Есть локальные правки или новые файлы. Сверьте git status --short, не добавляйте секреты в Git.",
    )
    require(
        "{{ kc_version | default('latest') }}" in (repo / "files/keycloak/keycloak.yaml.j2").read_text(),
        "Установлен старый шаблон. Сначала обновите main.",
    )
    print("Текущая версия по данным оператора", args.current_version, "• kc_technical_login=true")
    paths = plan(root, repo, args.current_version, args.from_legacy)
    if not args.apply:
        print("Проверка завершена. Файлы не изменены. Для переноса добавьте --apply.")
        return
    archive = backup(root, repo, paths, args.backup_dir.resolve())
    migrate(root, repo, target, paths)
    print("Перенос завершён.", target, "• резервная копия", archive)
    print("Docker и realm не изменялись. Проверьте inventory и выполните --tags kc_preflight.")


if __name__ == "__main__":
    try:
        main()
    except tarfile.TarError:
        sys.exit("Не удалось создать или проверить резервную копию. Перенос остановлен.")
    except OSError as exc:
        sys.exit(f"Ошибка файловой системы или запуска программы. {exc.strerror} ({exc.filename})")
