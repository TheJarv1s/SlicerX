# SlicerX

[![Offline tests](https://github.com/TheJarv1s/SlicerX/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/TheJarv1s/SlicerX/actions/workflows/tests.yml)
[![Windows](https://img.shields.io/badge/Platform-Windows-0078D4?logo=windows&logoColor=white)](#requirements)
[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Version](https://img.shields.io/badge/Version-0.1.1-2e6e52)](CHANGELOG.md)
[![MIT](https://img.shields.io/badge/License-MIT-298C79)](LICENSE)

[English](README.md) · **Русский**

![SlicerX logo and studio render of the real benchmark model](docs/assets/cover.png)

Локальный оптимизатор подготовки к 3D-печати поверх OrcaSlicer. Сравнивает реальную нарезку модели в разных ориентациях, вариантах компоновки, поддержек и настроек процесса. Интерфейсы: CLI, MCP и защищённый локальный REST API. Принтер, облачные API и подписка не нужны.

## Реальный эксперимент: Gothic Castle

| До — обычные поддержки | После — древовидные поддержки |
| --- | --- |
| [![OrcaSlicer: контрольная нарезка](docs/assets/before-orca.png)](docs/assets/before-orca-full.png) | [![OrcaSlicer: оптимизированная нарезка](docs/assets/after-orca.png)](docs/assets/after-orca-full.png) |

Настоящие скриншоты OrcaSlicer Preview после двух повторных нарезок в GUI. Зелёный цвет — поддержки. По клику откроется полный снимок окна с положительным общим расходом и временем.

| Повторная нарезка в GUI | Расчётное время | PETG | Поддержки |
| --- | ---: | ---: | ---: |
| Обычные поддержки, 0,20 мм | 18 ч 43 мин | 444,00 г | 236,41 г |
| Деревья, 0,24 мм | **17 ч 38 мин** | **337,58 г** | **126,52 г** |

**−24,0% пластика и −5,8% расчётного времени (1 ч 05 мин)** при повторной нарезке в GUI. Исходный CLI-эксперимент дал 444,0 → 337,6 г и 17 ч 24 мин → 14 ч 44 мин; GUI оценил время дольше, поэтому показываем более консервативный результат. Отдельная CLI-нарезка с деревьями при слое 0,20 мм экономит 22,9% пластика. Для GUI созданы отдельные тестовые копии с обязательным сбросом координаты E при относительной экструзии; исходные файлы не изменены. Это оценки слайсера, не физический замер. Перед печатью проверьте штатный профиль принтера и предупреждения. [Полный эксперимент CLI и GUI](docs/benchmark-castle.md).

## Что умеет

- Сравнивать ориентации целой детали, плоское авторазмещение и повороты отдельных объектов с сохранением взаимного расположения цветных компонентов.
- Считать расход пластика, поддержек, прайм-башни, продувки AMS, смены филамента и время по фактической статистике OrcaSlicer.
- Сравнивать обычные и древовидные поддержки, высоту слоя 0,20/0,24 мм, тип заполнения при неизменной плотности, последовательную печать и продувку в заполнение.
- Отбрасывать результаты с пропущенными объектами, потерей цвета, повреждённой геометрией, изменением защищённых настроек, выходом за стол или новыми предупреждениями.
- Сохранять отдельный 3MF и отчёт для каждого варианта; выбирать лучший по времени, материалу, отходам или балансу.

| Интерфейс | Для чего |
| --- | --- |
| CLI | Автономные эксперименты, JSON-отчёты и скрипты |
| MCP | Локальные агенты и автоматизированные рабочие процессы |
| REST | Интеграции через 127.0.0.1:8766 |

## Requirements / Требования

- Windows, Python 3.12+, [uv](https://docs.astral.sh/uv/).
- Отдельно установленный [OrcaSlicer](https://github.com/OrcaSlicer/OrcaSlicer/releases), проверенная версия **2.5.4** с `--export-statistics`. Движок и пресеты не входят в пакет.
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

`--orca` или `SLICERX_ORCA` позволяют выбрать исполняемый файл. Папка результата должна быть новой. `--search`: `orientation`, `layout`, `supports`, `settings`, `full`; бюджет 1–32 ограничивает число реальных нарезок. `--objective`: `time`, `material`, `waste`, `balanced`. `--allow-tradeoffs` разрешает сравнивать варианты, затрагивающие качество; `--allow-warnings` допускает только исходные предупреждения для аналитики. По умолчанию варианты с предупреждениями не рекомендуются. Эти флаги не разрешают запуск печати.

Результат: `report.json`, `report.md`, отдельные 3MF и логи, `best.3mf` при наличии допустимого варианта. Код выхода: 0 — рекомендация, 3 — сравнение без рекомендации, 2 — ошибка входа или инфраструктуры. `uv run slicerx inspect sliced.3mf` читает проверенную статистику.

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

Инструменты: `slicerx_submit`, `slicerx_status`, `slicerx_inspect`. Одна задача исполняется одновременно, до восьми в очереди; отчёты сохраняются в `.slicerx-jobs`. [Шаблон конфигурации](examples/mcp.json).

## Локальный REST API

```powershell
$env:SLICERX_WORKSPACE=(Resolve-Path -LiteralPath (Read-Host 'Путь к существующей папке с моделями')).Path; $env:SLICERX_API_TOKEN=[guid]::NewGuid().ToString('N'); uv run slicerx-api
```

Запросы требуют Bearer-токен. Сервер слушает только `127.0.0.1:8766`. Методы: GET /health, POST /jobs, GET /jobs/{id}, POST /inspect. [Пример тела задания](examples/job.json): укажите имя своего файла относительно рабочей папки. Запускайте один транспорт на рабочую папку: данные активных задач хранятся в процессе, завершённые отчёты на диске. Подробнее в [английском README](README.md).

## Безопасность и ограничения

SlicerX не подключается к принтеру, не отправляет G-code и не запускает печать. Не передавайте недоверенные пресеты и проекты с произвольным встроенным G-code. Сравнение ограничено одним столом и набором проверенных настроек. Сетка намеренно не упрощается; собственный импорт Orca может исправлять геометрию, исходное и импортированное число треугольников фиксируются. Прочность, адгезия, нависания, снятие поддержек и внешний вид требуют самостоятельной проверки.

## Проверка и лицензия

29 автономных тестов; CLI, MCP и REST дополнительно проверены реальными нарезками в OrcaSlicer под Windows. CI запускает автономные тесты, а не физическую печать.

```powershell
uv run --no-sync python -m unittest discover -s tests -v
```

[Проверка](VERIFICATION.md) · [История версий](CHANGELOG.md) · [MIT](LICENSE). SlicerX — независимый инструмент, не продукт OrcaSlicer или Bambu Lab.
