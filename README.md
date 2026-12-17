# Zweig „rohdaten“

Enthält die Infrastrukturdaten der DB InfraGO AG (GeoPackage, Lizenz CC BY 4.0,
Bezug über Mobilithek/GovData) und das Umwandlungsskript. Die App lädt die Datei
`daten/Infrastrukturdaten.gpkg.zip` hier hoch; der Workflow `.github/workflows/infra.yml`
erzeugt daraus `infra/index.json` und `infra/netz-<kennung>.json` im Zweig main.

Quelle: DB InfraGO AG, Infrastrukturdaten, CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/deed.de).
Die Daten werden für die App vereinfacht und umgerechnet (aufbereitet).
