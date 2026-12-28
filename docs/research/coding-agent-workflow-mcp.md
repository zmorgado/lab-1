# Flujos de Trabajo de Agentes de Código, el MCP de `lab-1` e Investigación sobre Repositorios Privados

Nota de investigación que analiza cómo ejecutan tareas los agentes de código modernos, dónde encaja `lab-1` tanto **dentro** del loop del agente (MCP) como **fuera** de él (instancia de auditoría de terceros), y cómo el mismo pipeline podría extenderse a bases de código empresariales privadas mediante Sourcegraph / Zoekt.

> Estado: **Etapa de investigación** — enmarcando la evolución central de `lab-1` como un **MCP en torno a GitHub** (evaluando en paralelo los tracks *in-loop* y de auditoría de terceros), con **Sourcegraph** posicionado como una futura **expansión v3.0** para bases de código empresariales privadas.

### Marco de Versiones

| Versión | Alcance | Motor de Búsqueda | Superficie de Entrega |
| :--- | :--- | :--- | :--- |
| **v1.0 (Actual)** | Búsqueda manual de snippets y confirmación de tags | GitHub público (`search/code`) | Interfaz web (`frontend/` + `backend/`) |
| **v2.0 (MCP Central)** | Fundamentación automatizada de agentes y auditoría en torno a GitHub (Tracks A y B) | GitHub público (`search/code`) | Servidor MCP + instancia opcional asíncrona de auditoría de PRs |
| **v3.0 (Expansión)** | Repositorios empresariales privados, búsqueda multi-host y auditorías sobre repos dorados internos | **Sourcegraph** (o **Zoekt** auto-hospedado) | MCP on-prem / VPC y sidecar de auditoría en CI |

---

## 1. Motivo: Romper los Ciclos Autorreferenciales

Los agentes de código modernos tienen un desempeño sólido en una primera pasada, pero se estancan repetidamente en **ciclos autorreferenciales** (*model-distribution tunnel vision*), exactamente el problema planteado en [`README.md`](../../README.md#objective):

1. **Ciclos de debugging:** Un test falla, el agente parchea un síntoma, se rompe otro caso y vuelve a parchear. Como su propio borrador defectuoso permanece dentro de la ventana de contexto (anclando cada token subsiguiente) y cada reescritura se muestrea desde los mismos pesos del modelo, el agente orbita su diseño inicial en lugar de cuestionarlo.
2. **Cambios arquitectónicos y refactors:** Cuando se le pide rediseñar, endurecer o replantear un módulo, el modelo critica y regenera desde la misma distribución de probabilidad. Incluso cuando escribe tests unitarios para verificar el refactor, esos tests heredan los mismos puntos ciegos porque el mismo modelo escribió ambas cosas.

**Qué cambia `lab-1`:** En lugar de pedirle al modelo *otra propuesta generada*, `lab-1` inyecta **evidencia externa probada en campo** dentro del contexto: código real de otros repositorios que resuelve el *mismo problema de manera distinta* (emparejado por similitud funcional mediante aislamiento AST + embeddings UniXcoder, no solo por palabras compartidas). Eso desplaza el trabajo del agente de *"adivinar qué podría estar mal en mi propio código"* a *"comparar mi código contra alternativas concretas que ya funcionan"*.

---

## 2. Cómo Funcionan los Agentes de Código: Dos Niveles de Zoom

### 2.1 El Loop Mecánico (El Harness del Agente)

Un LLM no ejecuta un loop por sí solo. El **harness** (Claude Code, Cursor, Codex CLI, Windsurf, Cline, etc.) envuelve al modelo en un bucle `while` persistente:

```mermaid
flowchart TD
    A["1. Armado de Contexto (Prompt de sistema + Reglas fijadas + Esquemas MCP + Historial)"] --> B["2. Turno del LLM (Razonamiento + Decisión)"]
    B -->|"Emite tool_use"| C["3. Compuerta de Permisos y Hooks PreToolUse"]
    B -->|"Texto final (end_turn)"| Z["Salida hacia el Humano"]
    C --> D["4. Ejecución de Herramienta (SO local / Shell / MCP RPC)"]
    D --> E["5. Hooks PostToolUse y Observación (Agregar tool_result)"]
    E --> F["6. Compactación de Contexto (Truncar/Resumir si se acerca al límite de ventana)"]
    F --> A
```

**Implicancias operativas para el diseño del MCP:**
- Cada llamada al MCP cuesta un turno completo del loop y agrega su payload al historial de conversación hasta que ocurre una compactación.
- Devolver salidas verbosas o demasiados candidatos acelera el crecimiento del contexto y la compactación, degradando el razonamiento en turnos posteriores. Las respuestas del MCP deben mantenerse acotadas (p. ej., 3–5 subárboles rankeados, no 20 archivos crudos).

---

### 2.2 Los 5 Loops de Ingeniería Anidados

Dentro de ese único loop mecánico, los agentes de código atraviesan **cinco sub-loops de comportamiento** con cadencias y modos de fallo distintos:

| Loop | Modo y Cadencia | Qué Ocurre | Modo de Fallo Típico |
| :--- | :--- | :--- | :--- |
| **1. Exploración** | Solo lectura · Rápido | `glob` → `grep`/LSP → `read_file` → rastrear imports/llamadores; opcionalmente llamar a MCPs de documentación (p. ej., Context7) o lanzar un subagente Explorador. | Explorar de menos (reinventar un helper existente) o inundar el contexto con archivos irrelevantes. |
| **2. Planificación** | Solo lectura · Validado por humano | Sintetizar arquitectura, interfaces, cambios de archivos y plan de tests (Plan Mode) antes de mutar código. | Comprometerse con un diseño frágil en dominios desconocidos o complejos sin patrones de referencia externos. |
| **3. Micro-edición** | Escritura · Milisegundos–segundos | Aplicar parches puntuales (`edit_file`) → diagnósticos LSP inmediatos, `mypy`/`tsc`, o hooks de formateo → corregir sintaxis/tipos. | Rápido y local; demasiado granular para búsquedas externas lentas o con límite de tasa. |
| **4. Verificar–Depurar–Reparar** | Ejecución + Escritura · Iterativo | Correr `pytest`/scripts → leer stack trace → formular hipótesis → parchear → volver a correr. | **Loop circular autorreferencial:** parchear síntomas alrededor de un diseño roto mientras las trazas fallidas saturan el contexto. |
| **5. Revisión y Endurecimiento** | Auditoría + Pulido · Pre-entrega | Inspeccionar `git diff`, correr un **Subagente Revisor** fresco (contexto limpio, sin sesgo de costo hundido), endurecer casos borde, entregar al humano. | **Puntos ciegos compartidos:** los tests que pasan solo verifican los casos borde que el modelo autor pensó en escribir. |

### 2.3 Capas de Control que Disparan Herramientas Dentro del Loop

Los LLMs son sobreconfiados cuando se atascan; registrar una herramienta MCP por sí solo rara vez logra que un agente la invoque de forma confiable. Los harnesses modernos combinan cuatro mecanismos de control:

1. **Descripción de la herramienta MCP (Disparo blando):** Heurísticas explícitas que definen *cuándo* invocarla y *cuándo no* invocarla.
2. **Reglas y Skills (`CLAUDE.md`, `.cursor/rules`, `SKILL.md`):** Playbooks de flujo de trabajo que vinculan el MCP a fases específicas (p. ej., `/debug`, `/refactor`, `/review`).
3. **Hooks de Ciclo de Vida (`PreToolUse`, `PostToolUse`, `Stop`):** Scripts determinísticos en tiempo de ejecución —p. ej., contar fallos consecutivos de tests sobre la misma función e inyectar una sugerencia del sistema en el fallo #2.
4. **Subagentes:** Loops aislados con ventanas de contexto limpias (p. ej., un subagente Revisor / de Fundamentación) que devuelven hallazgos destilados al loop principal.

---

## 3. Dónde Encaja `lab-1` en el Flujo de Trabajo

Tres propiedades arquitectónicas de `lab-1` ([`BACKEND.md`](../../BACKEND.md), [`pipeline.py`](../../backend/src/snippet_search/pipeline.py)) definen sus puntos naturales de inserción:
- **Anclado a un snippet:** `ast_grep_tags` y `ast_subtrees` requieren una función o clase Python real con cuerpo —no una consulta en lenguaje natural ni un stub vacío.
- **Presupuesto escaso en GitHub público:** `search/code` tiene un tope de **10 requests/minuto** compartido por token, y una corrida completa con tags LLM consume hasta **3 queries en serie** (~3 búsquedas/min como máximo) más hasta 20 descargas de archivos y ranking con UniXcoder.
- **Los límites componibles del pipeline ya existen:** `prepare_search()` ejecuta la extracción de tags y la planificación de forma síncrona sin gasto en GitHub ni en Gemini, y `rank_candidates()` ejecuta el aislamiento AST + UniXcoder independientemente del motor de búsqueda.

```mermaid
flowchart TD
    U["Tarea del Usuario"] --> L1["1. Loop de Exploración (Leer base de código)"]
    L1 --> L2["2. Loop de Planificación (Solo lectura)"]
    L2 -->|"Track A2: Refactorizar código existente"| MCP2["lab-1 MCP: Comparar función existente antes de rediseñar"]
    MCP2 --> L2
    L2 --> L3["3. Loop de Micro-edición (Parche + LSP/Lint)"]
    L3 --> L4["4. Loop de Verificación (Correr tests)"]
    L4 -->|"Fallo"| CHK{"¿Falló >= 2x en la misma unidad?"}
    CHK -->|"No"| L3
    CHK -->|"Sí — Track A1: Cortocircuito"| MCP1["lab-1 MCP: Romper loop autorreferencial de debug"]
    MCP1 --> L3
    L4 -->|"Pasa"| L5["5. Autorrevisión Pre-entrega / Subagente"]
    L5 -->|"Track A3: Lógica nueva no trivial"| MCP3["lab-1 MCP: Endurecer casos borde vs. código probado en campo"]
    MCP3 --> L5
    L5 --> PR["Pull Request / Entrega a Humano"]
    PR --> AUDIT["6. Instancia de Auditoría de Terceros (CI / Revisor Independiente)"]
    AUDIT -->|"Track B: Auditoría de PR basada en evidencia"| MCP4["lab-1 MCP: Comparación fundamentada en hunks complejos del diff"]
```

**Antipatrones a evitar:**
- **Inicio de prompts *greenfield* (Loop 1–2):** Todavía no existe un snippet concreto; encajan mejor los MCPs de documentación (Context7) o la búsqueda web.
- **Hooks ciegos `PostToolUse` en ediciones (Loop 3):** Agotan de inmediato el límite de 10/min de GitHub y corren sobre código a medio escribir.
- **CRUD trivial / pegamento específico de la aplicación:** Los repos públicos rara vez ofrecen alternativas estructurales valiosas para boilerplate propio del dominio.

---

## 4. Dos Tracks de Investigación en Paralelo

En etapa de investigación vale la pena evaluar ambos modelos de integración lado a lado: reutilizan exactamente el mismo núcleo de pipeline de `lab-1` mientras prueban distintos compromisos de latencia, disparo y experiencia de usuario.

### Track A: MCP Interactivo para Agentes de Código (*In-Loop*)

Integra `lab-1` directamente dentro de la sesión activa del agente del desarrollador (Claude Code, Cursor, Cline, etc.) en tres puntos de enganche selectivos:

1. **Cortocircuito de Debugging (Loop 4 — mayor ROI):** Se dispara tras **2 o más intentos fallidos de corrección** sobre la misma función/error, o ante fallos oscilantes de tests. Ya existe código concreto, la circularidad está confirmada y la baja frecuencia respeta los límites de tasa.
2. **Planificación Arquitectónica / de Refactor (Loop 2):** Se dispara al rediseñar una función o clase **existente** no trivial, contrastando alternativas probadas en campo *antes* de comenzar a editar.
3. **Endurecimiento Post-Borrador (Loop 5 / Subagente Revisor):** Se dispara de forma selectiva después de que pasan los tests sobre lógica compleja y reutilizable (parsers, retries, concurrencia, caching, transformaciones AST/de datos) para exponer casos borde omitidos por tests escritos por el mismo modelo.

**Hipótesis clave de diseño MCP a probar en el Track A:**
- **Omitir por defecto las llamadas internas de `lab-1` a Gemini:** Cuando un agente de código frontier es quien llama, *ya cuenta con mayor capacidad de razonamiento y contexto completo del repositorio* que una llamada aislada a Gemini. Dejar que el agente provea o cure `tags` directamente (vía `prepare_search` → `search`) e inspeccione el código crudo rankeado ahorra latencia, tokens y cuota de Gemini.
- **Payload acotado por defecto (`max_results=3..5`):** Mantiene compactas las respuestas del MCP dentro de la ventana de contexto del agente.
- **Telemetría explícita de rate-limit / resultados vacíos:** Exponer `X-RateLimit-Remaining`, `Retry-After` y prosa accionable ante resultados vacíos para que el agente no queme cuota reintentando a ciegas.
- **Confiabilidad del disparo:** Medir si las descripciones blandas de la herramienta + skills alcanzan, o si se requiere un hook determinístico `PostToolUse` con contador de fallos para romper de manera confiable los bloqueos del Loop 4.

---

### Track B: Instancia de Auditoría de Terceros (Asíncrona / *Out-of-Loop*)

Ubica a `lab-1` **fuera** del loop del agente autor como una capa de verificación independiente —p. ej., una compuerta de calidad en CI, un bot automático de auditoría de PRs o un servicio externo de revisión arquitectónica/de seguridad.

**Por qué este track es estructuralmente distinto al Track A:**
1. **Cero sesgo de contexto compartido:** Evalúa en frío únicamente el diff final del PR (funciones/clases extraídas), sin nada del anclaje por costo hundido de la sesión autora.
2. **Hallazgos respaldados por evidencia en lugar de "opinión de LLM vs. opinión de LLM":** Los revisores de PR con IA estándar pasan un LLM sobre el diff de otro LLM y generan prosa con mucho ruido. Respaldada por `lab-1`, la instancia auditora fundamenta cada hallazgo en **implementaciones de referencia concretas y rankeadas**:
   > *"La función `retry_with_backoff` (48 líneas) reintenta de forma síncrona sin jitter ni tope de tiempo transcurrido. Comparar contra estas 3 implementaciones funcionalmente similares probadas en campo que muestran deadlines monotónicos y guardas de cancelación."*
3. **Perfil de latencia y presupuesto amigable con la asincronía:** Ejecutar al abrir un PR o al marcarlo listo para revisión sobre funciones que superen un umbral de complejidad o riesgo (p. ej., >25 líneas, alta complejidad ciclomática o rutas sensibles como autenticación, parsing, concurrencia o I/O) absorbe la latencia de varios segundos de UniXcoder y los límites de tasa mucho mejor que un loop interactivo de editor.
4. **Detección de deriva arquitectónica y reinvención:** Señala cuando un desarrollador o agente de código programa a mano una rutina personalizada que ya tiene un equivalente público o interno probado en batalla.

**Preguntas clave a probar en el Track B:**
- **Extracción de snippet desde diff:** Aislar de manera confiable las funciones/clases tocadas a partir de un git diff usando tree-sitter y filtrar wrappers triviales.
- **Relación señal/ruido:** Definir umbrales de similitud/complejidad para que los comentarios de auditoría solo se publiquen cuando la referencia recuperada revele una brecha genuina (guarda faltante, idioma más simple de la biblioteca estándar, patrón de bug) y no detalles estilísticos menores.
- **Consumo humano vs. por agente:** Determinar si la auditoría publica comentarios de revisión de PR para humanos o emite hallazgos estructurados legibles por máquina que disparan una pasada de corrección posterior por un agente de código.

---

## 5. Expansión v3.0: Empresas Privadas y Repositorios Empresariales vía Sourcegraph

Mientras `lab-1` se enfoca en implementar un **MCP en torno a GitHub público** (descartando resultados privados en [`results.py`](../../backend/src/snippet_search/results.py)), expandir la capa de búsqueda a **Sourcegraph** en una **versión v3.0** abre un camino B2B directo: **desplegar `lab-1` dentro del entorno VPC/on-prem de una empresa para fundamentar agentes de código y auditorías de PR contra los propios repositorios privados de la organización.**

### Qué Aporta Sourcegraph a la v3.0
Sourcegraph es la plataforma estándar de búsqueda interna de código en organizaciones de ingeniería medianas y grandes:
- **Indexación multi-plataforma:** Indexa GitHub, GitLab, Bitbucket y Perforce en un único índice unificado consciente de ACLs.
- **Búsqueda regex y estructural:** Búsqueda rápida con expresiones regulares respaldada por trigramas (vía **Zoekt**) más búsqueda estructural consciente de sintaxis (**Comby**) que respeta delimitadores balanceados, strings y comentarios.
- **Inteligencia de código entre repositorios:** Salto a definición y búsqueda de todas las referencias a través de repositorios (vía índices **SCIP** y Ctags).

Donde Sourcegraph se detiene —y donde encaja `lab-1` v3.0— es en la **equivalencia funcional snippet-a-snippet**: Sourcegraph sobresale cuando conoces los tokens, regex o forma estructural que quieres buscar, mientras que `lab-1` toma una función arbitraria escrita por un agente y rankea código interno funcionalmente equivalente con nombres o implementaciones completamente distintas.

### Por Qué las Empresas Tienen Este Problema
- **Los LLMs públicos no conocen los patrones internos:** Los agentes de código entran frecuentemente en ciclos autorreferenciales sobre SDKs propietarios, protocolos internos e infraestructura a medida, o reinventan silenciosamente utilidades que otro equipo ya endureció en producción.
- **Residencia de datos y privacidad:** El código fuente propietario no puede salir de la red de la compañía ni consultar la búsqueda pública de GitHub.
- **El RAG con bases vectoriales es operativamente frágil:** Mantener un índice centralizado de embeddings de código genera resultados desactualizados, pipelines pesados de re-indexación y **riesgos de fuga de ACL/permisos** entre repositorios internos restringidos.

### Aclaración: GitHub Blackbird vs. Sourcegraph Zoekt

GitHub **no** utiliza Sourcegraph por debajo: ambos ecosistemas usan motores diferentes:

| Motor | Propietario / Ecosistema | Lenguaje | Enfoque de Indexación | ¿Auto-hospedable? |
| :--- | :--- | :--- | :--- | :---: |
| **Blackbird** | GitHub (GitHub.com y GHE) | Rust | Índice propio de n-gramas + permisos compilados en cláusulas de consulta | No (propietario) |
| **Zoekt** | Sourcegraph (originalmente Google / Han-Wen Nienhuys) | Go | Indexación por trigramas + datos de símbolos Ctags | **Sí (código abierto Apache 2.0)** |

Esta distinción en realidad **fortalece** la opción empresarial:
- **Si la empresa ya usa Sourcegraph:** `lab-1` se conecta directamente a su API de búsqueda de Sourcegraph existente, heredando sincronización multi-host de repositorios (GitHub Enterprise, GitLab, Bitbucket, Perforce), búsqueda rápida **sin el límite de 10 req/min de GitHub público**, y RBAC/permisos nativos por usuario.
- **Si la empresa *no* paga por Sourcegraph:** `lab-1` igual podría ejecutarse de forma privada acompañado por **Zoekt** de código abierto (o la API interna de GitHub Enterprise) como un stack on-prem autocontenido.

### Por Qué el Cambio de Implementación en `lab-1` Es Mínimo

Como [`pipeline.py`](../../backend/src/snippet_search/pipeline.py) y [`results.py`](../../backend/src/snippet_search/results.py) ya separan la planificación (`prepare_search`), la ingesta unificada de resultados (`MergedFile`) y el ranking local (`rank_candidates`):

| Etapa del Pipeline | Actual (`lab-1` Público) | Empresarial (Sourcegraph / Zoekt) | Esfuerzo de Adaptación |
| :--- | :--- | :--- | :---: |
| **1–2. Tags y Plan de Queries** | `ast_grep_tags.py` + `tag_selection.py` (`prepare_search()`) | Mismos tiers AST; serializar sintaxis de consulta a Sourcegraph (`lang:python`, filtros `repo:` opcionales). | **Trivial** |
| **3. Recuperación de Candidatos** | `github.py` (`search/code`, 10/min) + `without_private` | Reemplazar por un `SourcegraphClient` usando el token/ACL acotado del llamador. Eliminar `without_private` (Sourcegraph aplica la visibilidad). | **Adaptador pequeño** |
| **4. Ingesta de Archivos** | `MergedFile` + `RawFetcher` | `MergedFile` ya soporta `code: str \| None` inline; poblar directamente desde las respuestas de búsqueda/blob de Sourcegraph. | **Ya soportado** |
| **5. Aislamiento AST y Ranking** | `ast_subtrees.py` + `microsoft/unixcoder-base` local (`rank_candidates()`) | Corre **100% dentro de la VPC del cliente** con **cero base vectorial**. | **Sin cambios** |
| **6. Etiquetado / Explicación LLM** | API de Gemini opcional | Resuelto por el propio agente de código del cliente (cliente MCP) o gateway LLM interno —cero egreso externo. | **Opcional / Cero egreso** |

**Mayor diferenciador arquitectónico ("Sin Base Vectorial"):**
Como se documenta en [`CLAUDE.md`](../../CLAUDE.md), `lab-1` calcula embeddings únicamente de los ~50 mejores subárboles AST aislados *bajo demanda* y los descarta. Combinado con la búsqueda por trigramas en vivo y acotada por permisos de Sourcegraph, una empresa obtiene **emparejamiento semántico/funcional de código sin ningún índice de embeddings que sincronizar, cero obsolescencia y cumplimiento automático de ACLs de repositorios en vivo**.

### Superficies de Producto Empresarial
1. **MCP Interno para Agentes de Código (Track A, Privado):** Evita que Claude Code / Cursor / Copilot reinventen patrones internos de autenticación, reintentos, telemetría o ETL.
2. **Bot de Auditoría de PRs contra Repos Dorados (Track B, Privado):** Ejecuta auditorías de CI acotadas a repositorios internos curados (p. ej., `repo:^org/(core|platform|shared)-.*`) para detectar duplicados hechos a mano y deriva arquitectónica antes del merge.

### Riesgos y Preguntas Abiertas a Validar
1. **Cobertura multilenguaje:** `ast_grep_tags.py` actualmente parsea solo Python (`ast`). Las bases de código empresariales suelen ser políglotas (TypeScript, Go, Java, C#); migrar la extracción de tags a **tree-sitter** (ya usado en `ast_subtrees.py`) y aprovechar el preentrenamiento multilenguaje de UniXcoder sería el principal esfuerzo de ingeniería.
2. **Separar código "probado en campo" de código *legacy*:** Los repositorios privados contienen abundante código deprecado junto a los patrones dorados. La similitud funcional por sí sola no garantiza calidad: los filtros `repo:` de Sourcegraph, las listas permitidas de rutas o la ponderación por recencia/propiedad son esenciales para apuntar a código *validado*.
3. **Posicionamiento junto a las propias herramientas de IA de Sourcegraph:** Sourcegraph ya ofrece Cody y un MCP de Sourcegraph para búsqueda por palabras clave y lenguaje natural. La cuña distintiva de `lab-1` es la **equivalencia funcional snippet-a-snippet** (aislamiento de subárboles AST + ranking por similitud coseno de embeddings), encontrando *texto distinto, mismo comportamiento* donde la búsqueda por palabras clave se queda corta.
