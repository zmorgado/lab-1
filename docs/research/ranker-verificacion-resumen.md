# Resumen Rápido: Evaluación de Modelos de Ordenamiento (Python y TypeScript)

**Fecha:** 2026-12-31  
**Documento técnico completo:** [ranker-verificacion.md](ranker-verificacion.md)  
**Estado:** Evaluación aprobada y aplicada (`CodeRankEmbed` simétrico, `MAX_TOKENS = 1024`, techo duro de `80` líneas en Stage 4; seguimiento en `#66`).

---

## Conclusión en 30 segundos

1. **Modelo aplicado:** **`CodeRankEmbed` en modo simétrico** (trata el código buscado y los candidatos de la misma forma). El modo asimétrico queda reservado para búsquedas con descripción en texto natural (`#65`).
2. **Límite de largo aplicado:** **1024 unidades de texto** (`MAX_TOKENS = 1024`).
3. **Filtro previo aplicado:** techo duro de **80 líneas** (`MAX_SUBTREE_LINES = 80`) por candidato en `ast_subtrees.py` para no procesar funciones gigantes que igual se van a recortar. El estudio de intervalos proporcionales y scripts `> 1024` tokens se sigue en `#66`.

---

## 1. Comparación rápida de modelos

Se compararon **CodeRankEmbed** (modos simétrico y asimétrico) y **CodeSage** en Python y TypeScript, corriendo solo en procesador (sin placa gráfica).

| Aspecto | CodeRankEmbed (simétrico) | CodeRankEmbed (asimétrico) | CodeSage |
| :--- | :--- | :--- | :--- |
| **Compatibilidad con el proyecto** | Funciona directo, sin parches | Funciona directo, sin parches | Incompatible con la versión actual de las librerías (requirió versión vieja y parche manual) |
| **Tiempo de arranque** | ~1.1 s | ~1.2 s | ~23.8 s *(incluye descarga inicial)* |
| **Memoria al cargar** | ~335 MB | ~335 MB | ~1,065 MB |
| **Pico de memoria en pruebas** | ~1,730 MB | ~1,735 MB | ~2,293 MB |
| **Precisión en casos reales (Python)** | **Perfecta** (separó todos los equivalentes de los que no lo son) | Muy buena, con un pequeño solapamiento | **Perfecta** |
| **Precisión en casos reales (TypeScript y componentes de interfaz)** | **Mejor** | **Mejor** | Claramente más baja |
| **Velocidad en 50 funciones Python** | ~1.1 s *(3× más rápido que UniXcoder)* | ~1.1 s | ~0.8 s |

---

## 2. Qué hacen bien y dónde fallan todos

- **Código que no tiene nada que ver:** ambos modelos lo descartan con mucha claridad.
- **Componentes de interfaz (TypeScript / React):** CodeRankEmbed rinde bastante mejor que CodeSage.
- **El punto débil común:** cuando dos funciones son casi idénticas en estructura pero cambia un detalle clave de lógica (por ejemplo, ordenar por *clave* en vez de por *valor*, o `debounce` contra `throttle`, o agrupar contra contar).
  - **Implicación práctica:** no conviene filtrar por un puntaje fijo de similitud; sigue siendo necesario mostrar el ranking relativo acompañado de la **explicación generada por inteligencia artificial** para marcar esas diferencias finas.

---

## 3. ¿Cuánto código dejar entrar antes de recortar?

Se probó qué pasa al variar el límite de largo (`512`, `1024`, `2048` y `4096` unidades de texto):

| Límite | Qué pasa en la práctica | Tiempo (50 funciones TypeScript) | Memoria (TypeScript) | Veredicto |
| ---: | :--- | ---: | ---: | :--- |
| **512** | Recorta funciones medianas y hace caer bastante la precisión | 2.7 s | ~864 MB | Demasiado corto |
| **1024** | Cubre el 100% de las funciones reales de prueba en Python y casi todas en TypeScript | **3.9 s** *(1.1 s en Python)* | **~942 MB** | **Mejor equilibrio** |
| **2048** | Reduce recortes solo en funciones artificialmente largas, sin mejorar los casos normales | 6.0 s *(+52%)* | ~1,273 MB | Solo si se priorizan funciones muy largas |
| **4096** | Casi duplica el tiempo y suma ~790 MB de memoria frente a 1024 | 7.6 s | ~1,730 MB | Costoso para el beneficio |

> **Dato útil:** en Python con funciones normales, subir el límite no agrega demora mientras las funciones entren completas, porque se procesan de a una sin relleno extra.

---

## 4. El problema con el filtro previo de tamaño

Hoy el filtro previo acepta candidatos que midan entre **0.25× y 4×** el largo del fragmento pegado por el usuario.

- Con el límite de **1024**, entran completas alrededor de **75 a 78 líneas** de código (9 de cada 10 veces).
- Para fragmentos cortos o medianos (**hasta 19 líneas**), multiplicar por 4 da como máximo 76 líneas y todo encaja bien.
- Para fragmentos largos (**40 líneas o más**), multiplicar por 4 deja pasar funciones de **160 a 480 líneas** que igual se van a recortar en silencio al evaluarlas, gastando tiempo y memoria sin aportar información.

**Decisión aplicada:** se mantuvo la regla de `0.25×` a `4×`, agregando un techo absoluto de **80 líneas** (`MAX_SUBTREE_LINES = 80`) por candidato en `ast_subtrees.py`. El estudio de intervalos proporcionales y de efectividad en scripts `> 1024` tokens queda en `#66`.

---

## 5. Decisiones aplicadas y seguimiento

- [x] Confirmar **`CodeRankEmbed` en modo simétrico** como modelo por defecto para búsqueda código → código.
- [x] Confirmar límite **`MAX_TOKENS = 1024`**.
- [x] Agregar el techo máximo de **80 líneas** (`MAX_SUBTREE_LINES = 80`) en el filtro previo (`ast_subtrees.py`).
- Seguimiento de scripts largos (`> 80` líneas / `> 1024` tokens) e intervalos proporcionales: `#66`.
