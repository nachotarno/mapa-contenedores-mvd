# Mapa de contenedores de Montevideo

Mapa interactivo con los contenedores de residuos domiciliarios de Montevideo, sus halos de cobertura (50 m de diámetro), los días desde el último levante, la acumulación por circuito, los contenedores inactivos, el Programa Hogares Sustentables y la densidad de población.

**Ver el mapa:** https://nachotarno.github.io/mapa-contenedores-mvd/

## Cómo se actualiza

Todos los días a las 07:00 (hora de Montevideo) GitHub Actions corre `build.py`, que:

1. baja la foto más reciente de levantes de contenedores del catálogo de datos abiertos de la Intendencia;
2. baja los circuitos de recolección vigentes y sus turnos desde el GeoServer de la Intendencia;
3. baja el mapa del Programa Hogares Sustentables (si falla, usa el último guardado);
4. reparte la población del Censo 2011 (zonas censales) y calcula la cobertura de los halos;
5. arma `index.html` desde `template.html` y lo publica en GitHub Pages.

Para actualizar en el momento: pestaña **Actions** → **Actualizar mapa** → **Run workflow**.

Si un día falla (por ejemplo porque la Intendencia cambió el formato de un archivo), GitHub avisa por mail y la página queda con los datos del último día que funcionó.

## Fuentes

- Información de levantes de contenedores domiciliarios — Intendencia de Montevideo, catalogodatos.gub.uy
- Zonas de recorrido vigentes con turno y zonas censales (Censo 2011) — GeoServer de la Intendencia de Montevideo
- Programa Hogares Sustentables — montevideo.gub.uy
- Mapa base © Esri; manzanas y nombres de calles © Intendencia de Montevideo
