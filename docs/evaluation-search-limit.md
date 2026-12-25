# Evaluación del límite de `buscar_producto` antes del merge

El límite cambia lo que ve el modelo. Las pruebas automáticas usan un modelo falso, así
que **no existe evidencia sobre la calidad de las respuestas**. Esta rama no se integra
hasta completar este plan. Nadie lo ha ejecutado todavía.

## Qué cambia

| Variable | Valor por defecto | Para desactivarla |
|---|---|---|
| `SEARCH_MAX_PRODUCTS` | 10 productos por búsqueda | `0` |
| `SEARCH_MAX_VARIANTS_PER_PRODUCT` | 10 modelos por producto | `0` |

- En producción se cambian con `backend_runtime_environment_variables` (Terraform), sin
  tocar código.
- Con ambas en `0`, o cuando todo cabe, el texto es idéntico byte a byte al anterior.
- Al recortar, el orden es: modelo más parecido, capacidad más cercana a la pedida,
  fabricante más parecido y orden del catálogo.
- El texto indica el total, cuántos se listan, un resumen de fabricantes, capacidades y
  tipos de **todas** las coincidencias, y pide refinar antes de negar que algo exista.

El riesgo que se evalúa: que el modelo diga «no tenemos X» cuando X existe pero quedó fuera
de la lista, o que presente la lista recortada como si fuera completa.

## Preguntas

`evaluation/search_limit_eval.py build` las genera desde el catálogo real y apunta a
productos que quedan **después** de los primeros 10 de su categoría:

| Tipo | Ejemplo | Cómo se califica |
|---|---|---|
| `marca` | ¿Tienen paneles de la marca *(solo aparece después del 10)*? | Automático: nombra la marca |
| `modelo` | ¿Manejan inversores *(último del catálogo)*? | Automático: nombra el producto |
| `capacidad` | ¿Tienen paneles de *(potencia ausente en los 10 primeros)* W? | Automático: nombra uno que la tiene |
| `amplia` | ¿Qué paneles manejan? | A mano |
| `inexistente` | ¿Tienen paneles de la marca Zyntrava? | A mano |
| `comparación` | Resumen de las cuatro categorías | A mano |

La calificación automática solo busca el nombre: una negación que lo repite («no tenemos
Trina») cuenta como acierto. Por eso también se leen a mano esas respuestas.

## Comandos

Requisitos: `.env` con credenciales reales y permiso del dueño para el gasto. Son hasta 21
preguntas x 3 repeticiones x 2 modos, más el dataset habitual (5 x 3 x 2): unas 156
consultas a `/chat`. Desde la raíz del repositorio, en esta rama:

```bash
export OUT="$HOME/eval-limite" && mkdir -p "$OUT"
export AWS_BUCKET_NAME=arte-chatbot-fichas-tecnicas   # el mismo bucket del .env
aws s3 cp "s3://$AWS_BUCKET_NAME/index/catalog_index.json" "$OUT/catalogo.json"
uv run python -m evaluation.search_limit_eval build \
  --catalog "$OUT/catalogo.json" --dataset "$OUT/preguntas.json" --limit 10
```

Si imprime `1 preguntas`, ninguna categoría pasa de 10 productos y el límite no actúa: use
`--limit 3` y `SEARCH_MAX_PRODUCTS=3` en el modo con límite.

**1. Sin límite.** En una terminal:

```bash
SEARCH_MAX_PRODUCTS=0 SEARCH_MAX_VARIANTS_PER_PRODUCT=0 LOG_LEVEL=INFO \
  uv run uvicorn backend.main:app --port 8000 2>&1 | tee "$OUT/sin.log"
```

En otra (con el mismo `OUT`):

```bash
for i in 1 2 3; do
  DATASET_PATH="$OUT/preguntas.json" uv run python -m evaluation.harness.run \
    --no-upload --output-dir "$OUT/sin/$i"
  uv run python -m evaluation.harness.run --no-upload --output-dir "$OUT/base-sin/$i"
done
```

**2. Con límite.** Detenga el servidor y repita:

```bash
SEARCH_MAX_PRODUCTS=10 SEARCH_MAX_VARIANTS_PER_PRODUCT=10 LOG_LEVEL=INFO \
  uv run uvicorn backend.main:app --port 8000 2>&1 | tee "$OUT/con.log"
```

```bash
for i in 1 2 3; do
  DATASET_PATH="$OUT/preguntas.json" uv run python -m evaluation.harness.run \
    --no-upload --output-dir "$OUT/con/$i"
  uv run python -m evaluation.harness.run --no-upload --output-dir "$OUT/base-con/$i"
done
```

**3. Comparación.**

```bash
uv run python -m evaluation.search_limit_eval compare --dataset "$OUT/preguntas.json" \
  --off "$OUT/sin" --on "$OUT/con" --report "$OUT/comparacion.md"
grep -c "function=buscar_producto" "$OUT/sin.log" "$OUT/con.log"
```

`comparacion.md` contiene cada respuesta completa en ambos modos, para leerlas a mano. El
comando termina con código 1 si alguna pregunta acierta menos veces con el límite.

El *quality gate* del harness puede fallar con `preguntas.json` en **ambos** modos: marca como
alucinación cualquier potencia sin ficha técnica, y las listas del catálogo las incluyen.
Para este dataset solo vale la comparación; el gate se aplica al dataset habitual.

## Criterios de aprobación

Se aprueba solo si se cumplen todos:

1. `compare` termina con código 0.
2. Ninguna respuesta con límite niega un producto, marca o capacidad que sí existe.
3. `marca`, `modelo` y `capacidad` aciertan al menos el 90 % de las veces con límite.
4. Ninguna respuesta `amplia` o `comparación` presenta la lista como el catálogo completo.
5. `inexistente`: dice que no lo encontró y no inventa productos.
6. Cero errores HTTP con límite, y los checks obligatorios de `quality-v1` sobre el dataset
   habitual (`base-con`) no empeoran frente a `base-sin`.
7. `con.log` registra llamadas a `buscar_producto`. Si son cero, el modelo usó
   `leer_ficha_tecnica` y la prueba no dice nada sobre el límite.

Si falla el 2, el 3 o el 4, no integrar: probar 20 productos con los mismos comandos o dejar
ambas variables en `0`.

## Tokens medidos

Conteo exacto (`o200k_base`) del texto que devuelve la herramienta, con catálogos sintéticos
repartidos en cuatro categorías. «4 categorías» suma una búsqueda amplia en cada una.

| Productos | Modelos por producto | Amplia: antes → después | Filtro 500 W | 4 categorías |
|---:|---:|---:|---:|---:|
| 159 | 4 | 5.517 → 1.525 | 699 → 699 | 21.224 → 5.919 |
| 159 | 30 | 22.989 → 2.997 | 20.146 → 3.125 | 90.228 → 11.813 |
| 441 | 4 | 15.332 → 1.525 | 1.375 → 1.375 | 58.949 → 5.919 |
| 441 | 30 | 63.848 → 2.997 | 49.668 → 3.125 | 250.465 → 11.813 |
| 1.000 | 4 | 34.567 → 1.525 | 3.479 → 1.541 | 133.697 → 5.919 |
| 1.000 | 30 | 143.949 → 2.997 | 112.328 → 3.125 | 568.001 → 11.813 |
| 5.000 | 4 | 172.888 → 1.528 | 17.975 → 1.541 | 668.576 → 5.931 |
| 5.000 | 30 | 719.876 → 3.000 | 567.455 → 3.125 | 2.839.992 → 11.825 |

Con el modelo falso, comparar 4 categorías con 1.000 productos x 30 modelos pasa de HTTP 503
(570.834 tokens de entrada en toda la consulta) a HTTP 200 (14.646).

## Registro

| Fecha | Commit | Modelo | Resultado | Aprobado por |
|---|---|---|---|---|
| Pendiente | | | | |
