# Лестница проверок

Лестница проверок выбирает минимальный разрешённый набор быстрой обратной
связи для изменённых файлов, сохраняя полный релизный гейт. Выбор
детерминирован, работает только для чтения и не содержит команд: ALK возвращает
ID проверок, но не выполняет строки команд.

## Зафиксированные входы

План с включённой лестницей объявляет оба необязательных поля в `validation`:

- `checkCatalog`: закрытый объект `agent-validation-check-catalog.v1`, где
  стабильный ID связан с digest одной точной строки `validation.commands`;
- `validationLadderProfile`: путь и digest закрытого
  `agent-validation-ladder-profile.v1`, который связывает буквальные префиксы
  репозитория с ID уровней `TASK_FAST`, `TASK_ACCEPTANCE` или `RELEASE_FULL`.

Поля задаются только вместе и входят в plan lock. Профиль не содержит команд.
Glob-пути, неизвестные ID, противоречивые дубликаты, нечитаемые или устаревшие
байты профиля и несовпадающий lineage plan/lock блокируют выбор.

## Выбор проверок

```bash
agent-lifecycle workflow validation-select \
  --state <run.state.json> \
  --task <task-id> \
  --manifest <plan.manifest.json> \
  --lock <plan.lock.json> \
  --snapshot <task-change-set.json> \
  --out <validation-selection.json>
```

Результат `agent-validation-selection.v1` содержит уровень и ID проверок, а
также `commandsExecuted: false` и `stateWritten: false`. Хост или оператор
сопоставляет ID с зафиксированным каталогом, выполняет точные команды и
сохраняет обычное evidence. Сам selector не принимает задачу.

## Консервативный минимум

План без необязательного профиля выбирает `RELEASE_FULL`. Валидный профиль без
совпадения также выбирает `RELEASE_FULL`. Изменения защищённых путей релиза,
безопасности, архитектуры, политик, контрактов, документации и публикации
всегда требуют `RELEASE_FULL`; дополнения профиля могут только расширять этот
набор.

Для плана с включённой лестницей финализация требует свежий
`agent-release-full-validation-receipt.v1`, переданный через `workflow finalize
--release-full-receipt`. Набор пройденных ID должен точно совпадать с полным
обязательным набором, а lineage plan, lock, source, текущего дерева и каталога
должен совпадать. Фокусные receipts его не заменяют, а существующие post-merge
publication gates остаются отдельными.

## Как получить отпечаток релизного дерева в Python

Для запуска v7 в фазе `FINAL_AUDIT` укажите файл состояния после регистрации
итогового аудита. Выполняйте пример вне рабочей копии с установленным ALK.

```python
from pathlib import Path
from agent_lifecycle.workflow.audit_evidence import release_current_tree_digest

state = Path("/absolute/path/to/run.state.json")
before = release_current_tree_digest(state)
# Выполните все обязательные проверки каталога и соберите доказательства.
after = release_current_tree_digest(state)
if before != after:
    raise RuntimeError("Дерево релиза изменилось во время проверок")
```

Сохраняйте логи вне рабочей копии. В момент обоих замеров файл квитанции
должен отсутствовать. Само совпадение отпечатков не подтверждает успех
проверок. Только если все обязательные проверки прошли на том же дереве,
запишите `after` в поле `currentTreeDigest` новой квитанции. Выберите отдельный
игнорируемый Git путь вне областей записи задач и выходных файлов контроллера.
При завершении ALK проверит квитанцию и заново вычислит отпечаток. Функция
не запускает проверки и не даёт разрешения на публикацию.

После независимого итогового аудита передайте квитанцию при финализации. Подставьте актуальные ревизии и пути своего запуска. Пример предполагает, что план не требует дополнительных квитанций.

```bash
agent-lifecycle workflow finalize \
  --state work/run.state.json \
  --operation-id finalize-op \
  --expected-revision 7 \
  --source-revision "$(git rev-parse HEAD)" \
  --final-audit work/final-audit.json \
  --proof work/final-proof.json \
  --release-full-receipt work/release-full.json \
  --reason "accepted release evidence"
```
