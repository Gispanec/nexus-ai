# Nexus AI: запуск и восстановление

Один хост, один процесс API с SQLite, отдельные исполнители по HTTP. Браузер
загружает UI и обращается к API по одному адресу. Базовая установка не требует
подписки, ключа провайдера или локальной модели.

## Первый запуск

Команды рассчитаны на Bash из корня репозитория, Docker с Linux-контейнерами
и современный плагин Docker Compose с `up --wait`. В Windows используйте терминал
WSL2 с доступом к Docker Desktop. Для генерации токенов на хосте нужен Python 3.
На этапе сборки потребуется доступ к Docker Hub, npm и PyPI.

```bash
docker compose version
python3 scripts/setup_local.py
docker compose config --quiet
docker compose build api
docker compose up -d --wait
docker compose ps
curl -fsS http://127.0.0.1:8080/api/health
```

Скрипт откажется перезаписывать существующий `.env`. Для ручной настройки
скопируйте `.env.example` и задайте два **разных** случайных токена, каждый
не короче 32 символов. Не используйте значения из примеров или пароли от других сервисов.
Храните `.env` в закрытом каталоге. Не публикуйте вывод `docker compose config`
без `--quiet` или `docker inspect`: в нём могут быть секреты.

Откройте [панель](http://127.0.0.1:8080/) и введите значение `NEXUS_OWNER_TOKEN`
из `.env`. Не передавайте его в URL. OAuth возвращается на тот же локальный адрес; если UI попросит токен владельца, войдите заново.
Проверьте, что API отвечает `status: ok` и исполнитель появился в списке. Успешный
healthcheck API сам по себе не доказывает, что worker подключился. Для диагностики:
`docker compose logs --tail 80 api worker`. При занятом порте измените `NEXUS_PORT`
в `.env` и снова выполните `docker compose up -d --wait`.

## Что доступно каждому процессу

- В образе `nexus-ai:local` UI собран Node.js 24 и Vite; в runtime остаются
  Python 3.12, API, worker и готовая статика. Оба контейнера работают с UID/GID
  10001 без прав root, с доступным для записи `/tmp` и неизменяемой файловой системой образа.
- Только API получает токен владельца, токен исполнителя и именованный том
  `nexus-data`. Файл БД: `/data/nexus.sqlite`, снимки: `/data/backups`. При
  первом запуске пустой том получает права каталога из образа; чужой старый том
  или bind mount может требовать отдельной подготовки владельцем.
- Worker получает `NEXUS_WORKER_TOKEN` и обращается к `http://api:8080` внутри
  сети Compose. У него нет тома БД и опубликованных портов. Это доверенный
  исполнитель, а не песочница для чужого кода. Не давайте ему доступ к Docker socket.
- `NEXUS_CONCURRENCY=2` задаёт параллелизм одного обычного worker;
  `NEXUS_LEASE_TTL=60` и `NEXUS_POLL_SECONDS=2` указаны в секундах.
  Увеличение числа исполнителей не требует дополнительных экземпляров API.

## Необязательно: локальная модель

Создайте в панели агента с провайдером `ollama`. Укажите точное имя уже
установленной локальной модели. В `.env` раскомментируйте и заполните параметры
профиля: `COMPOSE_PROFILES=ollama`, `NEXUS_AGENT_ID` (ID агента, не его имя)
и `NEXUS_MODEL` (то же имя модели, включая тег). Затем:

```bash
docker compose up -d --wait
docker compose logs --tail 40 model-worker
```

Профиль добавляет отдельный `model-worker`, не заменяя базовый worker. Он не
устанавливает Ollama и не скачивает модель. По умолчанию используется
`http://host.docker.internal:11434`. Если Ollama слушает только loopback хоста,
этот адрес из контейнера может не работать. Не открывайте порт модели всему интернету:
разрешите только частную сеть Docker или используйте локальный сервис `ollama`
в той же сети и `NEXUS_OLLAMA_URL=http://ollama:11434`. Внутри контейнера
`127.0.0.1` указывает на сам контейнер. Не выбирайте облачные модели или прокси.
Ограничения по умолчанию: 16 384 байта входа, 512 токенов ответа, 90 секунд.
Чтобы отключить профиль, сначала выполните `docker compose stop model-worker`,
затем уберите `COMPOSE_PROFILES` из `.env`. Платные провайдеры Compose не включает.

## ChatGPT и обновление 0.1 → 0.2

Для OAuth опубликованный порт оставьте `127.0.0.1`; при произвольном порте
используйте `python3 scripts/setup_local.py --port 8090` для новой установки
или установите `NEXUS_PORT` в старом `.env`. В Docker внутри контейнера порт
по-прежнему 8080. Не используйте публичный reverse proxy, hostname `localhost`
или удалённый callback. В WSL2 открывайте именно показанный адрес на Windows.

Перед обновлением сделайте согласованный снимок ниже, сохраните старые исходники и
оставьте `.env`, имя проекта Compose и том неизменными. Если новая копия кода находится
в другом каталоге, передайте прежнее имя проекта через `-p`/Compose, иначе появится
отдельный том. После сборки и запуска миграция 2 добавит таблицы политики и шлюза;
проекты, графы, задачи, токены попыток и знания 0.1 сохраняются. Не монтируйте базы
других проектов. Для отката остановите 0.2 и используйте прежний согласованный снимок, а не
живой WAL-файл. `docker compose down` без `--volumes` не удаляет данные.

Подключение: [официальный авторизованный режим ChatGPT](SIWC.md). OAuth-хранилище
находится рядом с базой в отдельном закрытом каталоге и не входит в снимок SQLite.
Не копируйте его в незашифрованные или общие архивы. При потере файла или смене
секрета выполните повторный вход; существующие результаты не удаляются.

В штатном образе нет бинарника Codex и нет разрешения выполнять команды. Отдельный
текстовый режим требует настройки [ограждённой среды](CODEX.md).

## Снимок вне тома

**Не копируйте рабочую SQLite обычным копированием**: часть изменений может
находиться в WAL. API делает согласованный снимок через [SQLite Backup API](https://www.sqlite.org/backup.html),
проверяет целостность и внешние ключи, затем рассчитывает SHA-256. Один снимок
в том же томе не защищает от потери диска. Выполните этот блок перед обновлением:

```bash
(
  set -eu
  umask 077
  mkdir -p backups
  meta=$(docker compose exec -T api python - <<'PY'
import json, os, urllib.request as u
req = u.Request("http://127.0.0.1:8080/api/backups", method="POST",
                headers={"Authorization": "Bearer " + os.environ["NEXUS_OWNER_TOKEN"]})
with u.urlopen(req, timeout=300) as response:
    snapshot = json.load(response)
print(snapshot["name"], snapshot["sha256"])
PY
  )
  read -r name digest <<< "$meta"
  docker compose cp "api:/data/backups/$name" "backups/$name"
  printf '%s  %s\n' "$digest" "$name" > "backups/$name.sha256"
  cd backups
  sha256sum -c "$name.sha256"
)
```

Перенесите пару файлов на отдельный защищённый носитель. Сверяйте хеш с
доверенной записью, например с метаданными `GET /api/backups`. Хеш рядом с
файлом защищает от случайного повреждения, но не от подмены обоих. Отдельно
сохраните конфигурацию и секреты в менеджере паролей. Автоматическое копирование
на другой хост и очистка старых снимков этими командами не настраиваются.

## Восстановление без перезаписи старой БД

Выберите проверенную пару в `backups/`. Возьмите тот же релиз приложения,
на котором был сделан снимок. Дождитесь завершения важных заданий и остановите
старые сервисы, включая удалённые исполнители. **Старый том не удаляйте.**
Подставьте настоящее имя файла в первую строку:

```bash
backup='nexus-ИМЯ-СНИМКА.sqlite'
(
  set -eu
  digest=$(cut -d ' ' -f 1 "backups/$backup.sha256")
  test -n "$digest"
  restore="nexus-restore-$(date -u +%Y%m%d%H%M%S)"
  printf 'Новый проект: %s\n' "$restore"
  docker compose --profile '*' stop
  docker compose -p "$restore" run --rm --no-deps -T api python -c '
import hashlib, os, pathlib, shutil, sqlite3, sys, tempfile
from contextlib import closing
db = pathlib.Path(os.environ["NEXUS_DB"])
if any(pathlib.Path(str(db) + suffix).exists() for suffix in ("", "-wal", "-shm", "-journal")):
    raise SystemExit("Refusing to overwrite an existing database")
with tempfile.NamedTemporaryFile(dir=db.parent) as f:
    shutil.copyfileobj(sys.stdin.buffer, f)
    f.flush()
    os.fsync(f.fileno())
    f.seek(0)
    if hashlib.file_digest(f, "sha256").hexdigest() != sys.argv[1]:
        raise SystemExit("Checksum mismatch")
    with closing(sqlite3.connect("file:" + f.name + "?mode=ro", uri=True)) as con:
        if con.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or con.execute("PRAGMA foreign_key_check").fetchone():
            raise SystemExit("SQLite validation failed")
        con.execute("SELECT version FROM nexus_migrations LIMIT 1").fetchone()
    os.link(f.name, db)
' "$digest" < "backups/$backup"
  docker compose -p "$restore" up -d --wait api
  printf 'Проверьте панель и очередь перед включением worker. Проект: %s\n' "$restore"
)
```

Проверьте проекты, задания и историю. После восстановления из старого снимка
повторное выполнение заданий может дублировать внешние действия. Только убедившись,
что очередь безопасна, задайте `COMPOSE_PROJECT_NAME` в `.env` равным напечатанному
имени нового проекта и выполните `docker compose up -d --wait`. До этого момента
для команд с восстановленной БД указывайте `-p ИМЯ-НОВОГО-ПРОЕКТА` явно.
Чтобы вернуться на старый том, остановите новый проект, верните прежнее значение
`COMPOSE_PROJECT_NAME` (или уберите строку, если её не было) и запустите прежний
релиз. Не запускайте обе очереди одновременно.

## Обновления, сеть и ограничения

- Сначала вынесите проверенный снимок с хоста. После обновления исходников:
  `docker compose build --pull api`, затем `docker compose up -d --wait`.
  Для ротации токенов замените оба значения в `.env` и выполните
  `docker compose up -d --force-recreate --wait`. Обычный `restart` не перечитает конфигурацию.
- `docker compose stop` останавливает процессы. `docker compose down` сохраняет
  именованный том. **Не используйте `down -v`, `volume prune` или очистку Docker Desktop**
  без отдельной проверенной копии. Переименование каталога проекта может изменить
  имя тома: проверьте `docker compose ls --all`, прежде чем считать данные пропавшими.
- Оставьте `NEXUS_BIND=127.0.0.1`. Для доступа извне предпочтительны VPN или
  SSH-туннель. Если нужен reverse proxy на этом же хосте, принимайте только HTTPS
  с действительным сертификатом, ограничьте доступ доверенными адресами или
  внешней аутентификацией и проксируйте UI и `/api/` на один origin.
  Передавайте `Authorization`, не записывайте токены и тела в логи,
  не кэшируйте `/api/` и отключите буферизацию потоковых ответов.
  Не выставляйте панель администрирования, worker или Ollama напрямую в интернет.
- Целевая конфигурация: Docker Compose, Linux-контейнеры, локальный том одного
  хоста. В CI предусмотрен запуск в Linux на пустом томе; наличие workflow не
  означает успешного прогона. В исходной среде сборки не было Docker Engine.
  Docker Desktop/WSL2, macOS, ARM, внешний HTTPS и реальная Ollama здесь не проверены.
  Windows-контейнеры, Docker Swarm, сетевые каталоги SQLite и отказоустойчивый
  кластер из нескольких API не поддерживаются этим рецептом.
