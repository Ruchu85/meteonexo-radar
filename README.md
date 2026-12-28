# MeteoNexo radar

Procesador del radar de [TiempoEn](https://tiempoen.es/radar). Cada 10 minutos GitHub Actions descarga los compuestos de reflectividad (DBZH) de EUMETNET OPERA, los reproyecta a Web Mercator, los recorta a Península y Baleares y publica en GitHub Pages la última hora observada más una previsión inmediata (nowcast) de la próxima hora, como PNG transparentes y un `manifest.json`:

- Manifiesto: https://ruchu85.github.io/meteonexo-radar/manifest.json
- Estado del último ciclo: https://ruchu85.github.io/meteonexo-radar/health.json

Un ciclo fallido no publica nada: Pages sigue sirviendo la última secuencia válida.

## Previsión inmediata

Los fotogramas con `kind: "forecast"` (+10 a +60 min) se calculan con [pysteps](https://pysteps.github.io/): movimiento por Lucas-Kanade a partir de las observaciones de hace 20, 10 y 0 minutos, y advección semi-lagrangiana del último campo. Solo desplaza los ecos observados: no crea ni intensifica lluvia, así que no anticipa tormentas que aún no existen. Si falta alguna entrada o el cálculo falla, se publican solo las observaciones.

## Nubes de satélite

Bajo la lluvia del radar se dibujan las nubes del infrarrojo de Meteosat (MTG, 10,5 µm, cada 10 minutos, de día y de noche), obtenidas del WMS EUMETView de [EUMETSAT](https://view.eumetsat.int/). Si el satélite no responde, se publica solo la lluvia.

## Pronóstico por horas (ICON-EU)

`model.py` publica en `model/` la precipitación prevista (mm/h) y la nubosidad del modelo ICON-EU del Deutscher Wetterdienst, horaria hasta +78 h y cada 3 h hasta +120 h, cuando DWD termina una pasada (00/06/12/18 UTC). Si falla, el radar se publica igualmente y se conserva el pronóstico anterior.

## Avisos meteorológicos (CAP de AEMET)

`avisos.py` lee el canal público de avisos de AEMET (RSS + fichero CAP de `www.aemet.es`; no usa clave ni OpenData) justo antes de construir el sitio y publica `avisos.json`: avisos por zona de aviso, con la hora de la última comprobación correcta (`checked_at`), la hora del fichero de AEMET (`source_time`) y la atribución. Solo se reescribe si toda la lectura ha ido bien; si falla, se conserva el fichero anterior con su hora antigua. Solo lista las zonas que trae el fichero de AEMET (47-58 de las 182 en las capturas de diciembre de 2026). Niveles según el anexo CAP de AEMET: `Minor` verde, `Moderate` amarillo, `Severe` naranja, `Extreme` rojo.

- `avisos-zonas.json`: tabla oficial de AEMET (Plan Meteoalerta, edición de agosto de 2017) de código INE de municipio a zona de aviso.
- `avisos-registro.json`: registro de 21 días del retraso entre la comprobación y la construcción del sitio.

## Fuente y licencia de los datos

Datos de radar: [EUMETNET OPERA](https://eumetnet.github.io/openradardata-documentation/), [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Procesado (reproyección por vecino más próximo, recorte, escala de color y extrapolación) por MeteoNexo.

Nubes: © EUMETSAT (Meteosat).

Avisos: [AEMET](https://www.aemet.es/es/eltiempo/prediccion/avisos), avisos Meteoalerta en formato CAP; procesado por MeteoNexo.

Pronóstico: Quelle: [Deutscher Wetterdienst](https://opendata.dwd.de/weather/nwp/icon-eu/) (DL-DE-BY-2.0 / GeoNutzV), modelo ICON-EU; recortado, reproyectado y coloreado por MeteoNexo.

## Local

```bash
pip install -r requirements.txt
python worker.py --probe      # lista observaciones recientes sin descargar
python worker.py              # un ciclo en ./data (requiere Linux/macOS/WSL)
python -m unittest discover -s tests -v
```

El código fuente de este procesador se mantiene sincronizado con `radar/` del repositorio de la web.

## Previsión ECMWF (`ecmwf.py`, `prevision.yml`)

Previsión de los 8.122 municipios a partir de los [datos abiertos del ECMWF](https://www.ecmwf.int/en/forecasts/datasets/open-data) (CC BY 4.0), leídos de su copia pública en Google Cloud. Sin claves.

- Pasada única de 0,1° (unos 9 km): temperatura, viento, rachas, nubes y humedad, 7 días. Conjunto de 50 pasadas de 0,25°: probabilidad y cantidad de lluvia, y la tendencia de los días 8 a 15.
- `radar.yml` pregunta en cada ciclo si hay una pasada nueva completa (`ecmwf.py --check`) y lanza `prevision.yml`, que tarda unos minutos y guarda el resultado en la caché `ecmwf-`. El ciclo siguiente del radar lo copia a `prevision/` del sitio.
- Ficheros: `prevision/municipios/<INE>.json`, `ciudades.json` (54 ciudades indexables), `portada.json`, `provincias.json` e `index.json` (pasada publicada).
- `lugares.json`: código INE, coordenadas, altitud y huso de cada municipio.
- Los pasos del modelo son de 3 horas: las horas intermedias se interpolan y la lluvia se da por tramos de 3 horas. El ECMWF no publica en abierto niebla, índice UV ni cota de nieve.
- Si una pasada falla o trae valores imposibles, se conservan los ficheros anteriores.
