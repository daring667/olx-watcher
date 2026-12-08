# Безопасный деплой «Радара объявлений»

Документ описывает установку и работу `deploy/olx-deploy`. Схема заменяет
прежний запуск скрипта из домашнего каталога: правило `NOPASSWD` больше не
даёт постоянный root.

## Почему так

Старый вариант — `NOPASSWD` на `/home/darling/olx-deploy.sh` — означал, что
`darling` может дописать в скрипт любую команду и выполнить её от root.
Новая схема:

- скрипт лежит в `/usr/local/sbin/olx-deploy`, владелец `root:root`, права `0755`;
- `/usr/local/sbin` и все родительские каталоги недоступны `darling` на запись;
- скрипт не принимает аргументы;
- код обновляется только через `git pull` под пользователем `bots`;
- root выполняет только фиксированный список `systemctl` и `curl`;
- из каталогов, доступных `darling` на запись, ничего не читается и не исполняется;
- в sudoers указан ровно один путь без аргументов;
- после деплоя правило удаляется.

## Установка (один раз, от root)

Скопируйте файлы на сервер. Правило sudoers сначала проверяется `visudo -cf`
во временном файле и только потом устанавливается:

```bash
sudo install -o root -g root -m 0755 deploy/olx-deploy /usr/local/sbin/olx-deploy

tmp="$(mktemp)"
sudo install -o root -g root -m 0440 deploy/olx-deploy.sudoers "$tmp"
sudo visudo -cf "$tmp"
sudo install -o root -g root -m 0440 "$tmp" /etc/sudoers.d/olx-deploy
rm -f "$tmp"
```

Проверка, что каталог не доступен `darling` на запись:

```bash
namei -l /usr/local/sbin/olx-deploy
```

В выводе у `darling` не должно быть `w` ни у одного каталога в цепочке.

## Первый деплой и бэкап

Перед первым запуском снимите полную копию кода и базы (от root, разово):

```bash
sudo -u bots mkdir -p /home/bots/backups
sudo -u bots tar czf /home/bots/backups/pre-analytics-$(date +%F-%H%M).tar.gz \
    -C /home/bots olx
sudo -u bots /home/bots/olx/venv/bin/python /home/bots/olx/deploy/backup.py
```

Затем:

```bash
sudo /usr/local/sbin/olx-deploy
```

Скрипт сам:

1. проверит владельца каталога, origin, ветку и отсутствие локальных правок;
2. снимет согласованный бэкап SQLite (локально, без Telegram и rclone);
3. сделает `git fetch` и fast-forward на `origin/main`;
4. прогонит тесты под `bots`;
5. перезапустит существующие unit-файлы из списка `olx-watcher`,
   `olx-dashboard`, `olx-miniapp`, `olx-mail`, `olx-analytics`;
6. проверит `/health` мини-аппа и главную панели;
7. при ошибке вернёт предыдущий commit и перезапустит сервисы.

## После деплоя

Удалите временное правило:

```bash
sudo rm /etc/sudoers.d/olx-deploy
sudo visudo -cf /etc/sudoers
```

Если нужен следующий деплой — правило ставится снова на время операции и
удаляется после неё. Постоянного `NOPASSWD` на сервере не остаётся.

## Что скрипт намеренно не делает

- не устанавливает unit-файлы и не меняет системные каталоги;
- не читает `config.yaml`, `.env` или другие файлы из проекта от имени root;
- не принимает путь, ветку, commit или команду аргументом;
- не делает `git reset` на произвольный commit — только откат на commit,
  который был до текущего запуска.

Если меняется unit-файл, его установка выполняется отдельно, вручную, после
ревью. Регулярный деплой код обновляет, но систему не перенастраивает.

## Диагностика

```bash
journalctl -t olx-deploy -n 100 --no-pager
systemctl status olx-watcher olx-dashboard olx-miniapp olx-mail
curl -fsS http://127.0.0.1:5051/health
```

Локальные бэкапы: `/home/bots/backups/watcher-*.sqlite3.gz`.
