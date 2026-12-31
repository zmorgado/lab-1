# Documento de Evaluación: Rankers Semánticos para Python y TypeScript, Barrido de `MAX_TOKENS` y Acoplamiento con Stage 4 (#63)

**Fecha:** 2026-12-31  
**Estado:** Evaluación aprobada y aplicada (`nomic-ai/CodeRankEmbed` simétrico, `MAX_TOKENS=1024`, techo duro `MAX_SUBTREE_LINES=80` en Stage 4)  
**Relacionado con:** Issue `#63`, Issue `#50`, Issue `#65`, Issue `#66`, [unixcoder-verificacion.md](unixcoder-verificacion.md)  
**Reproducción:**

```sh
cd backend
uv run python scripts/benchmark_rankers.py --json-out /tmp/benchmark_rankers_results.json
```

---

## 1. Entorno de Medición y Compatibilidad Operacional

- **Hardware / SO:** macOS 26.5.1 arm64 (`Apple M5`), 16 GiB RAM, inferencia **solo CPU** (sin CUDA ni MPS).
- **Runtime principal (`backend/.venv`):** Python 3.12, `torch 2.14.0`, `transformers 5.17.0`.
- **Runtime aislado para `codesage/codesage-small-v2`:** entorno efímero `uv run --no-project` con `torch 2.14.0` y `transformers 4.57.6`.
- **Estrategia de inferencia:** un proceso limpio por configuración (para que `ru_maxrss` Peak RSS y el tiempo de arranque en frío no se contaminen), codificación serial **1 a 1 sin padding** (`#50`), normalización L2 y similitud coseno pura.

### Hallazgo crítico de compatibilidad con `transformers 5.x`

| Modelo | Carga en `transformers 5.17.0` | `trust_remote_code` | Pooling | Dimensión | Máx. pos. |
| --- | --- | --- | --- | ---: | ---: |
| `nomic-ai/CodeRankEmbed` | **Nativa** (`NomicBertModel`) — sin `einops` ni shims | `False` | `cls` (`last_hidden_state[:, 0]`) | 768 | 8,192 |
| `codesage/codesage-small-v2` | **Incompatible** (`Conv1D` y `get_head_mask` removidos en v5; en `4.57.6` además requirió alias `modeling_utils.Conv1D = pytorch_utils.Conv1D`) | `True` (+ `add_eos_token=True`) | `mean` (con `attention_mask`) | 1024 | 2,048 |

### Carga en frío y RAM base (proceso aislado)

| Config | Transformers | Cold start (s) | RSS antes (MiB) | RSS tras carga (MiB) | Peak RSS total suite (MiB) |
| --- | --- | ---: | ---: | ---: | ---: |
| `coderank-sym` | 5.17.0 | **1.11** | 302.8 | **335.0** | **1,730.2** |
| `coderank-asym` | 5.17.0 | **1.16** | 302.3 | **334.6** | **1,734.7** |
| `codesage-small-v2` | 4.57.6 | 23.80 | 295.8 | 1,065.3 | 2,293.0 |

> **Nota sobre cold start de `codesage-small-v2`:** incluye descarga inicial de `pytorch_model.bin` (256 MB) durante la corrida; en ejecuciones posteriores desde caché el arranque sería menor, pero la RSS tras carga (`1,065.3 MiB` vs `335.0 MiB`) y el Peak RSS (`2,293.0 MiB` vs `1,730.2 MiB`) son consistentemente mayores en CodeSage.

### Baseline histórico UniXcoder (solo Python, referencia)

Según [unixcoder-verificacion.md](unixcoder-verificacion.md) y `BACKEND.md` (`#50`, Apple Silicon CPU, $K=50$ serial sin padding a `max_length=1023`):
- `word_freq_A.py` vs `word_freq_B.py`: `0.7940` (`@512`) y `0.9003` (`@1023`).
- $K=50$ funciones reales de `tests/fixtures/`: **3.28 s** (2.57 s en corrida de paridad), Peak RSS **757.5 MiB**.

---

## 2. Suite A — Escalera de Degradación Monotónica (11 niveles, `MAX_TOKENS=1024`)

Entradas: [testing_snippets.txt](../../backend/scripts/testing_snippets.txt) (Python) y [testing_snippets_ts.txt](../../backend/scripts/testing_snippets_ts.txt) (TypeScript).  
Bandas: **Clones** (`N1–N3`), **Hard Negatives** (`N4–N7`), **Unrelated** (`N8–N11`).

### Resumen Python

| Config | Spearman $\rho$ | Inversiones (/55) | Media N1–3 | Media N4–7 | Media N8–11 | Margen vs Hard | Margen vs Unrel |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `coderank-sym` | 0.7636 | 13 | 0.5411 | 0.5794 | 0.0913 | -0.0383 | 0.4497 |
| `coderank-asym` | 0.7636 | 13 | 0.5043 | 0.5045 | 0.0499 | -0.0002 | 0.4544 |
| `codesage-small-v2` | **0.8364** | **11** | **0.5638** | **0.4512** | **0.0366** | **+0.1127** | **0.5273** |

### Resumen TypeScript

| Config | Spearman $\rho$ | Inversiones (/55) | Media N1–3 | Media N4–7 | Media N8–11 | Margen vs Hard | Margen vs Unrel |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `coderank-sym` | 0.7727 | 12 | **0.5533** | 0.5757 | 0.0689 | -0.0223 | 0.4844 |
| `coderank-asym` | **0.8364** | **11** | 0.5363 | **0.5289** | 0.0516 | **+0.0075** | **0.4847** |
| `codesage-small-v2` | 0.7455 | 12 | 0.5107 | 0.5556 | **0.0473** | -0.0449 | 0.4634 |

### Desglose por nivel (cosenos)

| Nivel | Descripción | Py `coderank-sym` | Py `coderank-asym` | Py `codesage` | TS `coderank-sym` | TS `coderank-asym` | TS `codesage` |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| N01 | Clon Type-2 (renombrado) | 0.5979 | 0.5553 | 0.6775 | 0.6128 | 0.5610 | 0.6273 |
| N02 | Clon Type-3 (otra sintaxis) | 0.3980 | 0.3493 | 0.4193 | 0.5066 | 0.5024 | 0.3702 |
| N03 | Clon Type-4 (selección manual) | 0.6272 | 0.6083 | 0.5947 | 0.5406 | 0.5456 | 0.5345 |
| N04 | HardNeg: ordena por **clave** | **0.8712** | **0.7662** | **0.8679** | **0.7485** | **0.7208** | **0.8690** |
| N05 | HardNeg: lista de dicts/objetos por campo | 0.3242 | 0.2440 | 0.2368 | 0.5113 | 0.4423 | 0.5511 |
| N06 | HardNeg: filtrar por valor | 0.5285 | 0.4782 | 0.2811 | 0.5467 | 0.4731 | 0.4214 |
| N07 | HardNeg: invertir clave/valor | 0.5938 | 0.5295 | 0.4189 | 0.4961 | 0.4794 | 0.3809 |
| N08 | No rel.: strings | 0.1168 | 0.0738 | 0.0229 | 0.0773 | 0.0570 | 0.0297 |
| N09 | No rel.: I/O archivos | 0.0481 | -0.0016 | 0.0529 | -0.0128 | 0.0072 | 0.0643 |
| N10 | No rel.: red / HTTP | 0.0936 | 0.0543 | 0.0250 | 0.0659 | 0.0467 | 0.0333 |
| N11 | No rel.: factorial recursivo | 0.1068 | 0.0733 | 0.0455 | 0.1453 | 0.0957 | 0.0619 |

> **Lectura:** Todos los modelos separan nítidamente **no relacionados** (`~0.03–0.09`) de código sobre diccionarios/Records (`~0.45–0.87`), y todos caen en el mismo caso difícil **N04** (`item[0]` vs `item[1]`, o `localeCompare` por clave), donde la estructura léxica es casi idéntica y cambia un solo token crítico.

---

## 3. Suite B — Pares Funcionales Realistas vs Hard/Easy Negatives (`MAX_TOKENS=1024`)

### Resumen Python (5 pos + 3 hard_neg + 2 easy_neg)

| Config | Mean Pos | Mean HardNeg | Mean NegAll | Margen vs Neg | Margen vs Hard | Gap (minPos−maxNeg) | ROC-AUC |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `coderank-sym` | **0.5351** | 0.2963 | 0.1974 | 0.3377 | 0.2388 | +0.0158 | **1.0000** |
| `coderank-asym` | 0.4831 | 0.2970 | 0.1869 | 0.2962 | 0.1861 | -0.0203 | 0.9600 |
| `codesage-small-v2` | 0.4829 | **0.1839** | **0.1370** | **0.3458** | **0.2990** | **+0.0279** | **1.0000** |

### Resumen TypeScript (5 pos + 3 hard_neg + 2 easy_neg)

| Config | Mean Pos | Mean HardNeg | Mean NegAll | Margen vs Neg | Margen vs Hard | Gap (minPos−maxNeg) | ROC-AUC |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `coderank-sym` | **0.5425** | 0.5134 | 0.3502 | 0.1923 | 0.0291 | -0.1769 | **0.7600** |
| `coderank-asym` | 0.5141 | 0.4809 | 0.3175 | **0.1966** | 0.0332 | -0.1746 | **0.7600** |
| `codesage-small-v2` | 0.4645 | **0.4263** | **0.2729** | 0.1916 | **0.0382** | **-0.1474** | 0.6800 |

### Desglose por par

**Python**

| Kind | Par | `coderank-sym` | `coderank-asym` | `codesage-small-v2` |
| --- | --- | ---: | ---: | ---: |
| `pos` | `word_freq_A vs B` | 0.5981 | 0.5782 | 0.6349 |
| `pos` | `insert_sorted vs insort_right` | 0.3964 | 0.3649 | 0.2876 |
| `pos` | `bfs_deque vs bfs_levels` | 0.4468 | 0.4284 | 0.3785 |
| `pos` | `retry_loop vs retry_decorator` | 0.5681 | 0.4776 | 0.6252 |
| `pos` | `LRUCache(OrderedDict) vs BoundedCache(dict)` | 0.6662 | 0.5663 | 0.4882 |
| `hard_neg` | `insert_sorted vs dedupe_preserve_order` | 0.3807 | 0.3549 | 0.2007 |
| `hard_neg` | `retry_loop vs TokenBucket` | 0.1326 | 0.1509 | 0.0912 |
| `hard_neg` | `bfs_deque vs topological_sort_kahn` | 0.3756 | 0.3851 | 0.2597 |
| `easy_neg` | `word_freq_A vs bisect_left` | 0.0557 | 0.0428 | 0.0735 |
| `easy_neg` | `LRUCache vs parse_csv_rows` | 0.0423 | 0.0008 | 0.0600 |

**TypeScript / TSX**

| Kind | Par | `coderank-sym` | `coderank-asym` | `codesage-small-v2` |
| --- | --- | ---: | ---: | ---: |
| `pos` | `bisectLeft vs lowerBound(arrow rec)` | 0.4885 | 0.4576 | 0.4022 |
| `pos` | `debounce(closure) vs Debouncer(class)` | 0.7079 | 0.6625 | 0.6094 |
| `pos` | `groupBy(Map) vs partitionByKey(reduce)` | 0.4463 | 0.4120 | 0.4597 |
| `pos` | `mapWithConcurrency vs runBoundedQueue` | 0.4312 | 0.3924 | 0.4068 |
| `pos` | `RankList.tsx vs FilteredItems.tsx` | 0.6385 | 0.6457 | 0.4443 |
| `hard_neg` | `debounce vs throttle` | 0.6081 | 0.5665 | 0.5496 |
| `hard_neg` | `groupBy vs countBy` | 0.5883 | 0.5670 | 0.5287 |
| `hard_neg` | `bisectLeft vs partitionPivot` | 0.3438 | 0.3090 | 0.2005 |
| `easy_neg` | `RankList.tsx vs parseQueryString` | 0.1029 | 0.0915 | 0.0228 |
| `easy_neg` | `mapWithConcurrency vs deepClone` | 0.1077 | 0.0532 | 0.0630 |

> **Lectura clave:** En TypeScript, **`CodeRankEmbed` logra ROC-AUC `0.7600` frente a `0.6800` de `codesage-small-v2`** (y en Python simétrico `1.0000` con gap positivo `+0.0158`, mientras el modo asimétrico baja a `0.9600` con gap negativo `-0.0203`). Además `CodeRankEmbed` destaca en TSX (`0.6385` / `0.6457` vs `0.4443`). En ambos modelos, `debounce vs throttle` y `groupBy vs countBy` quedan altos por compartir APIs (`setTimeout`, `clearTimeout`, `Record`), lo que confirma el valor de la etapa de explicación LLM (`#43`) para contrastar diferencias finas de comportamiento.

---

## 4. Suites C1 & C2 — Escalamiento CPU/RAM ($K=50$) y Truncamiento

### C1 — $K=50$ funciones reales Python (`tests/fixtures/*.py.txt`)

| Config | `MAX_TOKENS` | Wall (s) | ms/cand | Trunc (%) | RSS tras run (MiB) | Peak RSS (MiB) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `coderank-sym` | 512 | 1.12 | 22.4 | 0.0% | 854.7 | 854.7 |
| `coderank-sym` | 1024 | 1.10 | 21.9 | 0.0% | 854.7 | 854.7 |
| `coderank-sym` | 2048 | 1.10 | 22.0 | 0.0% | 854.7 | 854.7 |
| `coderank-sym` | 4096 | 1.10 | 22.0 | 0.0% | 854.9 | 854.9 |
| `coderank-asym` | 512–4096 | 1.08 | 21.6–21.7 | 0.0% | 856.3–856.4 | 856.4 |
| `codesage-small-v2` | 512–2048 | 0.82–0.84 | 16.3–16.8 | 0.0% | 1,172.6 | 1,309.4 |

> Gracias a la inferencia serial sin padding (`#50`), **subir `MAX_TOKENS` no penaliza la latencia ni la RAM cuando los candidatos caben en la ventana**: `CodeRankEmbed` es ~3× más rápido que el baseline histórico de UniXcoder (`1.10 s` vs `3.28 s` en `#50`).

### C2 — $K=50$ funciones TypeScript/TSX (reales de `frontend/src/` + fixtures + 6 funciones largas sintéticas de 80–180 líneas)

| Config | `MAX_TOKENS` | Wall (s) | ms/cand | Trunc (%) | RSS tras run (MiB) | Peak RSS (MiB) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `coderank-sym` | 512 | 2.73 | 54.5 | 30.0% | 863.8 | 863.8 |
| `coderank-sym` | 1024 | **3.93** | 78.6 | 18.0% | **941.9** | **941.9** |
| `coderank-sym` | 2048 | 5.98 | 119.6 | 8.0% | 1,273.0 | 1,273.0 |
| `coderank-sym` | 4096 | 7.64 | 152.9 | 0.0% | 1,729.6 | 1,729.6 |
| `coderank-asym` | 512 | 2.70 | 54.1 | 30.0% | 864.4 | 864.4 |
| `coderank-asym` | 1024 | 3.99 | 79.8 | 18.0% | 943.2 | 943.2 |
| `coderank-asym` | 2048 | 5.99 | 119.8 | 8.0% | 1,274.2 | 1,274.2 |
| `coderank-asym` | 4096 | 7.78 | 155.7 | 0.0% | 1,734.1 | 1,734.1 |
| `codesage-small-v2` | 512 | 2.04 | 40.7 | 28.0% | 1,185.0 | 1,309.4 |
| `codesage-small-v2` | 1024 | 2.90 | 58.0 | 18.0% | 1,269.9 | 1,309.4 |
| `codesage-small-v2` | 2048 | 4.56 | 91.3 | 10.0% | 2,199.0 | 2,293.0 |

> **Curva cuadrática de atención en secuencias largas:** al pasar de `1024` a `4096` en `CodeRankEmbed` (con funciones largas), la latencia casi se duplica (`3.93 s → 7.64 s`) y la RSS sube `+788 MiB` (`941.9 → 1,729.6 MiB`). En `codesage-small-v2`, pasar de `1024` a `2048` dispara la RSS de `1,269.9 MiB` a `2,199.0 MiB` (`+929 MiB`!).

---

## 5. Suite C3 — Impacto de Truncamiento en Pares Largos

| Config | Lang | Raw tokens (A/B) | `512` | `1024` | `2048` | `4096` |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| `coderank-sym` | Python (`word_freq_A/B`) | 594 / 617 | 0.5328 *(trunc)* | **0.5981** | 0.5981 | 0.5981 |
| `coderank-sym` | TS (`ts_word_freq_A/B`) | 796 / 852 | 0.6764 *(trunc)* | **0.7324** | 0.7324 | 0.7324 |
| `coderank-asym` | Python (`word_freq_A/B`) | 594 / 617 | 0.5207 *(trunc)* | 0.5782 | 0.5782 | 0.5782 |
| `coderank-asym` | TS (`ts_word_freq_A/B`) | 796 / 852 | 0.6049 *(trunc)* | 0.6675 | 0.6675 | 0.6675 |
| `codesage-small-v2` | Python (`word_freq_A/B`) | 517 / 572 | 0.6689 *(trunc)* | 0.6349 | 0.6349 | — |
| `codesage-small-v2` | TS (`ts_word_freq_A/B`) | 683 / 790 | 0.4824 *(trunc)* | 0.6088 | 0.6088 | — |

- Subir de `512 → 1024` recupera **+0.0653** en Python y **+0.0560** en TypeScript con `coderank-sym` (y **+0.1264** en TS con `codesage-small-v2`), con un costo mínimo por par (`0.217 → 0.259 s` en Python, `0.216 → 0.347 s` en TS).

---

## 6. Suite C4 — Acoplamiento Stage 4 (`0.25–4.0`) ↔ Stage 5 (`MAX_TOKENS`)

### Distribución empírica de tokens por línea no vacía

| Config | Lang | n | p50 | p75 | p90 | p99 | max | Cap líneas @512 (p90) | @1024 (p90) | @2048 (p90) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `CodeRankEmbed` | Python | 72 | 10.7 | 11.9 | **13.1** | 14.7 | 14.8 | 39 | **78** | 157 |
| `CodeRankEmbed` | TypeScript | 62 | 11.5 | 12.8 | **13.7** | 18.3 | 18.5 | 37 | **75** | 149 |
| `codesage-small-v2` | Python | 72 | 8.2 | 10.0 | 11.4 | 13.2 | 13.2 | 45 | 90 | 180 |
| `codesage-small-v2` | TypeScript | 62 | 10.0 | 11.2 | 12.4 | 15.0 | 15.2 | 41 | 83 | 166 |

### Proyección de Stage 4 (`MAX_LENGTH_RATIO = 4.0`) para `CodeRankEmbed`

| Líneas no vacías del snippet | Máx. líneas subárbol (`4.0x`) | Tokens est. (Py p50 / p90) | Tokens est. (TS p50 / p90) | ¿Excede `1024`? | ¿Excede `2048`? |
| ---: | ---: | --- | --- | --- | --- |
| 5 | 20 | 213 / 262 | 231 / 275 | No | No |
| 15 | 60 | 640 / 785 | 693 / 825 | No | No |
| 40 | 160 | 1,707 / 2,093 | 1,847 / 2,199 | **Sí (> 1024)** | **Sí (p90 > 2048)** |
| 80 | 320 | 3,413 / 4,187 | 3,694 / 4,397 | **Sí** | **Sí** |
| 120 | 480 | 5,120 / 6,280 | 5,541 / 6,596 | **Sí** | **Sí** |

Con `MAX_LENGTH_RATIO = 4.0` sin techo absoluto, cualquier snippet de `>= 20` líneas no vacías puede dejar pasar subárboles de `>= 80` líneas que superan los `1,024` tokens (p90 ≈ `13.1–13.7` tokens/línea), provocando truncamiento silencioso en Stage 5.

---

## 7. Decisiones Aplicadas y Seguimiento

> **Estado actual:** Se aplicaron los defaults recomendados: `nomic-ai/CodeRankEmbed` en modo simétrico (`EMBEDDING_QUERY_PREFIX=""`), `EMBEDDING_MAX_TOKENS = 1024` y techo duro `MAX_SUBTREE_LINES = 80` en `ast_subtrees.py` (Stage 4). El estudio de intervalos proporcionales y efectividad en scripts `> 1024` tokens se sigue en `#66`.

1. **Modelo por defecto: `nomic-ai/CodeRankEmbed` en modo simétrico (`query_prefix=""`).**
   - Carga **nativamente** en `transformers>=5.0.0` (`trust_remote_code=False`, sin `einops` ni shims), mientras `codesage/codesage-small-v2` está roto en v5 y requirió un alias en `4.57.6`.
   - Mejor discriminación en Suite B **en el lenguaje nuevo** (TypeScript ROC-AUC `0.7600` vs `0.6800` de CodeSage; TSX `0.6385` vs `0.4443`) y perfecta en Python (`1.0000` con gap positivo `+0.0158`).
   - En `CodeRankEmbed`, el **modo simétrico** superó al asimétrico en Suite B Python (`1.0000` vs `0.9600`, gap `+0.0158` vs `-0.0203`), mantuvo empate en TS ROC-AUC (`0.7600`) con mejor media positiva (`0.5425` vs `0.5141`) y mejores scores en pares largos (Suite C3). El modo asimétrico (`EMBEDDING_QUERY_PREFIX`) conviene reservarlo para `#65` (NL-to-code), donde la query sí es lenguaje natural.
   - Menor huella de memoria: `335 MiB` tras carga vs `1,065 MiB` de CodeSage, y `942 MiB` vs `1,270 MiB` (`@1024`) / `1,273 MiB` vs `2,199 MiB` (`@2048`) en $K=50$ TS.

2. **Tope `MAX_TOKENS`: `1024` (seguimiento en `#66`).**
   - `512` trunca `word_freq_A/B` y `ts_word_freq_A/B`, perdiendo **5.6–6.5 puntos** de coseno (y **12.6** en CodeSage TS).
   - `1024` cubre íntegramente `word_freq_A/B`, `ts_word_freq_A/B` y el **100%** de las funciones reales de `tests/fixtures/*.py.txt`, con Peak RSS acotada (`~855–942 MiB`) y latencia CPU rápida (`1.10 s` Python, `3.93 s` TS con estrés sintético).
   - `2048` reduce truncamiento TS en el set de estrés (`18% → 8%`), pero aumenta latencia `+52%` (`3.93 → 5.98 s`) y RSS `+331 MiB` (`942 → 1,273 MiB`) sin mejora en `word_freq_A/B` ni `ts_word_freq_A/B`.

3. **Acoplamiento con Stage 4 (`MIN_LENGTH_RATIO = 0.25`, `MAX_LENGTH_RATIO = 4.0`, `MAX_SUBTREE_LINES = 80`):**
   - Se mantiene la relación relativa `0.25–4.0` para snippets cortos/medios (`<= 19` líneas no vacías), ya que $19 \times 4 = 76$ líneas caben dentro de `1024` tokens al p90 (`75–78` líneas).
   - **Aplicado:** cota superior absoluta `MAX_SUBTREE_LINES = 80` en `ast_subtrees.py` (`max_lines = min(snippet.lines * MAX_LENGTH_RATIO, MAX_SUBTREE_LINES)`) para evitar que snippets largos (`>= 40` líneas) admitan subárboles de `160–480` líneas que se truncarían silenciosamente y elevarían latencia/RAM en CPU.
   - **Seguimiento (`#66`):** estudiar el comportamiento del filtro proporcional vs. techo duro (incluyendo el caso borde de snippets `> 320` líneas), medir efectividad de `CodeRankEmbed` en scripts `> 1024` tokens, evaluar extender `MAX_TOKENS` para scripts mayores y probar la hipótesis de que la mayor parte del contenido semántico discriminativo permanece en los primeros `1024` tokens.
   - *(Opcional futuro)*: dado que ambos modelos puntuaron alto `debounce vs throttle` y `groupBy vs countBy`, y `N04` (sort por clave vs valor), no conviene depender de un umbral fijo de coseno; la combinación de **ranking relativo + explicación LLM (`#43`)** sigue siendo la decisión correcta.
