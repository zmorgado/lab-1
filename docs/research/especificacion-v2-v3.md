# Especificación de Investigación: `lab-1` v2.0 (MCP sobre GitHub) y v3.0 (Expansión Empresarial con Sourcegraph)

Documento de especificación preliminar en etapa de investigación. Define la evolución de `lab-1` desde la interfaz web manual actual (**v1.0**) hacia un **MCP + auditoría en torno a GitHub** (**v2.0**) y una **expansión a repositorios privados mediante Sourcegraph / Zoekt** (**v3.0**).

---

## 0. Contexto y Mapa de Versiones

### El motivo central
Los agentes de código modernos (Claude Code, Cursor, Codex, Windsurf, Cline) suelen caer en **ciclos autorreferenciales** (*model-distribution tunnel vision*):
- **En debugging:** tras un fallo de tests, el agente parchea síntomas alrededor de su propio borrador defectuoso, anclado en su contexto y remuestreando siempre desde la misma distribución de entrenamiento.
- **En cambios arquitectónicos y refactors:** el modelo critica, reescribe y redacta tests desde los mismos supuestos y puntos ciegos.

`lab-1` rompe ese bucle inyectando **evidencia externa probada en producción**: funciones o clases reales que resuelven el *mismo problema con distinta implementación*, encontradas por equivalencia funcional (aislamiento AST + embeddings UniXcoder) y no solo por coincidencia textual (ver [`README.md`](../../README.md)).

### Progresión de versiones

| Versión | Foco | Motor de búsqueda | Superficie de uso | Estado |
| :--- | :--- | :--- | :--- | :--- |
| **v1.0** | Búsqueda manual con confirmación de tags | GitHub público (`search/code`) | Web UI (`frontend/` + `backend/`) | Implementada |
| **v2.0** | Integración directa con agentes de código y auditoría de PRs | GitHub público (`search/code`) | **MCP sobre GitHub** + **Instancia de auditoría de terceros** | En investigación |
| **v3.0** | Expansión B2B para repositorios privados de empresas | **Sourcegraph** (o **Zoekt** open-source) | Sidecar on-prem / VPC (MCP interno + CI sobre repos dorados) | Expansión futura |

---

## 1. Especificación v2.0 — `lab-1` como MCP en torno a GitHub

### 1.1 Objetivo
Eliminar el paso manual de copiar y pegar snippets en la interfaz web, integrando `lab-1` directamente en el ciclo de trabajo de los agentes de código usando **GitHub público** como corpus de código probado en campo.

En etapa de investigación se evalúan **dos tracks complementarios** sobre el mismo núcleo de pipeline ([`pipeline.py`](../../backend/src/snippet_search/pipeline.py)):

---

### 1.2 Track A — MCP Interactivo (*In-Loop*, dentro de la sesión del agente)

Los agentes de código operan a través de 5 sub-loops anidados: **1. Exploración → 2. Planificación → 3. Micro-edición (LSP/lint) → 4. Verificación/Debugging → 5. Revisión/Endurecimiento**.

Debido a las restricciones reales de `lab-1` (necesita un **snippet Python concreto con cuerpo**, y comparte el límite de **10 req/min** de GitHub `search/code`), el MCP **no debe invocarse en cada turno**, sino en **tres puntos selectivos**:

| Prioridad | Momento del loop | Condición de disparo | Por qué aporta valor |
| :---: | :--- | :--- | :--- |
| **#1** | **Loop 4 — Cortocircuito en Debugging** | Tras **≥ 2 intentos fallidos** sobre la misma función/error, o errores oscilantes. | Ya existe código concreto, el ciclo autorreferencial está confirmado y la baja frecuencia cuida la cuota de GitHub. |
| **#2** | **Loop 2 — Planificación de Refactor / Cambio Arquitectónico** | La tarea modifica o rediseña una función/clase **ya existente** en el repo. | El snippet ya existe en modo Plan; permite contrastar con implementaciones reales *antes* de escribir el primer diff. |
| **#3** | **Loop 5 — Endurecimiento Pre-Handoff (Subagente Revisor)** | Al terminar lógica nueva **no trivial y reutilizable** (parsers, retries, concurrencia, caching, AST) — *incluso si los tests pasan*. | Detecta casos borde (*unknown unknowns*) que los tests escritos por el mismo LLM no cubrieron. |

#### Antipatrones explícitos (cuándo NO llamar al MCP)
- **Inicio de tareas *greenfield* (Loop 1–2):** todavía no existe un snippet con cuerpo para parsear con `ast_grep_tags` / `ast_subtrees`; ahí corresponden MCPs de documentación (p. ej. Context7) o búsqueda web.
- **Hooks ciegos en cada edición (`PostToolUse` sobre `edit_file`):** agota los 10 req/min de GitHub de inmediato y corre sobre código a medio escribir.
- **Código CRUD o pegamento específico de negocio:** los repos públicos rara vez aportan alternativas estructurales útiles para boilerplate propio del dominio.

---

### 1.3 Track B — Instancia de Auditoría de Terceros (*Out-of-Loop* / Asíncrona)

Además del MCP interactivo, la v2.0 contempla un despliegue **fuera del loop del agente autor**: una instancia auditora independiente (bot de PR, gate de CI o servicio externo de revisión).

#### Diferencias estructurales respecto al Track A
1. **Cero sesgo de contexto compartido:** evalúa únicamente las funciones/clases tocadas en el diff final del PR, sin el arrastre conversacional ni el sesgo de costo hundido del agente que escribió el código.
2. **Hallazgos basados en evidencia (no "LLM opinando sobre otro LLM"):** en vez de comentarios genéricos de estilo, cada observación se respalda con **implementaciones públicas rankeadas** que resuelven lo mismo:
   > *"La función `retry_with_backoff` (48 líneas) reintenta de forma síncrona sin jitter ni timeout acumulado. Estas 3 implementaciones funcionalmente equivalentes muestran manejo con reloj monotónico y cancelación."*
3. **Perfil de latencia y cuota favorable:** al ejecutarse de forma asíncrona (al abrir/marcar listo un PR) y filtrando por umbral de complejidad/riesgo (p. ej., >25 líneas, alta complejidad ciclomática o módulos críticos como auth, parsing, concurrencia o I/O), la latencia de UniXcoder y el límite de 10 req/min resultan mucho menos restrictivos que en un editor interactivo.
4. **Detección de reinvención y deriva arquitectónica:** señala cuándo un desarrollador o agente reimplementó a mano una rutina compleja con brechas conocidas frente a patrones consolidados.

---

### 1.4 Contrato MCP Propuesto (v2.0)

El servidor MCP envuelve directamente las piezas ya separadas en [`pipeline.py`](../../backend/src/snippet_search/pipeline.py) (`prepare_search`, `search`, `rank_candidates`), con ajustes pensados para que el consumidor sea un **agente LLM** y no un humano frente a un navegador:

#### Herramientas expuestas

1. **`preview_search_tags`** *(opcional, costo cero)*
   - **Entrada:** `source: str`, `language: str = "python"`
   - **Ejecuta:** `prepare_search()` — **0 requests a GitHub**, **0 llamadas a Gemini**.
   - **Salida:** `tiers` (`apis`, `structures`, `domain`), `pool` ponderado, `anchors` AST y `queries` proyectadas.
   - **Propósito:** permite que el propio agente llamador (que ya tiene contexto completo del repositorio) inspeccione, filtre o agregue tags de dominio antes de gastar cuota de GitHub.

2. **`find_field_tested_code`** *(llamada principal)*
   - **Entrada:**
     - `source: str` — función, método o clase Python concreta.
     - `tags: list[{tag, kind}] | None` — opcional; si el agente ya curó los tags, se saltea cualquier expansión LLM interna.
     - `language: str = "python"`
     - `max_results: int = 5` — default acotado (3–5 en vez de 10) para proteger la ventana de contexto del agente.
   - **Salida compacta:**
     - Lista rankeada (`rank`, `score`, `name`, `node`, `start_line`, `end_line`, `code`, `locations[{repo, path, html_url}]`).
     - Telemetría de cuota (`rate_limit_remaining`, `retry_after`) y estado explícito cuando no hay resultados (mensaje accionable en lugar de `[]` vacío, para evitar bucles de reintento del LLM).

#### Decisiones clave de diseño para v2.0
- **Desactivar Gemini interno por defecto en modo MCP:** en la UI web (v1.0), Gemini expande tags y genera explicaciones ([`BACKEND.md`](../../BACKEND.md)). En v2.0, **el agente llamador ya es un modelo frontier con contexto del repo**: delegarle la curación de tags y la comparación contra el código recuperado reduce latencia, evita consumo duplicado de cuota LLM y elimina prosa redundante en el contexto.
- **Mantener la exclusión de repos privados (`without_private`):** en v2.0 sobre GitHub público sigue vigente la regla de no exponer nunca repos privados del token autenticado ([`results.py`](../../backend/src/snippet_search/results.py)).

---

### 1.5 Mecanismos de Disparo en Agentes (Capa de Control)

Los LLMs tienden a ser sobreconfiados cuando quedan atrapados en un bug; registrar el MCP no garantiza que lo invoquen solos. La v2.0 contempla combinar cuatro capas según el harness (Claude Code, Cursor, Cline, etc.):

1. **Descripción del tool MCP (disparo blando):** especificar explícitamente cuándo llamarlo (bloqueo en debugging, refactor existente, lógica algorítmica/concurrencia) y cuándo evitarlo.
2. **Reglas y Skills (`CLAUDE.md`, `.cursor/rules`, `SKILL.md`):** integrar la llamada al MCP dentro de flujos concretos (`/debug`, `/refactor`, `/review`).
3. **Hooks determinísticos (`PostToolUse`):** script liviano en el harness que cuenta fallos consecutivos de tests sobre el mismo archivo/función e inyecta una sugerencia al agente en el fallo #2.
4. **Subagente Revisor:** aislar el chequeo de Loop 5 en un subagente con contexto limpio para evitar el sesgo del autor.

---

### 1.6 Criterios de Validación de la Etapa Research (v2.0)
Antes de cerrar el diseño definitivo de v2.0, quedan por validar:
- **Efectividad real en Loop 4 vs. Loop 5:** medir con casos reales en qué tipo de funciones (broken drafts vs. código funcional) UniXcoder devuelve referencias que efectivamente cambian la solución del agente.
- **Sensibilidad a la cuota de GitHub:** validar cuántas queries por búsqueda conviene correr en modo MCP (p. ej., 1 query curada por el agente vs. 3 queries por tipo) para triplicar el margen bajo el límite de 10 req/min.
- **Extracción de diff en Track B:** definir el extractor con tree-sitter que aísle solo funciones/clases sustanciales modificadas en un PR y mida relación señal/ruido de los hallazgos.

---

## 2. Especificación v3.0 — Expansión Empresarial para Repositorios Privados (Sourcegraph)

### 2.1 Objetivo
Expandir `lab-1` de herramienta sobre GitHub público a **producto B2B desplegable dentro de la infraestructura privada (VPC / on-prem) de empresas medianas y grandes**, permitiendo que sus agentes de código y bots de auditoría busquen código probado **dentro de los propios repositorios privados de la compañía**.

### 2.2 El Problema Empresarial
1. **Los LLMs públicos no conocen el código interno:** los agentes se traban en ciclos autorreferenciales sobre SDKs propietarios, protocolos internos y pipelines propios, o reinventan utilidades que otro equipo ya resolvió y endureció en producción.
2. **Privacidad y cumplimiento:** las empresas no pueden enviar código propietario a GitHub público ni a índices SaaS de terceros.
3. **Fragilidad de RAG con bases vectoriales:** mantener un índice vectorial de todo el código de una empresa implica pipelines pesados de re-indexación, embeddings obsoletos y riesgo grave de **fuga de permisos (ACL)** entre equipos con distintos niveles de acceso.

---

### 2.3 Por qué Sourcegraph como Motor Base de v3.0

**Sourcegraph** es el estándar de búsqueda de código en empresas medianas y grandes porque resuelve la capa de indexación y gobierno corporativo:
- **Indexación multi-plataforma unificada:** indexa en simultáneo repositorios en **GitHub (Enterprise/Cloud), GitLab, Bitbucket y Perforce**, respetando las ACL/permisos nativos de cada usuario.
- **Búsqueda por expresiones regulares (regex):** acelerada por trigramas sobre millones de líneas en milisegundos.
- **Búsqueda estructural (*syntax-aware*):** mediante **Comby**, entiende bloques balanceados (`()`, `{}`, `[]`), strings y comentarios sin falsos positivos léxicos.
- **Code intelligence entre repositorios:** navegación de definiciones y referencias cruzadas entre microservicios (vía índices **SCIP** y **Ctags**).

> **Aclaración técnica (GitHub vs. Sourcegraph):** GitHub no utiliza Sourcegraph; usa su propio motor propietario en Rust llamado **Blackbird** (n-gramas + permisos compilados en la query, no auto-hospedable). Sourcegraph corre sobre **Zoekt**, un motor en Go de **código abierto (Apache 2.0)**.

Esto habilita **dos modalidades de despliegue en v3.0**:
- **Modalidad A — Integración con Sourcegraph existente (fricción mínima):** la empresa ya opera Sourcegraph; `lab-1` se conecta a su API de búsqueda heredando sincronización multi-host, permisos por usuario y velocidad sin límite de 10 req/min.
- **Modalidad B — Despliegue autocontenido con Zoekt:** para empresas sin licencia de Sourcegraph, `lab-1` puede empaquetarse junto a **Zoekt** open-source (o contra la API de GitHub Enterprise) dentro de la VPC del cliente.

---

### 2.4 Arquitectura de la Adaptación sobre `lab-1`

Gracias a que [`pipeline.py`](../../backend/src/snippet_search/pipeline.py) y [`results.py`](../../backend/src/snippet_search/results.py) ya separan la planificación (`prepare_search`), la ingesta normalizada (`MergedFile`) y el ranking local (`rank_candidates`), el cambio de backend para v3.0 es acotado:

| Etapa del pipeline | v2.0 (GitHub público) | v3.0 (Sourcegraph / Zoekt privado) | Esfuerzo estimado |
| :--- | :--- | :--- | :---: |
| **1–2. Tags y Plan de Queries** | `ast_grep_tags.py` + `tag_selection.py` (`prepare_search()`) | Mismos tiers; serializar sintaxis a Sourcegraph (`lang:python`, filtros `repo:` / `rev:`). | **Trivial** |
| **3. Recuperación de candidatos** | `github.py` (`search/code`, 10/min) + `without_private` | Nuevo adaptador `SourcegraphClient` autenticado con el token/ACL del usuario. Se elimina `without_private` (el buscador ya filtra por permisos). | **Adaptador chico** |
| **4. Ingesta de archivos** | `MergedFile` + `RawFetcher` | `MergedFile` ya acepta `code: str \| None` inline; se completa directo desde la respuesta de Sourcegraph. | **Ya soportado** |
| **5. Aislamiento AST y Ranking** | `ast_subtrees.py` + `microsoft/unixcoder-base` (`rank_candidates()`) | Corre **100% dentro de la VPC del cliente**, on-demand, **sin base vectorial**. | **Sin cambios** |
| **6. Curación LLM / Explicación** | Delegada al agente MCP (o Gemini opcional) | Delegada al agente MCP interno o gateway LLM de la empresa (**cero egreso de código**). | **Cero egreso** |

#### Diferenciador competitivo clave: "Sin Base Vectorial"
Como se define en [`CLAUDE.md`](../../CLAUDE.md), `lab-1` no mantiene un vector store: embeddea únicamente los ≤50 subárboles AST candidatos *en el momento* y los descarta. Combinado con Sourcegraph:
- **Cero índice vectorial que sincronizar** ni problemas de código desactualizado (*staleness*).
- **Respeto automático de ACLs en tiempo real:** si un usuario pierde permiso sobre un repo en Sourcegraph, deja de aparecer al instante en `lab-1`.
- **Complementariedad real con Sourcegraph:** Sourcegraph resuelve búsqueda por tokens, regex, patrones estructurales y símbolos conocidos; `lab-1` suma **equivalencia funcional snippet-a-snippet** (mismo comportamiento con otros nombres y otra estructura).

---

### 2.5 Superficies de Producto en v3.0

1. **MCP Interno de Código Probado (Track A Privado):** los agentes de desarrollo de la empresa (Claude Code, Cursor, Copilot) consultan `lab-1` al trabarse o refactorizar y descubren cómo otros equipos internos ya resolvieron autenticación, retries, telemetría, mensajería o ETL.
2. **Auditoría de PRs contra "Repos Dorados" (Track B Privado):** bot de CI acotado mediante filtros de Sourcegraph (p. ej., `repo:^org/(core|platform|shared)-.*`) que detecta reinvención silenciosa, omisión de salvaguardas internas y deriva arquitectónica antes del merge.

---

### 2.6 Requisitos Previos y Riesgos a Validar para v3.0

1. **Soporte multilenguaje (principal inversión técnica):** hoy `ast_grep_tags.py` usa el módulo `ast` de Python. Las empresas medianas/grandes son políglotas (TypeScript, Go, Java, C#). Migrar la extracción de tags a **tree-sitter** (ya presente en `ast_subtrees.py`) y habilitar los lenguajes ya soportados por UniXcoder será el mayor trabajo de ingeniería para v3.0.
2. **Separar código "probado en campo" de código *legacy*:** un repositorio privado también acumula código viejo o malas prácticas. La similitud funcional sola no garantiza calidad; será clave soportar **alcance por repos curados (golden repos)**, exclusión de rutas deprecadas y/o ponderación por recencia y ownership.
3. **Posicionamiento frente a Cody y Sourcegraph MCP:** Sourcegraph ya ofrece sus propias herramientas de IA basadas en búsqueda textual y lenguaje natural. La propuesta de valor de `lab-1` v3.0 debe mantenerse enfocada en su diferencial técnico: **comparación funcional de un snippet concreto contra subárboles aislados por AST y rankeados por embeddings locales, sin infraestructura vectorial**.
