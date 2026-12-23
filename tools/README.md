# Один каталог Keycloak на управляющем сервере Ansible

[Кластер](../README.md) · [Плагин регистрации](../technical-login/README.md) · [Проверка входа и диагностика](../technical-login/OPERATIONS.md)

[Скрипт переноса](migrate_controller.py) рассчитан на существующую пару с установленным
плагином. Рабочая копия Git переезжает из `/ansible/keycloak-technical` в `/ansible/keycloak`.
Файлы из Git соответствуют ветке `main`. Настройки инсталляции, пароли и файл отката
остаются локальными. Скрипт не выполняет деплой и не меняет realm.

## Что сохранится

| До переноса | После переноса |
|---|---|
| `/ansible/keycloak-technical` | `/ansible/keycloak` вместе с `.git`, плагином и существующим файлом `.technical-login-state.json` |
| `/ansible/vars/keycloak.yml` | Копия в `/ansible/keycloak/vars/keycloak.yml` с указанием версии и `kc_technical_login: true` |
| `/ansible/files/keycloak/keycloak.env`, CA и keytab | Копии в `/ansible/keycloak/files/keycloak/` с правами `0600` |
| `/ansible/hosts`, `/ansible/keys/`, `/ansible/ansible.cfg` | Остаются по прежним путям |
| Старые локальные шаблоны, настройки и плейбук | Остаются на месте. Для последующих запусков используйте файлы в `/ansible/keycloak` |

Имена CA и keytab задаются в `kc_ca_cert` и `kc_keytab`. Для пустых значений файл не нужен.
Скрипт также проверяет конфигурацию внутри самого клона и вложенной структуры
`/ansible/files/keycloak/{vars,files/keycloak}`. Различающиеся копии одного файла
требуют ручной сверки. Конфигурация должна быть обычным YAML без символьных ссылок.
Полностью зашифрованный через Vault файл переменных требует отдельного переноса.
Файлы окружения и ключей копируются как есть, без расшифровки.

## Разовый перенос

Нужны Git, Python 3.9+ с PyYAML и доступный `ansible-playbook`. Используйте ту же учётную
запись, что и при установке. Выберите время, когда никто не редактирует файлы и не запускает
плейбуки. В примерах используются группа `docker` и параметры SSH из inventory.
При необходимости добавьте свои `-u` и `--key-file`.

### 1. Проверьте рабочую копию и версии

```bash
cd /ansible
git -C keycloak-technical status --short --branch
git -C keycloak-technical pull --ff-only
ansible docker -i hosts -b -m command -a 'docker exec keycloak /opt/keycloak/bin/kc.sh --version'
```

Ожидается чистая `main` с upstream `origin/main`. Для команды ниже используйте фактическую
версию обоих узлов. Если версии различаются, сначала выясните причину расхождения.

### 2. Проверьте план

```bash
cd /ansible
python3 keycloak-technical/tools/migrate_controller.py --current-version 26.8.3
```

По умолчанию скрипт печатает пути и проверяет настройки без записи. Версия в аргументе
задаётся оператором. Скрипт не запрашивает её из Docker. Если уже существует
`/ansible/keycloak`, изменены отслеживаемые файлы, не хватает локальных настроек или
совпадают имена файлов с разным содержимым, скрипт останавливается.
Не подменяйте рабочие настройки примерами из репозитория.

### 3. Выполните перенос

```bash
cd /ansible
python3 keycloak-technical/tools/migrate_controller.py --current-version 26.8.3 --apply
```

Архив `/var/backups/keycloak-ansible/controller-…/before.tar.gz` содержит прежний клон
и локальную конфигурацию Keycloak, включая секреты. Храните его как резервную копию учётных
данных. База MariaDB, inventory и SSH-ключи в эту копию не входят. Для тестового окружения
можно передать `--root` и `--backup-dir`. Копию нужно хранить за пределами корня Ansible.

После записи локальных файлов скрипт выполняет `ansible-playbook --syntax-check`. При ошибке
проверки он возвращает прежние локальные файлы. Переименование происходит последним шагом.
Если проверка ранее выявила отличия в `*.j2`, сравните старые шаблоны с новыми до деплоя.
Проверьте также пути в заданиях cron и внешних скриптах.

### 4. Сверьте результат

```bash
cd /ansible
git -C keycloak status --short --branch
git -C keycloak rev-parse HEAD origin/main
ansible-playbook -i hosts keycloak/install_keycloak.yaml --tags kc_preflight
```

Ожидаются два одинаковых хеша, нужная версия и два узла с `changed=0` и `failed=0`.
Тег запускает только сбор фактов и проверку входных данных. Он не проверяет наличие
образа в реестре, совместимость обновления или полномочия в AD. На этом перенос завершён.
**Запуск полного плейбука для переноса не нужен.**

## Следующее обновление

1. Обновите копию Git и изучите изменения. Проверьте резервные копии базы MariaDB и
   конфигурации. Изучите [руководство по обновлению](https://www.keycloak.org/docs/latest/upgrading/)
   и [проверку совместимости](https://www.keycloak.org/server/update-compatibility).
2. Проверьте новую версию с плагином на стенде. Укажите выбранный тег полностью в
   `/ansible/keycloak/vars/keycloak.yml`, например `kc_version: "26.8.3"`. Сохраните
   `kc_technical_login: true`. Для проверки запустите

```bash
cd /ansible
git -C keycloak pull --ff-only
ansible-playbook -i hosts keycloak/install_keycloak.yaml --tags kc_preflight
```

3. Запускайте поочерёдное обновление только для совместимой пары версий. При необходимости
   полного перезапуска сначала остановите все узлы старой версии в согласованное окно.
   Плейбук сам не определяет совместимость версий и не останавливает заранее весь кластер.

```bash
cd /ansible
ansible-playbook -i hosts keycloak/install_keycloak.yaml
```

4. Проверьте на обоих узлах версию, готовность и состав кластера, затем вход по email
   и [тестовую регистрацию](../technical-login/OPERATIONS.md#тестовая-регистрация).
   При обновлении JAR автоматически пересобирается. Повторно переключать поток через
   `configure.py --apply` не требуется.

Откат формы регистрации восстанавливает только настройки realm. Для возврата к прежней
версии Keycloak после несовместимой миграции схемы может потребоваться восстановление
предыдущей установки вместе с соответствующей копией БД.
