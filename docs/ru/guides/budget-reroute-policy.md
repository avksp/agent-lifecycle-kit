# Политика перенаправления при превышении бюджета

При регистрации и приёмке готовой работы в процессе v7 отсутствие счётчиков
(`model-usage-unavailable`) и перерасход токенов (`model-usage-token-overrun`)
сами по себе дают предупреждение и не блокируют `task-result` или `task-accept`.
Сохраните известный расход, отметьте недостающие значения как неизвестные
и учтите перерасход при следующем планировании. Требования к доказательствам
и независимому ревью сохраняются.

Перед новым вызовом модели проверьте действующие полномочия и лимиты.
Если есть ожидающее решение по бюджету, сначала завершите его обработку.
Предупреждение не разрешает дополнительные расходы.

## Режимы

`agent-lifecycle-budget-exceeded-policy.v1` поддерживает:

- `manual`: пауза в `WAITING_FOR_BUDGET_DECISION` с разрешёнными operator actions;
- `auto`: детерминированный выбор одного bounded action из policy.

Для учёта ресурсов доступны:

- `metered`: требуется положительный `budgetCapUsd`; optional `meteredAskThreshold` только advisory и должен быть ниже hard cap;
- `subscription`: требуется `maxInvocations` и хотя бы один из `maxBillableTokens` или `maxWallSeconds`;
- `local`: те же resource caps, что у `subscription`, но USD cap не требуется.

`meteredAskThreshold` допустим только в `budgetModes.metered`. Subscription и local используют tokens, invocations и wall-clock caps; они не должны наследовать денежные thresholds.

## Проверка ручной политики до запуска

Выполните `agent-lifecycle workflow budget-policy-check --policy policy.json`.
При корректной структуре ответ сохраняет статус `PASS` и код выхода 0.
В 2.54 необязательное поле `warningCodes` предупреждает о двух ситуациях.

- `manual-no-applicable-action` означает, что разрешено только
  `continue-same-route`, а применить новый лимит нельзя.
- `manual-no-critical-review-action` означает, что остаётся только
  `reroute-cheaper`, запрещённое для критического ревью.

Команда не получает сведения о задаче. До запуска убедитесь, что есть
разрешённое действие и необходимые для него документы. Проверка сохраняет
политику и не снимает ручную паузу.

## Ручная пауза

```bash
agent-lifecycle workflow budget-decision \
  --state work/<run>/workflow/run.state.json \
  --task WS-01 \
  --operation-id budget-decision-WS-01-attempt-1 \
  --expected-revision 7 \
  --source-revision <git-sha> \
  --model-usage-receipt work/WS-01/attempt-1/model-usage-receipt.json \
  --budget-policy policies/budget-exceeded-policy.json \
  --receipt work/WS-01/attempt-1/budget-decision.json \
  --reason "route token cap exceeded"
```

Команда записывает `agent-lifecycle-budget-decision-receipt.v1`, переводит run в `WAITING_FOR_BUDGET_DECISION` и устанавливает `blocker.code` в `BUDGET_DECISION_REQUIRED`.

## Применение решения

```bash
agent-lifecycle workflow budget-decision \
  --state work/<run>/workflow/run.state.json \
  --task WS-01 \
  --operation-id budget-apply-WS-01-attempt-1 \
  --expected-revision 8 \
  --source-revision <git-sha> \
  --action reroute-stronger \
  --decision-receipt work/WS-01/attempt-1/budget-decision.json \
  --route-decision work/WS-01/attempt-1/reroute-decision.json \
  --receipt work/WS-01/attempt-1/budget-decision-applied.json \
  --operator-identity-hash <redacted-operator-hash> \
  --reason "operator selected stronger route"
```

При успешном применении ALK создаёт вторую неизменяемую квитанцию
`agent-lifecycle-budget-decision-receipt.v1`. Она связывает исходную
квитанцию с действием, в ручном режиме фиксирует идентификатор оператора
и при необходимости указывает решение о новом маршруте или пакет разделения задачи.

В 2.54 при попытке применить `continue-same-route` с корректным файлом
`--cap-deltas` после остальных проверок ALK возвращает
`budget-cap-enforcement-unavailable`. Лимиты и ревизия состояния остаются
прежними. Процесс сохраняет статус `WAITING_FOR_BUDGET_DECISION`.

## Критическое ревью

При успешной паузе ALK записывает решение, ожидающее применения.
Если в автоматическом режиме включены `criticalReview` и
`forbidDowngradeForCriticalReview`, а по умолчанию задано `reroute-cheaper`,
ALK выбирает первое разрешённое действие в порядке `reroute-stronger`,
`split-task`, `continue-same-route`, `abort`. Если ни одно из них не разрешено,
выбор завершается ошибкой. При автоматическом выборе `continue-same-route` ALK возвращает
`budget-cap-enforcement-unavailable` до записи паузы. Ревизия и счётчик
перенаправлений не меняются. ALK не переключается на `abort`. Сохраните
исходную квитанцию расхода для регистрации готового результата. Отказ не
разрешает новый вызов модели и не снимает ранее записанную паузу.

Для критического ревью действие `reroute-cheaper` запрещено даже при
отключённом автоматическом выборе альтернативы. Если автоматика выбрала
это действие, ALK возвращает `budget-critical-downgrade` до записи паузы.
В ручном режиме ALK по-прежнему останавливается для решения оператора.
Заранее проверьте, что политика разрешает хотя бы одно действие, применимое
к текущей задаче.

## Локальная конфигурация

Конкретные provider names, subscription tiers, local model names и personal limits хранятся в host-local policy files или live evidence. Portable plans и workflow state должны содержать neutral actions, redacted model hashes и policy digests.
