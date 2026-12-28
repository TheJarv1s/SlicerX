# SlicerX

[![Offline tests](https://github.com/TheJarv1s/SlicerX/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/TheJarv1s/SlicerX/actions/workflows/tests.yml)
[![Windows](https://img.shields.io/badge/Platform-Windows-0078D4?logo=windows&logoColor=white)](#requirements)
[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Version](https://img.shields.io/badge/Version-0.5.0-2e6e52)](CHANGELOG.md)
[![MIT](https://img.shields.io/badge/License-MIT-298C79)](LICENSE)

[English](README.md) · **Русский**

![SlicerX logo and studio render of the real benchmark model](docs/assets/cover.png)

Локальный оптимизатор подготовки к 3D-печати поверх OrcaSlicer. Сравнивает реальную нарезку модели в разных ориентациях, вариантах компоновки, поддержек и настроек процесса. Интерфейсы: CLI, MCP и защищённый локальный REST API. Принтер, облачные API и подписка не нужны.

## Реальный эксперимент: Gothic Castle

| До — обычные поддержки | После — древовидные поддержки |
| --- | --- |
| [![OrcaSlicer: контрольная нарезка](docs/assets/before-orca.png)](docs/assets/before-orca-full.png) | [![OrcaSlicer: оптимизированная нарезка](docs/assets/after-orca.png)](docs/assets/after-orca-full.png) |

Настоящие скриншоты OrcaSlicer Preview после двух повторных нарезок в GUI. Зелёный цвет — поддержки. По клику откроется полный снимок окна с положительным общим расходом и временем.

| Bambu-mode CLI / GUI | Расчётное время | PETG | Поддержки | Слои |
| --- | ---: | ---: | ---: | ---: |
| Обычные поддержки, 0,20 мм | 17 ч 24 мин 29 с | 444,00 г | 236,41 г | 1107 |
| Деревья, 0,24 мм | **14 ч 44 мин 13 с** | **337,58 г** | **126,52 г** | 814 |

**−24,0% пластика (23,97%) и −15,3% расчётного времени (15,34%)** в CLI и GUI OrcaSlicer 2.5.4 с корректным пресетом вендора Bambu P1S (`62669,7 с → 53053,4 с`, `444,00 г → 337,58 г`). Предыдущий просмотр в GUI в generic-режиме без пресета вендора показывал `18 ч 43 мин → 17 ч 38 мин` (**−5,8% времени**, те же **−24,0% пластика**); подробности в [отчёте о совместимости 3MF](docs/project-roundtrip.md) и [полном эксперименте CLI и GUI](docs/benchmark-castle.md). Отдельная CLI-нарезка с деревьями при слое 0,20 мм экономит 22,9% пластика. Это оценки слайсера, не физический замер. Перед печатью проверьте штатный профиль принтера и предупреждения.

## Что умеет

- Сравнивать ориентации целой детали, плоское авторазмещение и повороты отдельных объектов с сохранением взаимного расположения цветных компонентов.
- Считать расход пластика, поддержек, прайм-башни, продувки AMS, смены филамента и время по фактической статистике OrcaSlicer.
- Сравнивать обычные и древовидные поддержки, высоту слоя 0,20/0,24 мм, тип заполнения при неизменной плотности, последовательную печать и продувку в заполнение.
- Отбрасывать результаты с пропущенными объектами, потерей цвета, повреждённой геометрией, изменением защищённых настроек, выходом за стол или новыми предупреждениями.
- Сохранять отдельный 3MF и отчёт для каждого варианта; выбирать лучший по времени, материалу, отходам или балансу.

| Интерфейс | Для чего |
| --- | --- |
| AXI CLI | Компактный TOON/JSON-вывод, обнаружение команд и двухфазный запуск ([руководство](docs/axi-cli.md)) |
| MCP | Локальные агенты и автоматизированные рабочие процессы (7 инструментов) |
| REST | Интеграции через авторизованный `127.0.0.1:8766` |

## Requirements / Требования

- Windows, Python 3.12+, [uv](https://docs.astral.sh/uv/).
- Отдельно установленный [OrcaSlicer](https://github.com/OrcaSlicer/OrcaSlicer/releases), проверенные версии **2.5.4+** и **2.5.5** с `--export-statistics`. Движок и пресеты не входят в пакет.
- Однопластинный нативный 3MF со встроенными настройками или STL и три полных JSON-пресета.

## Установка

```powershell
git clone https://github.com/TheJarv1s/SlicerX.git
cd SlicerX
uv sync --locked --extra mcp
uv run slicerx --help
```

**О путях в примерах:** выполняйте команды CLI из папки, куда клонировали SlicerX (после `cd SlicerX`). Имена `part.3mf`, `part.stl` и `machine.json` / `process.json` / `filament.json` приведены для примера: замените их своими существующими файлами модели и экспортированными пресетами. Можно указывать относительные пути (от текущей папки) или свои абсолютные пути Windows. Пути с пробелами заключайте в кавычки. Папка результата должна быть новой. Необязательно устанавливать SlicerX на диск D: или в любую другую конкретную папку.

### Оптимизация

```powershell
uv run slicerx optimize part.3mf --out comparison-01 --search full --budget 12 --objective balanced
```

Для STL обязательны три полных экспортированных JSON-пресета, включая тип стола в настройках процесса:

```powershell
uv run slicerx optimize part.stl --out comparison-02 --machine machine.json --process process.json --filament filament.json --search supports
```

`--orca` или `SLICERX_ORCA` позволяют выбрать исполняемый файл. Папка результата должна быть новой. `--search`: `orientation`, `layout`, `supports`, `settings`, `full`; бюджет 1–32 ограничивает число реальных нарезок. `--objective`: `time`, `material`, `waste`, `balanced`. `--allow-tradeoffs` разрешает ранжировать варианты, затрагивающие качество; без этого флага лучший валидный `review: yes`-кандидат подсвечивается в поле `review_alternative`. `--warning-policy {no-new,strict,allow}` (по умолчанию `no-new`) управляет предупреждениями: `no-new` допускает унаследованные от baseline предупреждения, но отсекает новые; `strict` блокирует любые; `allow` (или алиас `--allow-warnings`) допускает все только для аналитики. Эти флаги не разрешают запуск печати.

Результат: `report.json`, `report.md`, отдельные 3MF и логи, `best.3mf` (проверенная нарезка) и `best-project.3mf` (редактируемый проект без кэша G-code и статистики) при наличии допустимого варианта. По умолчанию CLI выводит **компактный TOON**; JSON включается через `--format json`, полный дамп профилей и хешей — через `--full`. Открывайте второй файл как проект OrcaSlicer с установленным соответствующим профилем принтера; проверяйте предупреждения о профиле. [Совместимость 3MF и оценка времени](docs/project-roundtrip.md). Коды выхода: `0` — рекомендация, `3` — сравнение без рекомендации, `2` — ошибка входа/конфликт/инфраструктура, `4` — `outcome-unknown`. `uv run slicerx inspect sliced.3mf` читает проверенную статистику.

## AXI CLI

В SlicerX 0.5.0 развит CLI для агентов (подготовлен для каталога `axi.md`, без заявлений об официальной сертификации). Полное описание контрактов, кодов выхода, HTTP-статусов и примера PowerShell — в [docs/axi-cli.md](docs/axi-cli.md).

- Обнаружение: `slicerx` / `slicerx home`, `slicerx --version`, `slicerx doctor`, `slicerx operations [--query <term>]`, `slicerx schema <operation>`.
- Умный Stage 1 и ограничения: однопроходный пре-ранжировщик 6 ориентаций и неортогональных SO(3)-граней (`face-1`, `face-2`; `is_multicolor` + `multicolor_slices` по осям X/Y/Z для раскрашенных и многочастных AMS `.3mf`), цели `--objective {balanced,fast,cheap,low-waste,strong}` (алиасы `time`, `material`, `waste`, `strength`), `--lock-z`, `--no-supports`, `--max-time <sec>`, `--max-waste <g>`, `--no-non-orthogonal`, `--printer-profile <name|auto>`, `--repair {auto,always,off}`, `--multi-plate {auto,off}` (по умолчанию `auto`).
- Анализ адгезии 1-го слоя: потоковый парсер G-code классифицирует `adhesion_risk` (`low`/`medium`/`high`, включая `support_cradled` для одностольных и многостольных архивов), блокирует *новый* `high`-риск без `--allow-adhesion-risk` и автоматически добавляет `adhesion-brim` (`review: yes`) при риске `medium`/`high`.
- Двухфазное выполнение и квитанции: `slicerx plan ... --save-plan plan.json`, затем `slicerx execute --plan plan.json --out <new-dir> --confirm --request-id <id>` (атомарные `at-most-once`-квитанции, `--workers 1..4` для параллельной нарезки, `--warning-policy {no-new,strict,allow}`).
- Проверка, экспорт и очередь: `slicerx inspect <file>`, `slicerx verify <target> [--source <input>]`, `slicerx diff <baseline> <candidate>`, `slicerx export-candidate <run_dir> <candidate> [--out <path.3mf>]`, `slicerx jobs list|status|receipt`.
- Альтернативы, многообъектность и многостольный AMS: Stage 2 оценивает ориентацию каждого объекта отдельно (`items-best-orient`), генерирует `multi-plate-split` (`group: "plate"`, `review: yes`) для смешанных и разноцветных AMS-сцен, добавляет проверенные рычаги (`ams-flush-support`, `ams-flush-infill`, `ams-flush-multiplier`, `ams-tower-compact`, `strong-walls`, `strong-infill`, `infill-light`) и автоматически комбинирует 2 лучших совместимых улучшения (`combo-*`). Без `--allow-tradeoffs` лучший валидный кандидат подсвечивается в `review_alternative` и экспортируется командой `slicerx export-candidate` без повторного запуска OrcaSlicer.
- Формат вывода: по умолчанию компактный **TOON**, для JSON передавайте `--format json`, для полного ответа — `--full`.

```powershell
uv run slicerx optimize part.3mf --out comparison-01 --format json --workers 2
```

## MCP stdio

Укажите существующую рабочую папку с моделями. Пути к моделям и пресетам в MCP должны быть относительными внутри неё, а не обязательно внутри папки установки SlicerX.

**Рекомендуется:** автоматически сформируйте JSON с вашими реальными путями. Выполните команду из папки SlicerX после `uv sync --locked --extra mcp`. Когда появится запрос, введите путь к существующей папке с моделями. Скопируйте полученный JSON в конфигурацию MCP-клиента (если уже есть другие серверы, добавьте только запись `slicerx`).

```powershell
$root=(Get-Location).Path; $workspace=(Resolve-Path -LiteralPath (Read-Host 'Путь к существующей папке с моделями')).Path; @{mcpServers=@{slicerx=@{command=(Join-Path $root '.venv\Scripts\python.exe');args=@('-m','slicerx.mcp_server');env=@{SLICERX_WORKSPACE=$workspace}}}} | ConvertTo-Json -Depth 6
```

**Ручной пример (замените оба пути):** `C:\path\to\SlicerX` — условная папка установки, `C:\path\to\models` — условная папка с моделями. В JSON обратная косая черта экранируется двойной `\\`, а в реальном пути Windows используется один `\`.

```json
{
  "mcpServers": {
    "slicerx": {
      "command": "C:\\path\\to\\SlicerX\\.venv\\Scripts\\python.exe",
      "args": ["-m", "slicerx.mcp_server"],
      "env": {"SLICERX_WORKSPACE": "C:\\path\\to\\models"}
    }
  }
}
```

Инструменты (7): `slicerx_submit`, `slicerx_status` (компактный ответ по умолчанию, `full=True` для полного отчёта), `slicerx_inspect` (`full=True` для полного профиля), `slicerx_doctor`, `slicerx_plan`, `slicerx_verify`, `slicerx_diff`. Одна задача исполняется одновременно, до восьми в очереди; отчёты сохраняются в `.slicerx-jobs`. [Шаблон конфигурации](examples/mcp.json).

## Локальный REST API

```powershell
$env:SLICERX_WORKSPACE=(Resolve-Path -LiteralPath (Read-Host 'Путь к существующей папке с моделями')).Path; $env:SLICERX_API_TOKEN=[guid]::NewGuid().ToString('N'); uv run slicerx-api
```

Запросы требуют Bearer-токен (браузерный заголовок `Origin` отклоняется с `403`). Сервер слушает только `127.0.0.1:8766`. Методы: `GET /health`, `GET /doctor`, `GET /jobs`, `GET /jobs/{id}`, `POST /jobs` (поддержка `Idempotency-Key`: `400` при несовпадении с `request_id` в теле, `409` при конфликте или `outcome-unknown`), `POST /inspect`, `POST /plan`, `POST /verify`, `POST /diff`. По умолчанию ответы компактные; `?full=1` доступен на `GET /jobs`, `GET /jobs/{id}`, `POST /inspect` и `POST /jobs`. [Пример тела задания](examples/job.json): укажите имя своего файла относительно рабочей папки. Запускайте один транспорт на рабочую папку: данные активных задач хранятся в процессе, завершённые отчёты на диске. Подробнее в [английском README](README.md) и [docs/axi-cli.md](docs/axi-cli.md).

## Безопасность и ограничения

SlicerX не подключается к принтеру, не отправляет G-code и не запускает печать. Не передавайте недоверенные пресеты и проекты с произвольным встроенным G-code. Сравнение ограничено одним столом и набором проверенных настроек. Сетка намеренно не упрощается; собственный импорт Orca может исправлять геометрию, исходное и импортированное число треугольников фиксируются. Прочность, адгезия, нависания, снятие поддержек и внешний вид требуют самостоятельной проверки.

## Проверка и лицензия

131 автономный тест; CLI, MCP и REST дополнительно проверены реальными нарезками в OrcaSlicer под Windows. CI запускает автономные тесты, а не физическую печать.

```powershell
uv run --no-sync python -m unittest discover -s tests -v
```

[Проверка](VERIFICATION.md) · [История версий](CHANGELOG.md) · [MIT](LICENSE). SlicerX — независимый инструмент, не продукт OrcaSlicer или Bambu Lab.
