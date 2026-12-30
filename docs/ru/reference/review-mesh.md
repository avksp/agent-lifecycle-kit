# Проверка несколькими моделями ИИ

Review Mesh — это дополнительный слой контрактов для независимой проверки
одного ограниченного материала несколькими моделями ИИ. Каждый проверяющий
может использовать отдельную связку адаптера и модели. Такой режим полезен,
когда плану нужно больше одного независимого взгляда на исследование, план или
подтверждения реализации, но не входит в базовый жизненный цикл. Техническое
имя команды: `review-mesh`.

Названия продуктов не ограничивают выбор: можно использовать любые доступные
связки адаптеров и моделей. Встроенные шаблоны требуют независимости по `host`
и `model`. Несколько сеансов одной модели могут дать дополнительные советы, но
не выполняют требование независимости по модели.

Поддерживаются режимы:

- `leader-draft-multi-review`: один ведущий готовит черновик плана или
  исследования, а независимые проверяющие оценивают результат.
- `parallel-research-synthesis`: несколько проверяющих независимо готовят
  варианты исследования или плана перед объединением результатов.
- `implementation-audit-panel`: несколько аудиторов проверяют подтверждения
  реализации после завершения работы.

Детерминированная рекомендация режима помогает понять, нужна ли такая проверка.
Полуавтоматический слой вокруг неё создаёт назначения проверяющим, импортирует
результаты, объединяет выводы и проверяет кворум. ALK по-прежнему не запускает
адаптеры проверяющих: оператор или обёртка хоста запускает их отдельно и
возвращает подтверждение для импорта.

Версия 1.46 добавляет шаблоны для оператора и команду `review-mesh prepare`.
Команда превращает артефакт приёма задачи, манифест плана или handoff в
локальный профиль, пакеты назначений и `agent-review-mesh-prepare-receipt.v1`.
Проверяющие по-прежнему не запускаются из ALK.

## Выбор рецензента реализации

Для роли `implementation-auditor` на этапе `implementation-audit` шаблона
`implementation-audit-panel` дополнительный хост Python HostRunner читает
`.alk/config.toml`. Для нового запуска нужен этот файл.

```toml
[review]
engine = "auto"
cross_review = "different_model"
```

С такими настройками по умолчанию хост выбирает проверенный
`ars-review-implementation`, а при его отсутствии использует `alk-verify`.
Значение `"ars"` требует ARS, `"builtin"` выбирает встроенную процедуру.
При ошибке запуска второй движок не вызывается. Модель рецензента должна
отличаться от модели исполнителя даже на другом хосте. Значение
`cross_review = "different_host"` требует также разных хостов.
Более строгие требования профиля Mesh сохраняются.

Хост предоставляет канонические маршруты автора и рецензента и изолированные
исполнители с установленными процедурами. До одобрения операции в журнале
вызовите `ReviewEngines.select` с корнем проекта, маршрутом рецензента и
`crossCheckProfile.independencePolicy` из профиля. Включите полученную привязку
в поле `reviewPolicy` квалификации и передайте те же движки в `Launch`.
Повторный импорт сохранённого ответа обходится без запуска и чтения настроек.
Назначение через CLI само по себе не запускает провайдера. У проверок выпуска
и безопасности сохраняются отдельные процедуры и требования к кворуму.

## Стабильные схемы

- `agent-review-mesh-profile.v1`
- `agent-review-mesh-assignment.v1`
- `agent-review-mesh-result.v1`
- `agent-review-mesh-synthesis.v1`
- `agent-review-mesh-quorum-receipt.v1`
- `agent-review-mesh-quorum-validation.v1`
- `agent-review-mesh-recommendation.v1`

## Рекомендация режима

Рекомендация полезна, когда оператор хочет понять, нужна ли дополнительная
проверка до включения её в план:

```bash
agent-lifecycle review-mesh recommend --text "Исследуй архитектуру и составь план"
agent-lifecycle review-mesh recommend --file task.md
agent-lifecycle review-mesh recommend --intake adapter-task-start.json
agent-lifecycle review-mesh recommend --manifest plan.manifest.json
```

Полученный артефакт может рекомендовать `off`, `leader-draft-multi-review`,
`parallel-research-synthesis` или `implementation-audit-panel`. В нём есть
этапы жизненного цикла, причины рекомендации, число проверяющих, лимиты по
токенам и ресурсам, нейтральные классы моделей и причина отказа, если
достаточно обычного жизненного цикла.

Рекомендация не даёт права на выполнение. Она не включает обязательные
контрольные точки, не создаёт назначения, не проверяет кворум, не запускает
модель, не запускает адаптеры и не запускает CLI хоста. Чтобы групповая
проверка стала обязательным подтверждением, это должно быть явно принято в
проверенном зафиксированном плане.

## Шаблоны и подготовка

Список встроенных локальных шаблонов:

```bash
agent-lifecycle review-mesh template-list
```

Текущие шаблоны:

- `leader-draft-review`: пакеты для проверки черновика плана.
- `parallel-research-synthesis`: независимые пакеты исследования перед
  объединением выводов.
- `implementation-audit-panel`: пакеты аудита реализации после появления
  результата и подтверждений.

Команда `prepare` нужна, когда профиль и назначения нужно подготовить одним
шагом:

```bash
agent-lifecycle review-mesh prepare \
  --intake intake.json \
  --template parallel-research-synthesis \
  --reviewer codex-example:architecture-reviewer:strong-reasoning \
  --reviewer claude-example:risk-reviewer:strong-reasoning \
  --reviewer opencode-glm-example:local-reviewer:local-strong-review \
  --out-dir work/review-mesh/plan-review \
  --out work/review-mesh/prepare-receipt.json
```

Идентификаторы проверяющих выше являются примерами. Конкретная модель
выбирается в выбранном CLI, например Codex, Claude Code или OpenCode. В
переносимом артефакте ALK указывайте нейтральные классы моделей:
`strong-reasoning`, `local-strong-review` и другие поддерживаемые классы.

`prepare` записывает `profile.json`, отдельный пакет для каждого проверяющего в
`assignments/` и подтверждение с `hostExecutionStarted: false`,
`modelCallsStarted: false`, `providerBrokerStarted: false`.

## Назначения, результаты, объединение выводов и кворум

После явного включения в проверенном плане ALK может координировать
подтверждения групповой проверки, не становясь посредником для моделей:

```bash
agent-lifecycle review-mesh profile --profile-id rm-profile --out rm-profile.json

agent-lifecycle review-mesh assign --intake adapter-task-start.json \
  --profile rm-profile.json \
  --mode leader-draft-multi-review --phase plan-review \
  --assignment-id RM-1 --reviewer-id claude-reviewer --out rm-assignment.json

agent-lifecycle review-mesh import-result --profile rm-profile.json \
  --assignment rm-assignment.json --reviewer-output reviewer-output.json \
  --out rm-result.json

agent-lifecycle review-mesh synthesize --profile rm-profile.json \
  --result rm-result-a.json --result rm-result-b.json --out rm-synthesis.json

agent-lifecycle review-mesh quorum --profile rm-profile.json \
  --synthesis rm-synthesis.json --min-reviewers 2 --out rm-quorum.json
```

Для локальной проверки укажите `review-mesh import-result --check-only`
с теми же входными файлами, опустив `--out`. Ответ `{"projectionValid":true}`
подтверждает возможность импорта. Проверка не даёт голоса или допуска.
В свободном тексте сохраняется проверка абсолютных путей. В замечании
передавайте JSON Pointer по сегментам с указанием схемы результата v1 или v2.
Поддерживаются поля `invocations`, `inputTokens`, `outputTokens`, `wallSeconds`
в `budgetUsage` и поле `eligible` в `roundParticipation`. Список должен быть
непустым и без повторов. Ссылка на поле схемы не подтверждает его значение.

```json
{
  "verification": "Compare usage and eligibility",
  "verificationFieldRefs": {
    "schemaVersion": "agent-review-mesh-result.v1",
    "fields": [["budgetUsage", "invocations"], ["roundParticipation", "eligible"]]
  }
}
```

Назначения являются компактными пакетами для выполнения на стороне хоста.
Импорт результатов маскирует признаки секретов и отклоняет локальные абсолютные
пути, если план явно не разрешил ссылки на локальные подтверждения. Объединение
выводов фиксирует совпадения, конфликты, принятые, отклонённые и нерешённые
замечания. Артефакт кворума может блокировать заморозку плана, аудит
реализации или финальный аудит только тогда, когда зафиксированный план требует
групповую проверку для этого этапа.

Пошаговые примеры для частых задач:
[практические сценарии групповой проверки](../review-mesh-workflow.md).

## Тредовый контекст в пакете проверки

Необязательный [мост управления тредами](optional-thread-bridge.md) может
импортировать выбранный результат хоста с ролью `optional-thread-context`. Это
удобно, когда проверяющему нужны решения или исследование из другой сессии:

```bash
agent-lifecycle thread request \
  --operation read \
  --target-hash <хеш-ссылки-на-тред> \
  --out work/thread/read-request.json
agent-lifecycle thread import \
  --request work/thread/read-request.json \
  --receipt work/thread/read-receipt.json \
  --out work/thread/context.json
```

Импортированный контекст можно передать в пакет проверяющего или поиск по
эпизодам. Его роль остаётся дополнительной: `sourceOfTruth: false` и `proof:
false`. Он не заменяет план, подтверждения приёмки или результат кворума.

## Правила контракта

Групповая проверка падает закрыто и не зависит от провайдера:

- выключен по умолчанию;
- включается только явным проверенным планом;
- носит рекомендательный характер, пока зафиксированный план не требует
  обязательного режима;
- ограничивается токенами, числом вызовов и временем выполнения;
- не является канонической поверхностью учёта `USD-cost`;
- проверяет независимость по нейтральным `hostIdentityHash` и
  `modelIdentityHash`;
- конкретные имена провайдера, модели и аккаунта не являются переносимыми
  полями идентичности.

Реализация переиспользует существующую семантику дополнительной перепроверки
для бюджетов и независимости. Групповая проверка добавляет режимы жизненного
цикла и артефакты вокруг этих проверок, но не создаёт второй механизм проверки.

## Границы

Групповая проверка не заменяет проверку спецификации, заморозку плана, аудит
реализации и финальное подтверждение. Она добавляет подтверждения только тогда,
когда задача или план явно этого требуют. Запуск CLI, учётные данные
провайдера, выбор модели и выполнение проверяющего остаются в зоне
ответственности адаптера или оператора.

Установка ALK или формулировка задачи не делают Review Mesh обязательным.
Обязательность появляется только тогда, когда проверенный зафиксированный план
требует блокирующий кворум для конкретного этапа. Если другой модели нет,
оставьте режим выключенным или используйте обычную проверку одним рецензентом.
Если независимый кворум уже требуется зафиксированным планом, отсутствие
доступных моделей является блокировкой до исправления и повторной фиксации
плана.

## Ограниченные раунды и исходы находок

План может задать `maxPlanReviewRounds` от 1 до 10. Этот бюджет относится к
проверке плана и synthesis Review Mesh, а не к попыткам задач workflow, которыми
управляет `maxTaskAttempts`. Если бюджет исчерпан при открытой находке
`MEDIUM`, `HIGH`, `CRITICAL` или `BLOCKER`, результатом будет
`REPLAN_REQUIRED`, `SPLIT_REQUIRED`, `OPERATOR_DECISION` или `BLOCKED`, но не
acceptance.

Участие проверяющего засчитывается только для schema-valid
`agent-review-verdict.v1`, связанного с полным blocking-eligible
`agent-external-job-result.v1` успешно завершившейся terminal job.
`NO_FINAL_VERDICT`, успешный exit code процесса или импорт только находок можно
учесть в расходах, но нельзя засчитать как участие или acceptance.

Каждая импортированная находка связывается с одним неизменяемым
`agent-finding-disposition.v1`: `CONFIRMED`, `REJECTED`, `UNAVAILABLE` или
`APPROVAL_REQUIRED`. Категории synthesis и согласие проверяющих не закрывают
находку. Только совпадающий `REJECTED` disposition делает открытое ложное
срабатывание неблокирующим; находка без disposition и другие открытые
Medium-or-higher находки остаются блокерами.

Поле reviewer `reproduction` остаётся недоверенной рекомендацией. Оно может
создать `agent-finding-check-proposal.v1`, но выполнение требует отдельно
одобренного и зафиксированного finding-check binding через существующую
shell-free границу процесса. Текст проверяющего никогда не становится argv.

Для статистических заявлений см. [независимость подтверждений](evidence-independence.md),
для рекомендательного учёта расходов - [эффективность проверки](review-efficiency.md).


<a id="bounded-review-handoff"></a>

## Ограниченная передача материалов review

```bash
agent-lifecycle review-mesh prepare --manifest plans/review/plan.manifest.json --template leader-draft-review --review-input review-input.json --repository-root . --out-dir work/review-01 --out work/review-01-receipt.json
```

Опциональный `--review-input` включает локальный контракт 2.19. Без этого флага
prepare/import сохраняют прежнее поведение. Нужны явные manifest, корень
репозитория и совершенно новый каталог вывода. Все входы и границы вывода
проверяются до записи. Пакет не является запуском ревьюера, доставленным
сообщением, голосом review или разрешением на исполнение.

Вход — `agent-review-input-inventory.v1` с обязательными полями:

| Поле | Контракт |
| --- | --- |
| `sourceRevision`, `phase` | Точная базовая ревизия manifest и выбранная фаза review. |
| `scope` | Ровно `kind`, `taskIds`, `changedPaths`, `acceptanceIds`, `evidenceIds`; обязательные AC/EV задач совпадают с manifest. |
| `inputs` | 1–64 уникальных ID и обычных путей относительно репозитория с фактическими `bytes` и SHA256; без алиасов и приватных данных хоста. |
| `previousFindings` | До 128 типизированных замечаний с уникальными ID; отрицательная история сохраняется. |
| `reviewChain` | По порядку `area`, `integration`, `final`; целые `roleSlots` 1–64 и `remediationSlots` 0–16 на этап. |
| `authorityRefs`, `budgetRefs` | Непустые уникальные ссылки на ID объявленных входов; они не создают новые полномочия. |

`PLAN_PACKAGE` требует все объявленные planFiles, кроме зарезервированного review,
если его ещё нет. `TASK_CHANGESET` требует текущие Git-изменения в выбранном
frozen write-set относительно базовой ревизии manifest. Все обязательные пути
исходников и ID evidence должны присутствовать. Отсутствующие/удалённые входы,
устаревшие ревизия/фаза/digest/размер, повторы ID/путей, обход путей, ссылки, секреты
в метаданных, неподдерживаемые ограничения и коллизии вывода вызывают отказ.
Непроверенное резюме не заменяет исходную authority.

Опциональные `ranges` каждого входа — упорядоченные непересекающиеся диапазоны
байтов `{start,end}`. По умолчанию выбирается весь файл. Допускается до 64
диапазонов на вход и 8 МиБ входов суммарно, индекс до 64 КиБ и пакет ревьюера до
96 КиБ. Превышение требует разделения работы до подготовки. Индекс содержит
хеши диапазонов и число частей. `iter_reading_ranges(root, index)` проверяет
идентичность входов и диапазонов и возвращает части до 8192 байт, в том числе для
JSON одной длинной строкой. Для реального review должны быть доступны все
объявленные обязательные диапазоны. Неполное чтение не означает full review.

Выходы — профиль, пакеты назначений и `reading-index.json`; исходные байты
ссылаются по пути и не копируются в prompt. Общий subject не содержит идентичность
ревьюера; digest назначения содержит её. Переназначение меняет assignment, но не
subject. Переносимость относительных путей требует наличия всех тех же байтов
под новым корнем. Статусы `SOURCE_REVISION_MATCH`, `LOCAL_ONLY`,
`LOCAL_CHANGES_REQUIRED`, `UNAVAILABLE_REQUIRES_LOCAL_INPUT` показывают доступность
в закреплённой Git-ревизии. Одного клона недостаточно для локальных входов и
незакоммиченных изменений. `localCompleteness: true` означает успех локальной
подготовки; `remoteDeliveryObserved: false` остаётся false.

## Контракт подготовленного сырого ответа

Пакеты содержат единый версионированный `responseFormat.contract` и пример,
проверенный тем же импортёром. Статус примера — SKIPPED,
`exampleIsCompletion: false`: это только формат. Возвращаются реальные замечания,
неизвестный расход — null. Сырой `reviewer-output.v1` отличается от
нормализованного `agent-review-mesh-result.v1`.

В ответе обязательны `schemaVersion`, `status`, `findings`, `contractDigest`,
`subjectDigest`, `assignmentDigest`. Coverage по умолчанию — JSON-массив всех
объявленных изменённых путей ровно по одному разу. Строка вместо массива,
отсутствие, нестроковые элементы, повторы, лишние или пропущенные пути вызывают
отказ. Неверная версия, устаревшие идентичности/digest и изменённый запрошенный
контракт отклоняются до создания файла результата. Отрицательные замечания
сохраняются. Coverage остаётся заявлением вызывающего, а не доказательством чтения.

Одно из опциональных расширений —
`responseExtensions: {coverage: {type: "array", paths: [...]}}` с нормализованными
уникальными путями. Неизвестные названия, типы и ключи ограничений запрещены.
Явный `responseContract` должен точно совпасть со сгенерированным. Используется
существующий сборщик сырых ответов без второго движка схем. Нормализованный импорт
не является положительным аудитом задачи или аттестацией независимости. См.
[безопасное создание артефактов](safe-artifact-authoring.md).

## Опциональный выбор исправления (2.46)

Профиль выключен по умолчанию; без него сохраняются артефакты v1 и их digest. В frozen `reviewMesh` объект `remedyProfile` имеет закрытую схему `agent-review-remedy-policy.v1`: `mode` (`advisory`/`required`), отсортированные выбранные `phases` (`freeze`, `implementation-audit`, `final-audit`), `maxProposalsPerFinding` (1–3), `roleScopes`, `policyDigest`. Каждая область роли содержит `role`, `modules`, `paths`, `checkIds` и соответствует существующей обязательной роли плана. Digest вычисляется `canonical_digest` без собственного поля digest. Required-фазы требуют соответствующий Review Mesh gate. Установка и локальная рекомендация не включают профиль.

Используйте существующий `review-mesh prepare` с полным manifest, `--review-input`, текущими authority-входами и корнем репозитория. Подготовка связывает всю политику и response contract с `reviewer-output.v2`; `plan-review` соответствует native `freeze`. Для невыбранных фаз остаётся v1. Прямой required assign без полного подготовленного контракта отклоняется.

Каждая находка v2 имеет устойчивый ID и конкретные предложения `AVAILABLE` либо честный `UNAVAILABLE` с причиной. Достаточно одного решения. Предложение содержит `proposalId`, инертный `action`, относительные `paths`, `rationale`, ограниченные `risks`, проверки `checks` (`checkId`, `expectation`), выведенные из требований. Команды, патчи и миграции из текста не запускаются. Проверяются исходная и очищенная структуры; выбор связывает нормализованное предложение. `UNAVAILABLE` остаётся нерешённым.

Координатор передаёт `agent-review-remedy-decisions.v1`: точные связи finding/result/assignment/independent review, выбранный вариант, причины и сравнение всех реальных непринятых альтернатив. Искусственная квота альтернатив не нужна. Выбор не разрешает исполнение, не закрывает находку и не заменяет native acceptance/finalization. Действуют существующие независимо проверенные finding dispositions.

Новые опциональные параметры существующих команд:

```text
review-mesh import-result --profile profile.json --assignment assignment.json --reviewer-output raw.json --remedy-evidence evidence/index.json
review-mesh synthesize --profile profile.json --result result.json --remedy-decisions decisions.json --remedy-evidence evidence/index.json
review-mesh quorum --profile profile.json --synthesis synthesis.json --min-reviewers 1 --remedy-evidence evidence/index.json
```

Если для задания нужен накопительный учёт, передайте привязанную к сессии
квитанцию и независимое подтверждение её источника. В объекте `usage`
пропущенные поля и `null` означают неизвестный расход. Валидатор сообщает
о них в предупреждении. Сохраняйте ранее известные счётчики и порядок
квитанций. Измеренный ноль остаётся нулём. Недоступность телеметрии
не даёт разрешения на новые вызовы.

При пропусках измерений передавайте в `sessionUsageContext.previous` историю
проверенных квитанций по порядку, включая последнее измерение каждого счётчика.
При непрерывном учёте достаточно одной предыдущей квитанции. Валидатор возвращает
известные минимумы в `knownUsageFloor` отдельно от текущих измерений.
Снижение измеренного значения по-прежнему отклоняется.

Raw import остаётся неквалифицированным кандидатом. Отдельная закрытая обёртка `agent-review-remedy-participation.v1` связывает `assignmentDigest`, `rawOutputDigest`, существующие `participation`, `independentEvidence`, `sessionUsageContext` и `qualificationDigest`. Существующие валидаторы требуют реальную успешную terminal job, review verdict, независимого producer и привязанную к сессии квитанцию провайдера. Одних ID, самодекларации или хеш-обёртки недостаточно. Квалифицированный результат сохраняет исходный кандидат. Fixtures имеют границу UNIT_ONLY и не доказывают живые вызовы.

Индекс `agent-review-remedy-evidence.v1` содержит `artifacts` с уникальными отсортированными `{kind,path,sha256,digest}` и `bundleDigest`. Разрешены assignment, result, decision, participation, disposition, recheck, delta, dependency, validation-selection, finding-binding, finding-evidence, manifest, lock, state. Пути относительны корню репозитория; symlink, stale bytes, неверный kind, дубликаты, превышение лимитов и подмена digest отклоняются. Индекс не включает себя и окружающие synthesis/quorum. Пределы: 256 находок/решений, 32 результата/роли, 3 предложения, 512 ссылок, 8 MiB на артефакт и 64 MiB суммарно; меньшие действующие лимиты сохраняются. Усечения нет.

Recheck сохраняет отдельные исходную/текущую эпохи review, соседние native attempts и реальные Git snapshot/delta-связи. Audit consumer заново вычисляет существующий read-only delta. Доказанное влияние требует объединение затронутых обязательных ролей; отсутствующее, stale, protected или неотображённое влияние даёт `FULL_AUDIT_REQUIRED`. Замена аудитора требует точных original/replacement ID, роли, причины и квалифицированной независимости. Исполнитель не принимает собственное исправление. Без native repair lineage нужен свежий полный review и новый набор решений текущего исходника. Final audit всегда свежий и полный. Экономия без сопоставимых измерений не обещается.

Фактический terminal review verdict содержит закрытый `reviewMeshBinding`: `assignmentDigest`, `profileDigest`, `responseContractDigest`, `rawOutputDigest`, `sanitizedOutputDigest`, `findingsDigest`. Output digest успешной terminal job охватывает verdict вместе с этими связями. Collector выпускает их до завершения; добавленная позднее обёртка не квалифицирует чужой raw output. Native preparation отдельно связывает точный source revision и source lineage, вычисленный из manifest.
