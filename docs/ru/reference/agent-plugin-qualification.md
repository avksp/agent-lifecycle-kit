# Проверка Agent Plugins в клиентах

[English version](https://github.com/avksp/agent-lifecycle-kit/blob/main/docs/reference/agent-plugin-qualification.md)

Профиль без `package.skillSet` требует ровно семь прежних навыков.
Профиль `procedures-v1` требует все десять навыков. Проверка клиента отвечает на более узкий вопрос: может ли
выбранный клиент обнаружить пакет, который установил оператор.

## Что проверяется

Квитанция проверки связана с:

- точной версией и отпечатком пакета;
- выбранным профилем клиента и его отпечатком;
- обнаруженной версией клиента;
- проекцией `plugin.json` и точным набором навыков профиля;
- результатом двух безопасных команд клиента, если выполнена проверка
  установленного пакета.

Клиент отвечает за установку, запрос доверия, полномочия, обновление и
локальный кэш. ALK не устанавливает плагин и не изменяет настройки клиента.

## Офлайн-проверка

Из корня чистой рабочей копии нужного тега выполните команды в Bash с Python 3.11 или новее. Для следующих проверок сохраните эту сессию и значение `ALK_QUALIFICATION_DIR`. Повторная сборка создаст новый каталог.

```bash
qualify_alk_package() {
  local VERSION
  unset ALK_QUALIFICATION_DIR
  VERSION=$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])') || return 1
  mkdir -p work && ALK_QUALIFICATION_DIR=$(mktemp -d work/qualification.XXXXXXXX) || return 1
  mkdir "$ALK_QUALIFICATION_DIR/evidence" || return 1
  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3 tools/release/build_agent_plugin.py \
    --root . \
    --version "$VERSION" \
    --out "$ALK_QUALIFICATION_DIR/agent-plugin" \
    --archive "$ALK_QUALIFICATION_DIR/agent-lifecycle-kit-agent-plugin-v${VERSION}.zip" || return 1

  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3 \
    tools/release/validate_agent_plugin_qualification.py \
    --package "$ALK_QUALIFICATION_DIR/agent-plugin" \
    --profile adapters/codex/agent_plugin_profile.json \
    --version "$VERSION" \
    --evidence "${ALK_QUALIFICATION_DIR:?}/evidence/offline.json"
}
qualify_alk_package
```

В этом режиме не запускаются процессы клиента и не выполняются вызовы модели
или сети. При совпадении пакета и профиля результатом будет
`OFFLINE_VALIDATED`.

## Проверка после установки

Установите пакет штатным способом выбранного клиента. Затем запустите проверку
ALK с профилем этого клиента:

```bash
agent-lifecycle adapter plugin-qualify \
  --adapter codex \
  --profile adapters/codex/agent_plugin_profile.json \
  --package "$ALK_QUALIFICATION_DIR/agent-plugin" \
  --project-root . \
  --out "${ALK_QUALIFICATION_DIR:?}/evidence/codex-qualification.json"
```

Проверка выполняет только команды версии и справки, указанные в профиле. Для
них используются `shell=False`, точный список разрешённых переменных окружения,
лимит десять секунд на команду и ограничение объёма вывода. Квитанция хранит
отпечатки, размеры, версии и статусы; запросы, полный вывод клиента, секреты и
абсолютные пути в неё не попадают.

Результат имеет один из статусов:

- `QUALIFIED` — пакет и проекция клиента найдены, обе безопасные команды
  завершились успешно;
- `OFFLINE_VALIDATED` — проверен только пакет;
- `BLOCKED` — пакет, проекция или сведения о версии не соответствуют профилю;
- `UNAVAILABLE` — исполняемый файл выбранного клиента недоступен.

Квитанция относится только к названному клиенту и профилю. Она не доказывает
выполнение жизненного цикла ALK, наличие проверенного плана, управляемый запуск
клиента или повышение уровня поддержки адаптера. Для таких заявлений нужны
соответствующие артефакты и гейты ALK.

## Профили

В релиз входят профили без исполняемой логики для Codex, Claude Code и Cursor.

Проверьте все профили одной командой:

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3 \
  tools/release/validate_agent_plugin_profiles.py \
  --profiles adapters/codex/agent_plugin_profile.json \
             adapters/claude/agent_plugin_profile.json \
             adapters/cursor/agent_plugin_profile.json \
  --evidence "${ALK_QUALIFICATION_DIR:?}/evidence/profiles.json"
```

Профили не могут изменять уровень зрелости адаптера или значение
`managedLaunch.status`.
Каждый профиль также содержит политику версии клиента. В поставляемых
профилях используется `mode: reported` и `accepted: any-version`: обнаруженная
версия записывается в квитанцию, но сама по себе не означает неограниченную
поддержку клиента и не даёт подтверждения жизненного цикла.

Профиль и квитанция проверки являются отдельными версиями контрактов, которые
непосредственно проверяют команды квалификации. Они намеренно отделены от
общего каталога контрактов жизненного цикла.
Поставляемые профили используют режим наблюдения. Для закрытого диапазона
версий потребуется отдельная реализованная и проверенная политика.

## Явная политика версии (2.18)

`exact` принимает одну стабильную версию, например `2.0.32`; `range` — включительный диапазон `2.0.30..2.0.32` внутри одной основной версии. Обратные диапазоны, переход между 1.x/2.x, неоднозначный вывод и суффиксы prerelease/build отклоняются. `reported: any-version` сохраняет прежний смысл: только наблюдение. `QUALIFIED` проверяет пакет и объявленную политику клиента, а не полный хост или жизненный цикл.
