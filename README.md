# InTouch MCP

Servidor MCP local e independiente (`stdio`) **offline-first** para inspeccionar, diseñar y modificar aplicaciones **InTouch 2012 (`10.5` / `10.6`, formato `2020`)** e **InTouch 2017 (`17.x` / `17.3`, formato `2160`)** desde un cliente MCP, usando copias de trabajo y **sin necesitar WindowMaker (`wm.exe`) para la edición normal**.

Podés pedirle a un cliente MCP que inventaríe las ventanas, encuentre referencias a un tag o prepare un cambio de resolución. El servidor lee los archivos de InTouch, trabaja sobre una copia y permite revisar los cambios antes de aplicarlos.

**Primer recorrido sin editar el proyecto**

1. Configurá el servidor con el ejemplo de abajo y conservá `--offline-only`.
2. Pedile al cliente que inspeccione el proyecto con `inspect_project` y cree una copia con `create_working_copy`.
3. Pedile que genere un reporte con `export_window_report` y consulte una ventana con `read_window_report`. Las vistas SVG son aproximaciones.
4. Para editar, revisá primero el plan que devuelve `prepare_*`. Después de aplicar el cambio, usá `compare_working_copy` para comprobar qué archivos cambiaron.

> **Privacidad**. El modo `--offline-only` bloquea las herramientas nativas de InTouch. El cliente MCP recibe los resultados de las consultas, que pueden incluir rutas, scripts, nombres de equipos y tags. Si el cliente usa un modelo remoto, revisá qué datos le envía antes de abrir un proyecto confidencial. Mantené las aplicaciones, copias, reportes y respaldos fuera del repositorio. Usá ejemplos sintéticos al compartir un problema.

## Requisitos

- **Python 3.11+** (probado con 3.12).
- **Para trabajo offline (por defecto)**: no requiere tener InTouch instalado ni cerrado (`--wm-exe` es opcional; las operaciones offline no son bloqueadas por `running_intouch()` ni por el límite legado de 114 caracteres en la ruta).
- **Solo para operaciones nativas / fallback**:
  - `apply_tag_changes`: requiere `dbload.exe` CLI (corre headless, **nunca abre WindowMaker**).
  - Fallback legado a `wm.exe` / `uidriver.py` (únicamente si falta `tagname.x`, si se usa import XML con links/scripts complejos o si aparece una construcción QuickScript aún no soportada por `qscript.py`): exige Windows con InTouch instalado, todos los procesos de InTouch cerrados (`wm.exe`, `view.exe`, `intouch.exe`, `dbdump.exe`, `dbload.exe`, `aaide.exe`), ruta de copia ≤ 114 caracteres ASCII y, si corresponde, `allow_elevation=true` (muestra el diálogo UAC estándar de Windows; el MCP nunca lo aprueba solo).

## Instalación y configuración

Desde PowerShell, en la raíz de `intouch-mcp`, ejecutá los siguientes comandos. El instalador registra `intouch-mcp.exe` y conserva `windowsmaker-mcp.exe` por compatibilidad.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[test]"
```

Para clientes compatibles, copiá [`.mcp.example.json`](.mcp.example.json) a `.mcp.json` y completá las rutas locales. En otros clientes, trasladá el comando y los argumentos a su configuración de servidores MCP. Guardá el espacio de trabajo fuera del repositorio y de los proyectos.

- `--offline-only` bloquea las operaciones nativas, incluso si se configuró `--wm-exe`. No se ejecutan WindowMaker, DBLoad, DBDump ni el controlador de interfaz. El MCP tampoco redirige `win.ini`. El ejemplo de configuración incluye esta opción. Para habilitar operaciones nativas en proyectos clásicos, quitá la opción y reiniciá el servidor.
- `--workspace`: carpeta donde se guardan pantallas, copias de trabajo, tareas y backups. (Solo si vas a usar fallback nativo a `wm.exe`/`dbload.exe`, usá una ruta ASCII corta sin comas, comillas ni `-l` para mantener `app` ≤ 114 caracteres.)
- `--project`: proyecto InTouch de origen permitido (se puede repetir). Solo se lee.
- `--wm-exe` *(opcional)*: ruta de `wm.exe` (por defecto `C:\Program Files (x86)\Wonderware\InTouch\wm.exe`). Si no existe, el servidor arranca igualmente en modo `offline_ready: true`.

## Arquitectura offline-first

| Capacidad | Cómo opera offline (`10.5`/`10.6` formato `2020` y `17.x`/`17.3` formato `2160`) | Fallback nativo (si aplica) |
|---|---|---|
| **Inspección y detección de versión** | `inspect_project` lee `app.ver`, `vers_res.inf` (binario de 22 bytes), `INTOUCH.INI` y `.win` (`rid=0x003C`). Detecta `RepositoryName` / `IDEManagedApp` en apps Modern 2017. | — |
| **Ciclo de vida y propiedades de ventanas** | `prepare_window_changes` / `apply_window_changes`: `delete`, `rename`, `duplicate`, `update_properties` y `create`/`replace` de pantallas gráficas, con animation links verificados y con scripts de ventana (`on_show`, `while_showing`, `on_hide`) en `.win` binario vía `qscript` + `tagname.x`, con títulos CP1252 (`Navegación`, `Clasificación`), alertas de referencias cruzadas (`xrefs.py`) e invalidación automática de cachés (`.wvw`, `.bmp`, `.wbk`, `.hed`, `windowcache.inf`). | `wm.exe` (import XML) únicamente para `UserInput`, `tagname.x` ausente o QuickScript no soportado |
| **Reporte `.win` y previews SVG** | `export_window_report` y `read_window_report` generan HTML, previews SVG aproximados, `appinfo.txt`, un índice `report.json` y el detalle JSON de cada ventana. Un reporte `partial` permite inspección, pero bloquea los parches de objetos. | El modo nativo permite recurrir a `wm.exe` si no hay índice. |
| **Edición lossless de objetos `.win`** | `prepare_object_changes` / `apply_object_changes`: 12 acciones que incluyen `copy_object`, `set_tooltip`, `set_archestra_properties`, `set_trend_pens`, `delete_object`, `move_resize_object`, `style_object`, `duplicate_object`, `substitute_strings`, `substitute_tags` (lockstep texto + bytecode `0x802B`/`0x802C`/`0x802D`), `set_link_expression` y `set_action_script` (compilación offline vía `qscript` + `tagname.x`). Conserva los datos binarios ajenos al cambio solicitado, incluidos los DIB de Win32 y las secciones opacas de GOT y ArchestrA. | `wm.exe` / `uidriver.py` (solo `10.5`) si falta `tagname.x` o ante construcciones QuickScript no soportadas |
| **Conversión de resolución** | `read_window_resolutions` + `prepare_resolution_changes` / `apply_resolution_changes`: reescala ventanas `.win` (geometría y `LOGFONTA` altura/ancho, preservando `0x0038`/`0x0039` nativos de símbolos ArchestrA tipo 24) y actualiza `vers_res.inf` a la resolución compatible indicada por `(target_width, target_height)` (o a la resolución de esta PC si se omiten). | — (100% offline) |
| **Diccionario de tags (`tagname.x`)** | `export_tag_dictionary`, `read_tag_dictionary`, `prepare_tag_changes` y `test_tag_changes` leen y validan semánticamente el binario `tagname.x` offline (incluyendo columnas de alarmas analógicas y `AccessName`). | `apply_tag_changes` usa `dbload.exe` CLI headless (con pinning de `win.ini`) y verifica con `dbdump.exe`; `dbdump.exe` también si falta `tagname.x` |
| **Scripts y compilador QuickScript** | `read_scripts` lee todos los scripts binarios; `prepare_script_changes` / `apply_script_changes` ejecutan `set_body` (application, condition, data_change, key, quickfunction sin parámetros y scripts de ventana), `create` (`.csc`/`.dch`), `update_metadata` (comentarios/timers), `duplicate` (incluye renombre de QuickFunction), `delete` y `substitute_tags` en lockstep mediante el compilador clean-room `qscript.py` + `bytecode.py`. *(Para `substitute_tags` en ventanas usar `prepare_object_changes`.)* | `wm.exe` / `uidriver.py` (solo `10.5`) únicamente si falta `tagname.x` o aparece una construcción QuickScript no soportada |
| **Configuración `INTOUCH.INI`** | `read_configuration` / `update_configuration` (pantalla, grilla, tiempos y bloqueo de WindowViewer). | — (100% offline) |

## Soporte de versiones de InTouch

| Capacidad | InTouch 2012 (`10.5` / `10.6`, formato `2020`) | InTouch 2017 (`17.x` / `17.3`, formato `2160`) |
|---|---|---|
| Inspección, diseño de pantallas, XML y previews SVG | Sí (100% offline) | Sí (100% offline) |
| Ventanas (`create`/`replace` gráfico, con links y scripts, `delete`, `rename`, `duplicate`, `update_properties`, títulos CP1252, `xrefs`) | Sí (100% offline) | Sí (100% offline) |
| Reportes `.win` y edición lossless de objetos (12 acciones) | Sí (100% offline) | Sí (100% offline; preserva `0x01A2` ArchestrA y `0xABCD1235` ActiveX) |
| Conversión de resolución (`target_width`, `target_height` + `vers_res.inf`) | Sí (100% offline) | Sí (100% offline) |
| Tags: export y validación (`tagname.x`) / carga (`dbload.exe` CLI) | Sí (offline + `dbload.exe` CLI) | Sí (offline + `dbload.exe` CLI) |
| Scripts: lectura, `set_body`, `create` (`.csc`/`.dch`), `update_metadata`, `duplicate`, `delete`, `substitute_tags` y compilador QuickScript (`qscript.py`) | Sí (100% offline) | Sí (100% offline) |
| Fallback legado de UI (`uidriver.py` sobre `wm.exe`, solo cuando falta `tagname.x` o hay sintaxis no soportada) | Sí (`10.5`) | No (los IDs de diálogos de `uidriver.py` están mapeados solo para `wm.exe 10.5`) |

> **InTouch 2017 Modern, Galaxy e IDE-managed**. Si se detecta `RepositoryName` o un valor activo de `IDEManagedApp`, la copia puede seguir enlazada al repositorio compartido. El servidor bloquea las operaciones nativas, incluida la importación antigua. Las operaciones offline siguen disponibles. El respaldo de carpeta abarca únicamente archivos locales. Conservá también un respaldo independiente del fabricante que incluya el repositorio.

## Modelo de seguridad

- **Separación de proyectos**. Usá un `--workspace` fuera de todos los proyectos. El servidor rechaza carpetas superpuestas, rutas redirigidas y enlaces de sistema de archivos en las copias. Un bloqueo del sistema operativo serializa las operaciones de escritura sobre las copias entre servidores que usan la misma carpeta de trabajo.
- **Preparación**. Los planes de ingeniería incluyen una huella SHA-256 del plan y de todo el árbol local de la copia, incluidas las cachés. Si cambió algún archivo, prepará el plan de nuevo. Si cambió el diccionario de tags, volvé a exportarlo. Las huellas detectan cambios accidentales. Mantené el espacio de trabajo privado, porque quien puede reescribir archivos y huellas también puede alterar estas comprobaciones.
- **Aplicación offline**. El servidor registra la tarea en `tasks/<id>/task.json` y comprueba la copia temporal `candidate` antes de editarla. Verifica el resultado, rechaza cambios en archivos ajenos a la operación e informa `changed_files`. Para publicar mueve la versión activa a `tasks/<id>/backup` y coloca la nueva en `copies/<id>/app`. Se necesitan espacio libre para una copia completa y tiempo para leer los archivos varias veces.
- **Configuración**. `update_configuration` es una operación de un solo archivo. Guarda y comprueba un `INTOUCH.INI.backup-*` antes del reemplazo. Al deshacer una tarea anterior se pueden revertir también ajustes posteriores. La carpeta reemplazada queda en `replaced_app`.
- **Modo nativo**. El servidor exige que se pueda redirigir y releer `ApplicationDirectory` en el `win.ini` de Wonderware. Los cambios nativos trabajan directamente sobre la copia con respaldo previo. Consultá el estado de la tarea hasta que termine para verificar los resultados y restablecer la configuración. Evitá abrir otra aplicación de InTouch durante la tarea.
- **Restauración**. `restore_backup(task_id)` comprueba la huella del respaldo y su vínculo con la copia y la tarea en `owner.json`. Deshacé los cambios del más reciente al más antiguo. Si hay cambios posteriores, la respuesta `confirmation_required` lista los archivos afectados y devuelve `expected_current_sha256`. Revisá la lista con el usuario y repetí la operación con esa huella sólo si aprueba el reemplazo. Si la copia vuelve a cambiar, la confirmación vence. Los respaldos anteriores sin vínculo independiente se conservan para revisión manual.
- **Ventanas**. Se bloquean las ediciones que requieren un índice ambiguo, archivos ausentes, títulos inconsistentes, registros incompletos o formatos incompatibles. Al publicar, el servidor comprueba las huellas de la carpeta anterior y de la nueva. Si detecta una diferencia intenta restituir la anterior y conserva la carpeta fallida.
- **Tags**. Antes de `apply_tag_changes` debe haber terminado con éxito `test_tag_changes` para el mismo parche y la misma copia. El servidor vuelve a comprobar los datos binarios cuando están disponibles. Un intento de validación fallido invalida el resultado anterior. Las consultas de diccionarios y reportes leen resultados guardados. Sólo `get_engineering_status` avanza una verificación nativa.
- **Historial y espacio**. `list_working_copies` incluye `task_errors`, `incomplete_copies` y `free_mb`. Si falta un registro o está dañado, se bloquean las escrituras sobre la copia afectada. Si se desconoce la copia de origen, el bloqueo alcanza al espacio de trabajo. Conservá las carpetas dañadas para inspección. La creación comprueba el espacio libre antes de copiar. Los respaldos se mantienen hasta que se descarte expresamente la copia.
- **Límites**. `verified` indica que pasaron los controles automáticos. Un cambio válido puede eliminar contenido, dejar referencias rotas o comportarse de otro modo en InTouch. Revisá las advertencias y `compare_working_copy`. Validá la aplicación en un entorno aislado antes de trasladarla. Para proteger los originales incluso ante un error del MCP, ejecutalo con una cuenta sin permisos de escritura en ellos. `discard_working_copy` elimina también los respaldos locales.

### Integridad de los proyectos generados offline

- **Plan de ventanas.** El servidor comprueba la huella del JSON validado completo, incluidos los puntos y los textos de ayuda. Después de generar la ventana compara los objetos leídos, sus estilos, enlaces, destinos, scripts compilados y temporizadores con la especificación. Volvé a preparar los planes de ventanas y resolución creados antes de estos controles.
- **Navegación.** El plan sigue el número y la identidad del destino de cada botón de mostrar u ocultar, incluso dentro de grupos. Para eliminar un destino, retirá también los enlaces que lo usan. Renombrar conserva los enlaces por número. Revisá por separado los nombres usados en scripts, en el arranque y en referencias externas. Un destino literal inexistente en un script nuevo bloquea la edición. Los destinos calculados requieren una prueba en ejecución.
- **Símbolos y controles.** La duplicación comprueba la correspondencia de cada símbolo ArchestrA, asigna nombres calificados propios y actualiza `MappingTable.aaMap` en la misma transacción. Si una ventana contiene ActiveX u OCXGOT se rechaza su duplicación porque el MCP no registra una segunda instancia. El repositorio Galaxy sigue siendo externo a la carpeta de la aplicación.
- **Lectura de binarios.** Se comprueban los delimitadores, los tamaños declarados, los dos bloques de cada programa compilado y el final de archivo. También se comprueban los registros y la lista de espacios libres de `tagname.x` cuando existe. Un reporte de ventanas `partial` sirve para diagnóstico. Las ediciones requieren una copia coherente.
- **Sustitución de tags.** Si una expresión que se va a modificar contiene identificadores numéricos, se comprueba el orden de las referencias del texto y de ambos bloques de código. Un error de `tag binding` indica una discrepancia. Revisá esa expresión y el diccionario de la copia antes de volver a intentar el cambio.
- **Cambio de resolución.** El plan calcula los bytes que pueden cambiar a partir de la geometría original y conserva una huella por archivo, incluido `vers_res.inf` cuando existe. En controles con un `RECT16` idéntico a la caja original, se actualizan ambos. Si los valores ya diferían, se conserva el dato interno. Verificá esos controles en InTouch antes de entregar la aplicación.

### Si se interrumpe una tarea

El modo nativo guarda una operación pendiente en `%LOCALAPPDATA%\Wonderware\.windowmaker-mcp.json` antes de redirigir `win.ini`. Mientras esté pendiente, otros espacios de trabajo del mismo perfil no pueden iniciar una operación nativa. Si el servidor se interrumpió en `pinning`, consultá `get_engineering_status` en el espacio propietario, o `get_import_status` para una importación antigua. El servidor restaura la ruta anterior sólo si sigue seleccionada la copia de esa tarea. Conservá el registro de recuperación hasta que la operación termine.

### Antes de imprimir

`preflight_window_report(copy_id, reference_copy_id=None)` revisa los archivos guardados sin abrir InTouch. Para comparar dos mapas, pasá como referencia otra copia de trabajo creada a partir de la aplicación importada. Se cotejan las posiciones de los símbolos en `MappingTable.aaMap`. El diagnóstico local no consulta la Galaxy ni confirma que el editor pueda dibujar cada símbolo.

- Consultá `scan_complete` y `errors` para saber qué se pudo leer. `counts` resume los hallazgos y `findings` incluye ejemplos por ventana. Cada `walk_index` cuenta también los objetos anidados y sirve para localizar el hallazgo. Para editar, usá los identificadores del reporte.
- `native_print_risk_windows` identifica las ventanas con visores de alarmas o casillas que coinciden con patrones asociados a cierres de WindowMaker 17.3. Se comprueba el identificador del ActiveX para el visor y el nombre y la estructura del control para la casilla. La detección puede omitir otras variantes. Si hay coincidencias, el MCP bloquea la impresión nativa y las ediciones que dependen de volver a imprimir. El reporte offline conserva los controles.
- `outside_canvas` y `clipped` indican cajas fuera del lienzo o parcialmente recortadas. Revisá si esas posiciones eran intencionales. `unresolved_symbol` describe un problema con el mapa local y `reference_mismatch` una discrepancia con la referencia indicada.

### Compatibilidad de reportes

Desde el esquema 2, `report.json` contiene resúmenes en `windows` y un mapa `windows_by_title` con nombres relativos de archivos `winNNNNN.json`. Los detalles contienen los objetos. `read_window_report` sigue leyendo los reportes anteriores. El formato es de inspección y no permite regenerar un archivo binario. Sólo un reporte completo queda en `verified`. Si faltan archivos, revisá `errors` y la comparación con la fuente.

En las aplicaciones con índice, `export_window_report` genera el reporte offline con un resumen `preflight`. Se verifican el índice, los detalles JSON, las páginas y las vistas SVG. La huella de las ventanas incluye el mapa de símbolos. Regenerá el reporte antes de preparar cambios si el mapa cambió o el reporte se hizo con una versión anterior.

Para el reporte nativo se comprueban el resultado del proceso, el índice, la página de aplicación y cada página con su PNG. Se admite el formato observado en WindowMaker 17.3 con una sección `Database Report`, el título de cada ventana en `Database entries used in`, dos saltos de línea HTML al final y PNG sin entrelazar. Otros formatos pueden requerir una revisión manual. Si se recupera la tarea después de reiniciar el servidor y falta el código de salida, `native_verification.exit_confirmed` queda en `false`. Una verificación de archivos no certifica el aspecto visual ni la ejecución de la aplicación.

### Pruebas prolongadas de generación

Desde la raíz del repositorio, con las dependencias de pruebas instaladas, ejecutá `python -B scripts/audit_campaign.py --cases 14400 --hours 6`. Usa proyectos sintéticos de los formatos 10.5, 10.6 y 17.3, sin abrir InTouch. Cada caso modifica una copia, vuelve a leerla, verifica el reporte, comprueba el bloqueo de una eliminación que rompería la navegación y restaura el respaldo. La duración máxima se comprueba entre lotes y se acumula al reanudar.

El avance y los registros quedan en `work/auditoria-mcp/campana/`. Para pausar al completar el lote, creá allí un archivo vacío llamado `PAUSA`. Para continuar, quitá ese archivo y repetí el comando. Ante un fallo revisá `last_log` en `estado.json` antes de reintentar. Si cambia el código durante un lote, el lote queda pendiente. El campo `versions` indica la huella de código con la que se inició cada tramo.

### Recuperación de la copia de trabajo

Los dos cambios de nombre de carpetas son independientes. Un corte entre ambos puede dejar `app` temporalmente ausente. Conservá el espacio de trabajo completo y consultá `list_working_copies` para localizar el identificador. Llamá a `get_engineering_status(task_id)` para resolver una tarea en `staging`, `publishing`, `restoring` o `rolling_back`. Durante la publicación offline o una restauración manual recupera la versión anterior si falta `app` y comprueba las huellas si ya se publicó la nueva. Si se interrumpió la reversión de un error nativo, intenta completarla con el respaldo verificado. Si el estado es ambiguo, conservá ambas carpetas para revisión manual. Ante una tarea nativa interrumpida, cerrá InTouch, consultá el estado con las operaciones nativas habilitadas y seguí las indicaciones de recuperación.

## Flujos principales

1. **Inspección y copia de trabajo**: `inspect_project` → `create_working_copy` → `get_capabilities`.
2. **Diseño y ventanas**:
   - Pantalla nueva: `create_screen` (o `create_pile_dashboard`), `update_objects`, `repeat_object_grid`, `update_window_scripts` → `prepare_window_changes {action:'create'}` → `apply_window_changes`.
   - Ventanas existentes: `prepare_window_changes` con `replace`, `rename`, `delete`, `duplicate` o `update_properties` (incluye alertas de referencias cruzadas e invalidación de `.wvw`/`.bmp`/`.wbk`/`.hed`/`windowcache.inf`).
3. **Objetos dentro de ventanas**: `export_window_report` → `read_window_report` → `prepare_object_changes` (`delete_object`, `move_resize_object`, `style_object`, `duplicate_object`, `substitute_strings`, `substitute_tags`, o link/action scripts) → `apply_object_changes`.
4. **Resolución**: `read_window_resolutions` → `prepare_resolution_changes` (`windows`, `target_width`, `target_height` opcionales) → `apply_resolution_changes`.
5. **Tags y alarmas**: `export_tag_dictionary` → `read_tag_dictionary` → `prepare_tag_changes` → `test_tag_changes` (offline sobre `tagname.x`) → `apply_tag_changes` (`dbload.exe` CLI headless + verificación).
6. **Scripts**: `read_scripts` → `prepare_script_changes` (`update_metadata`, `duplicate`, `delete`, `substitute_tags`, cuerpos de scripts) → `apply_script_changes`.
7. **Configuración y revisión**: `read_configuration` / `update_configuration`, `compare_working_copy`, `restore_backup`, `list_working_copies`, `discard_working_copy`.

> `prepare_import` / `execute_import` / `get_import_status` siguen disponibles pero están **deprecadas**: usar copias de trabajo con `prepare_window_changes` / `apply_window_changes`.

## Limitaciones conocidas

- La generación offline crea ventanas clásicas de InTouch. Para ArchestrA se admiten operaciones sobre símbolos existentes con formatos reconocidos. La creación de nuevos diseños de símbolos y el registro de ActiveX requieren las herramientas del fabricante.
- Sin escritura en vivo a PLC ni modificación directa de proyectos en producción.
- Un `replace` de ventana reconstruye la ventana desde la especificación JSON (no reproduce wizards, símbolos, bitmaps ni polígonos previos).
- Los previews SVG offline son aproximados; no son capturas nativas de WindowMaker.
- `apply_tag_changes` requiere `dbload.exe` (CLI headless) para escribir en `tagname.x`; si el servidor se reinicia en medio de una corrida de DBLoad, queda en estado `unknown_after_server_restart` y se requiere restaurar el respaldo verificado antes de seguir editando esa copia.
- Cuando se recurre al fallback legado de `uidriver.py`/`wm.exe` (solo si falta `tagname.x` o ante una construcción QuickScript no soportada por `qscript.py`): requiere sesión de escritorio interactiva, UAC, `wm.exe 10.5` y controles ActiveX registrados en la PC.

## Desarrollo

Pruebas con proyectos temporales y procesos de InTouch simulados

```bash
.venv/Scripts/python.exe -m pytest -q
```

Smoke del protocolo MCP real sobre stdio (no abre WindowMaker):

```bash
.venv/Scripts/python.exe scripts/smoke_mcp.py --project "C:\ruta\al\proyecto"
```

Smoke de ingeniería punta a punta sobre una copia nueva (usa `dbload.exe` / fallback nativo, puede pedir UAC — ejecutar solo si el usuario lo autoriza):

```bash
.venv/Scripts/python.exe scripts/engineering_smoke.py --project "C:\ruta\al\proyecto" --allow-elevation
```

### Arquitectura de módulos

Todos los módulos bajo `src/windowsmaker_mcp/` forman un **DAG estricto** (0 imports circulares, 0 imports internos diferidos).

| Módulo | Responsabilidad |
|---|---|
| `server.py` | Capa fina de tools MCP, anotaciones y manejo uniforme de errores (`@expected_errors`) |
| `engineering.py` | Copias de trabajo, motor transaccional unificado `_run_offline_transaction`, tareas nativas, backups, verificación y `compare_working_copy` |
| `workspace.py` | Revisiones de pantallas, allowlist de proyectos, inspección offline e import legado |
| `design.py` | Modelo tipado de pantalla (`Screen`/`Graphic`), XML documentado de WindowMaker y preview SVG |
| `project_meta.py` | Detección offline de versión (`app.ver`, `vers_res.inf` 22B, `INTOUCH.INI`, `.win` `rid=0x003C`) y alertas 2017 Modern/Galaxy |
| `common.py` | Primitivas puras compartidas (`atomic_write_bytes`, `remove_tree`, `COLORREF`, lexer QuickScript, validación de nombres/rutas, índice de ventanas, JSON) |
| `tlv.py` | Parser, streamer y serializador binario TLV lossless para `.win` y scripts (preserva DIBs `0x00D0` y GOT `0xABCD1235` + codecs de texto) |
| `winfiles.py` | Motor offline de `.win` y `ww_wdws.ndx` (`delete`, `rename`, `duplicate`, `update_properties`, títulos CP1252 e invalidación de `.wvw`/`.bmp`/`.wbk`/`.hed`/`windowcache.inf`) |
| `winbuilder.py` | Generador binario `.win` 100% offline para pantallas gráficas, con animation links y scripts de ventana (InTouch 2012 `2020` y 2017 `2160`) |
| `winobjects.py` | Parser de objetos `.win`, generador de reportes offline/SVG y editor lossless (12 acciones) |
| `windows.py` | Planificación de comandos de ventanas (offline y archivos de comandos) y parser de reportes |
| `report_audit.py` y `native_report.py` | Comprobaciones de integridad de reportes offline y nativos |
| `objects.py` | Planificación y verificación de cambios de objetos en ventanas existentes |
| `resolution.py` | Lectura y conversión 100% offline de resolución de `.win` y `vers_res.inf` a cualquier `(target_width, target_height)` |
| `tagdb.py` | Lector binario offline de `tagname.x`, exportador CSV compatible con DBDump y validador semántico de parches |
| `binscripts.py` | Lectura offline de todos los scripts binarios (`.csc`, `.dch`, `.nmd`, `.ksc`, `.oes`, `applogic.lgc`, `.win`) |
| `scriptfiles.py` | Editor offline de metadatos y ciclo de vida de scripts (`update_metadata`, `duplicate`, `delete`, planificación offline) |
| `bytecode.py` | Decodificador de referencias de tags en bytecode `0x802B`/`0x802C`/`0x802D` y motor offline `substitute_tags` en lockstep |
| `qscript.py` | Compilador clean-room de QuickScript a bytecode Stream 1 / Stream 2 para expresiones, links, action scripts y cuerpos de scripts |
| `xrefs.py` | Escáner offline de referencias cruzadas de ventanas (`delete`/`rename` impact warnings) |
| `native.py` | Lanzamiento restringido de ejecutables del fabricante (`dbload.exe` CLI, fallback `wm.exe`/`dbdump.exe`), UAC y pinning de `win.ini` |
| `uidriver.py` | Driver legado de interfaz de WindowMaker (solo `wm.exe 10.5`, fallback cuando falta `tagname.x` o ante sintaxis QuickScript no soportada) |
