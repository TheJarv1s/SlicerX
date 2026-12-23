# Configuration examples / Примеры конфигурации

- `mcp.json` is a template, not a ready-to-run configuration: replace both `C:\path\to\SlicerX` and `C:\path\to\models`. In JSON, Windows separators are written as `\\`.
- `job.json` is a request body example: replace `part.3mf` with a file relative to your existing `SLICERX_WORKSPACE`. For STL, also supply three relative machine, process and filament JSON files.
- Generate an MCP config with real local paths using the PowerShell command in the [English README](../README.md#mcp-stdio) or [Russian README](../README.ru.md#mcp-stdio).

---

`mcp.json` — шаблон, замените обе условные папки на свои. В JSON используется `\\`, в обычном пути Windows — один `\`. В `job.json` замените `part.3mf` именем своей модели относительно рабочей папки. Для STL также укажите три JSON-пресета. Команда автоматического создания конфига находится в [README](../README.ru.md#mcp-stdio).
