# Análisis de Mercado y Competencia — `lab-1`

Estudio del panorama competitivo actual en herramientas de búsqueda funcional de código, servidores MCP para agentes de código, auditoría automatizada de PRs con IA y búsqueda semántica en repositorios empresariales privados, evaluado frente a la propuesta de valor de `lab-1` ([`README.md`](../../README.md)).

> Estado: **Etapa de investigación** — mapa competitivo alineado con la hoja de ruta de `lab-1`: **v1.0** (búsqueda manual por snippet sobre GitHub), **v2.0** (MCP interactivo *in-loop* + instancia de auditoría de PRs *out-of-loop*) y **v3.0** (expansión B2B sobre repos privados con Sourcegraph / Zoekt).

---

## 1. Veredicto Ejecutivo

**No existe hoy un producto comercial 1:1** que combine exactamente la arquitectura y propuesta de `lab-1`:
1. Entrada anclada en un **snippet de código concreto** (función o clase en progreso).
2. **Aislamiento de subárboles AST** + **ranking por embeddings de código (`UniXcoder`) bajo demanda y sin base vectorial** (stateless).
3. Salida de **implementaciones reales funcionalmente equivalentes** (*distinto texto, mismo comportamiento*) orientada a **romper ciclos autorreferenciales en agentes de código** y fundamentar auditorías con evidencia concreta.

Sin embargo, el **mercado adyacente está muy activo y poblado** en cada capa por separado. Comprender quién domina cada categoría adyacente permite identificar dónde existe un diferencial genuino y dónde conviene **complementar en lugar de competir de frente**.

---

## 2. Propuesta de Valor de `lab-1` (Referencia de Comparación)

| Dimensión | Propuesta de `lab-1` |
| :--- | :--- |
| **Entrada** | Snippet concreto de código (función/clase con cuerpo), no solo una consulta en lenguaje natural ni palabras clave. |
| **Recuperación y Ranking** | Tags AST → búsqueda en motor léxico (GitHub en v1/v2; Sourcegraph/Zoekt en v3) → aislamiento de subárboles con tree-sitter → embeddings `UniXcoder` + similitud coseno bajo demanda. |
| **Almacenamiento** | **Sin base de datos vectorial**: cero índice de embeddings que sincronizar, cero obsolescencia (siempre consulta datos en vivo) y respeto nativo de la **Access Control List** del motor subyacente (las consultas corren con la identidad/token del usuario, por lo que el motor original filtra permisos y revocaciones al instante antes de que el código llegue al LLM, evitando replicar permisos o filtrar repositorios privados). |
| **Problema central** | Romper la visión de túnel autorreferencial de los agentes de código en debugging y refactors, inyectando evidencia externa probada en producción en lugar de otra opinión generada por un LLM. |
| **Superficies planificadas** | **v1.0:** Web UI manual · **v2.0:** MCP *in-loop* (Track A) + auditoría de PRs de terceros (Track B) · **v3.0:** Despliegue VPC/on-prem sobre repos privados y repos dorados vía Sourcegraph/Zoekt. |

---

## 3. Panorama Competitivo por Categoría

### 3.1 MCPs de Búsqueda de Código Externo *(más cercanos a `lab-1` v2.0 — Track A)*

| Producto | Cómo Recupera Código | Solapamiento con `lab-1` | Brecha Clave frente a `lab-1` | Ventajas de `lab-1` sobre... |
| :--- | :--- | :--- | :--- | :--- |
| **Grep.app / Grep MCP** | Búsqueda léxica y regex de alta velocidad sobre millones de repos públicos en GitHub. | Permite a agentes consultar implementaciones reales open-source vía MCP. | **Solo texto/regex:** requiere saber qué tokens buscar y pierde código que resuelve el mismo problema con otros nombres o idiomas. | Encuentra código **funcionalmente equivalente aunque use otros nombres o estructura** mediante AST + `UniXcoder`, sin depender de adivinar tokens exactos. |
| **Octocode MCP** | Búsqueda de código en GitHub (`ghSearchCode`) y lectura optimizada por tokens de archivos, PRs y paquetes NPM. | Investigación profunda de código en GitHub para Claude Code, Cursor y Windsurf. | Basado en palabras clave y rutas; no aísla subárboles AST ni rankea equivalencia funcional con embeddings. Delega la comprensión semántica del código leído al agente del usuario, generando un gasto extra de tokens y costo en el servicio agéntico que paga el usuario. | Absorbe el pre-filtrado y la comprensión semántica en el servidor (`tree-sitter` + `UniXcoder`), entregando solo el top-K de funciones equivalentes y **ahorrando tokens y costo en el agente del usuario**. |
| **Context7 (Upstash)** | Documentación actualizada por versión + herramientas de lectura de código fuente (`grep-code`, `find-symbol`) sobre librerías OSS. | Fundamenta a los agentes en código real para evitar alucinaciones de APIs. | Requiere que la base de datos en la que se busca esté **pre-indexada por librería/utilidad**; queda acotado a dependencias catalogadas y no sirve para encontrar implementaciones alternativas de algoritmos, lógica propia o patrones arbitrarios en repositorios no indexados. | **No requiere catálogo ni pre-indexación por librería/utilidad:** busca en vivo desde cualquier snippet sobre repositorios abiertos o privados, cubriendo algoritmos y lógica propia. |
| **Exa MCP (`get_code_context_exa`)** | Búsqueda neuronal/semántica sobre la web, GitHub, Stack Overflow y blogs técnicos. | Recuperación semántica de ejemplos de código para agentes. | **Categoría distinta (*lenguaje natural → fragmentos web/docs*):** depende de lo previamente indexado por Exa y delega la lectura e interpretación del ruido al agente del usuario (sumando tokens al contexto); no opera *código → código* ni aísla subárboles AST. | Opera **código → código** sin depender de un índice web previo, consulta el motor subyacente en vivo y evita inyectar prosa/ruido web que consuma tokens del agente. |
| **Nia (Nozomio)** | Búsqueda semántica pre-indexada sobre repositorios, documentación, PDFs y papers vía MCP. | Contexto externo de alta precisión para agentes de código. | Requiere **pre-indexar** fuentes en un almacén semántico; no es búsqueda stateless bajo demanda por equivalencia funcional. | **Arquitectura stateless sin base vectorial:** cero sincronización de índices, cero obsolescencia y respeto nativo de la Access Control List del motor subyacente. |

---

### 3.2 Herramientas para Romper Loops de Agentes / "Segunda Opinión" *(mismo problema, distinto mecanismo)*

| Producto | Enfoque | Brecha Clave frente a `lab-1` | Ventajas de `lab-1` sobre... |
| :--- | :--- | :--- | :--- |
| **PAL MCP** *(antes Zen MCP)* | Middleware de orquestación multimodelo (`clink`) para Claude Code / CLI agents: permite consultar o debatir con otros modelos (Gemini, OpenAI, Grok) o lanzar subagentes aislados de revisión. | Rompe la visión de túnel de *un solo modelo* pidiendo opinión a **otro LLM**, pero sigue operando sobre propuestas generadas y no sobre **evidencia de código probado en campo**. Además, invocar LLMs externos requiere enviar un contexto potencialmente grande e iterable, multiplicando el costo económico por ronda. | Permite **filtrar búsquedas por reputación del repositorio (estrellas)** para inyectar código real validado en producción, y evita el costo económico de enviar contexto grande de forma iterativa a LLMs externos. |

---

### 3.3 Auditoría de PRs con IA y Detección de Clones *(más cercanos a `lab-1` v2.0 — Track B)*

| Producto | Enfoque | Solapamiento y Brecha frente a `lab-1` | Ventajas de `lab-1` sobre... |
| :--- | :--- | :--- | :--- |
| **Greptile** | Construye un grafo semántico de dependencias del repositorio para detectar bugs entre archivos y regresiones en PRs. | Muy sólido en consistencia *intra-repositorio*; no recupera implementaciones externas/OSS funcionalmente equivalentes como evidencia comparativa. | Evita el **hinchamiento de tokens y costo económico real** derivado de depender intensivamente de inferencia de agentes externos; aporta evidencia funcional externa con embeddings livianos (`UniXcoder`) en lugar de razonamiento costoso por LLM. |
| **Qodo** *(antes CodiumAI)* | Revisión de PRs, generación de tests y gobierno empresarial mediante reglas ("Rules") y estándares multi-repo. | Cercano al ángulo de estándares/repos dorados, pero evalúa **reglas declarativas y blueprints**, no similitud funcional entre snippets concretos. | Reemplaza la evaluación repetitiva con inferencia de LLMs (que infla tokens y costos) por comparación directa *código → código* sobre implementaciones reales y repositorios dorados mediante AST + embeddings. |
| **CodeRabbit** | Resúmenes de PR, comentarios línea a línea, reglas en `coderabbit.yaml` e integración con linters. | Líder en adopción por baja fricción y poco ruido, pero esencialmente sigue siendo **prosa de un LLM opinando sobre el diff de otro LLM**. | Elimina la dependencia de inferencia pesada de agentes/LLMs que encarece cada revisión; entrega **evidencia concreta de código probado en campo** en lugar de prosa generada por otro modelo. |
| **Codequiry / jscpd / Vendetect** | Búsqueda inversa de plagio en GitHub (Codequiry) o detección de copy-paste por tokens/hashes (`jscpd` incluso expone un MCP; Vendetect detecta código vendoreado). | Detectan **código copiado o casi idéntico** (clones Tipo 1–2), no código con *otra estructura/texto pero mismo comportamiento* (equivalencia funcional Tipo 4). | Detecta **equivalencia funcional Tipo 4** (distinto texto, mismo comportamiento) sin recurrir a inferencia costosa de LLMs ni inflar el contexto de tokens del agente del usuario. |

---

### 3.4 Búsqueda Empresarial en Repositorios Privados *(más cercanos a `lab-1` v3.0)*

| Producto | Enfoque | Implicación Estratégica para `lab-1` v3.0 | Ventajas de `lab-1` sobre... |
| :--- | :--- | :--- | :--- |
| **Sourcegraph (Code Search + Deep Search + MCP)** | Búsqueda por trigramas (**Zoekt**) + búsqueda estructural (**Comby**) + grafo de símbolos (**SCIP**) + **Deep Search agéntico** expuesto en `/.api/mcp`, **evitando explícitamente bases vectoriales tradicionales**. | **Valida la tesis arquitectónica y representa el mayor solapamiento.** Las empresas ya obtienen búsqueda multi-repo segura en Access Control List y sin vector DB con Sourcegraph MCP. | En lugar de competir como buscador general, `lab-1` opera como **capa especializada de equivalencia funcional *código → código* (`AST` + `UniXcoder`) montada sobre Sourcegraph/Zoekt**, evitando el gasto iterativo de tokens de agentes de *Deep Search*. |
| **Augment Context Engine MCP** | Motor empresarial de contexto semántico y estructural multi-repo conectado vía MCP a Claude Code, Cursor y Zed. | Competidor directo para evitar que agentes reinventen patrones internos en repos privados, aunque respaldado por la infraestructura propietaria de indexación de Augment y no por re-ranking stateless bajo demanda. | **Arquitectura stateless bajo demanda** (sin atar al cliente a un índice propietario cerrado que sincronizar), respeto transparente de la Access Control List del motor subyacente y ranking especializado de equivalencia funcional por subárbol AST. |

---

### 3.5 Referencia en Ecosistema Académico y Open-Source

La combinación de **AST + embeddings de código para similitud funcional** sí existe en investigación académica y librerías open-source (por ejemplo, **CodeBERT / GraphCodeBERT**, **ASTNN**, **Ensemble CodeSim** y detectores académicos de clones con `tree-sitter`), pero en casi todos los casos se trata de frameworks experimentales, detectores de plagio o arquitecturas pensadas alrededor de índices vectoriales estáticos (Faiss, Milvus, Qdrant), no de un producto integrado al flujo de agentes de código ni a auditorías de PR.

---

## 4. Conclusiones Estratégicas para `lab-1`

### Dónde el mercado ya está saturado *(no competir de frente)*
- **"Darle búsqueda por palabras clave o librerías en GitHub a un agente":** cubierto por **Grep MCP**, **Octocode**, **Context7** y **Exa**.
- **"Comentarios genéricos de IA en Pull Requests":** dominado por **CodeRabbit**, **Greptile** y **Qodo**.
- **"Buscador general de código empresarial multi-repo vía MCP":** dominado por **Sourcegraph MCP / Deep Search** y **Augment Context Engine**.

### Dónde reside el diferencial real de `lab-1`
1. **Economicidad y divorcio de la necesidad de consultar LLMs:** el mayor fuerte de `lab-1` es que **no depende de inferencia de LLMs** para recuperar, filtrar ni rankear código (`tree-sitter` + `UniXcoder` + similitud coseno). Frente a competidores que inflan el consumo de tokens —ya sea delegando la lectura de archivos crudos al agente del usuario (Octocode, Exa), encadenando rondas de debate con LLMs externos (PAL MCP) o ejecutando inferencia pesada en cada PR (Greptile, Qodo, CodeRabbit)— `lab-1` mantiene un costo operativo mínimo y entrega al agente solo evidencia concisa ya pre-filtrada.
2. **Equivalencia funcional *código → código*:** casi todo el mercado resuelve *lenguaje natural → código* (Exa, Nia, Deep Search), *keyword/regex → código* (Grep MCP, Sourcegraph, Context7) o *clones por copy-paste* (jscpd, Codequiry). Tomar una **función concreta en desarrollo**, aislar subárboles AST y rankear implementaciones con **distinto texto pero mismo comportamiento** bajo demanda sigue siendo un espacio prácticamente libre en herramientas comerciales.
3. **Evidencia externa frente a "opinión de otro LLM":** a diferencia de PAL/Zen MCP (consultar otro modelo) o los revisores de PR tradicionales (prosa de LLM sobre código de LLM), `lab-1` ancla tanto al agente como al revisor humano en implementaciones reales probadas en campo (con posibilidad de filtrar por reputación/estrellas del repositorio).
4. **Posicionamiento de v3.0 como capa complementaria, no reemplazo:** dado que Sourcegraph ya ofrece **Deep Search + MCP** sin vector DB, el análisis del mercado **confirma y refuerza el diseño ya planteado en [`README.md`](../../README.md)** para `lab-1` v3.0: montarse sobre Sourcegraph/Zoekt como **capa especializada de equivalencia funcional y auditoría contra repos dorados** en compañías con múltiples repositorios operando en simultáneo, en lugar de intentar competir como buscador general de código empresarial.
