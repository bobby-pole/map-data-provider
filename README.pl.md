# Map Lab

[🇬🇧 English / Angielski](./README.md) · **Demo na żywo:** [maplab.robertlacheta.pl](https://maplab.robertlacheta.pl)

Świadomy źródeł dostawca danych geoprzestrzennych dla Steel Sentinel v2 oraz innych klientów GIS. Map Lab pobiera, normalizuje, buforuje, waliduje i ocenia publiczne warstwy infrastruktury dla wybranego obszaru zainteresowania (AOI), udostępniając wersjonowane kontrakty GeoJSON/API, metadane gotowości oraz działający offline podgląd mapowy MapLibre/PMTiles.

## Licencja

To repozytorium portfolio udostępnia kod źródłowy, lecz nie jest oprogramowaniem open source. Kod objęty jest licencją [PolyForm Strict 1.0.0](./LICENSE): dozwolone jest użycie niekomercyjne i edukacyjne; redystrybucja, modyfikacja i użycie komercyjne są zabronione. [Wyjątek oceny portfolio](./PORTFOLIO_EVALUATION_EXCEPTION.md) dodatkowo pozwala potencjalnym pracodawcom i rekruterom na inspekcję, klonowanie i lokalne uruchomienie projektu wyłącznie w celu oceny kandydatury Roberta Lachety.

Licencja dotyczy oryginalnego kodu, dokumentacji i fixture'ów przeglądowych projektu. Dane osób trzecich zachowują własne warunki; zob. [Licencjonowanie danych i atrybucja](./DATA_LICENSES.md).

## Co robi ten projekt

Map Lab realizuje warstwę dostawcy upstream, dzięki czemu klienci GIS (w pierwszej kolejności Steel Sentinel v2) mogą pobierać warstwy infrastruktury bez utrzymywania własnych zapytań Overpass, reguł tagowania, cache'owania czy oceny gotowości danych:

- **11 domen infrastruktury**: 9 wymaganych (`power`, `emergency`, `public`, `transport`, `bridges`, `water`, `gas`, `sewer`, `industrial`) oraz 2 opcjonalne (`telecom`, `district_heating`), z jawnym raportowaniem luk źródłowych zamiast cichych pustych warstw.
- **Ograniczony wybór AOI**: punkt z promieniem lub deterministyczny wybór polskich jednostek administracyjnych (PRG: województwa, powiaty, gminy).
- **Kontrakty cache-first**: kanoniczne warstwy `provider_geojson/v1`, weryfikowane sumami kontrolnymi pakiety `provider_domain_pack/v2` oraz eksport wielodomenowy `provider_multi_domain_export/v2`.
- **Walidacja, gotowość i przegląd**: wersjonowane reguły jakości danych, metadane wiarygodności/gotowości oraz trwały workflow decyzji przeglądowych (`open -> acknowledged -> resolved | accepted | ignored`).
- **Ścisła separacja źródeł**: analityczne wektory z OSM są oddzielone od nieautorytatywnych warstw manualnych oraz zewnętrznych nakładek WMS (KIUT/GESUT, ortofotomapa Geoportalu), które nigdy nie są wektoryzowane ani eksportowane.
- **Podgląd offline-first**: aplikacja inspekcyjna React + MapLibre GL JS strumieniująca kafelki MVT z lokalnych archiwów PMTiles przez żądania HTTP `Range`, a także artefakty GeoJSON gotowe do inspekcji w QGIS.

## Architektura i stos technologiczny

```text
Klient GIS / Przeglądarka
       │
       ▼
Node.js Express Provider (REST API + odczyty zakresowe PMTiles + statyczne SPA)
       │
       ▼
Python Geospatial Worker (OSMnx / GeoPandas / Shapely / PMTiles CLI)
```

- **Provider API**: Node.js 22, Express, TypeScript (REST API, orkiestracja cache, walidacja kontraktów, strumieniowanie PMTiles).
- **Worker geoprzestrzenny**: Python 3.14 (`uv`), OSMnx, GeoPandas, Shapely (ekstrakcja, przycinanie, normalizacja, walidacja, budowanie PMTiles).
- **Podgląd deweloperski**: React, TypeScript, Vite, MapLibre GL JS, Zustand.

### Struktura repozytorium

- `backend/geo_pipeline/` — worker geoprzestrzenny Python (`domains/`, `packs/`, `runtime/`, `sources/`, `raster/`, `layers/`).
- `backend-node/src/` — API Node/Express/TypeScript (`routes/aoi/`, `services/`, `types/`).
- `frontend/src/` — podgląd React + MapLibre (`components/`, `hooks/`, `stores/`, `types/`).
- `scripts/` — automatyzacja podzielona na `ci/`, `ops/` i `data/`.
- `docs/` — [spis dokumentacji](./docs/README.md), architektura, przewodniki operacyjne i datowane pomiary wydajności.

Pełna lista endpointów, schematy kontraktów i granice modułów znajdują się w [dokumentacji architektury](./docs/architecture/architecture.md).

## Szybki start

### Wymagania

- **Node.js** 22+ oraz **pnpm** (`11.0.9`)
- **uv** z **Python 3.14**

### Instalacja i weryfikacja offline

```bash
(cd backend && uv sync --locked --dev)
pnpm install
pnpm run verify:provider
```

`pnpm run verify:provider` uruchamia pełną bramkę jakości offline (testy Pythona, smoke check, 6 negatywnych sond kontraktowych, testy Node/frontend, lint i buildy) bez odpytywania Overpass ani WMS. `pnpm install` konfiguruje też hook `.githooks/pre-push` do szybkich sprawdzeń przed pushem (`pnpm run verify:pre-push`).

### Uruchomienie lokalne

Uruchom API i frontend w osobnych terminalach (lub użyj `docker compose up --build`):

```bash
pnpm --dir backend-node run dev
pnpm --dir frontend run dev
```

Otwórz `http://localhost:5173`.

### Pełne lokalne demo Rybnik i pomiary

Pełna migawka Rybnik jest celowo poza Gitem. Aby uruchomić dostawcę na przygotowanym bundle'u i opcjonalnie zebrać metryki dostawy:

```bash
./scripts/ops/pull_local_demo_bundle.sh \
  <deploy-user>@<vps-host>:<deploy-dir>/data/bundle/rybnik_35km
pnpm run demo:local
# W drugim terminalu:
pnpm --dir frontend run dev
pnpm run measure:demo
```

Dokładny scenariusz i ograniczenia interpretacyjne opisują [3–5 minutowe demo dostawcy](./docs/guides/demo.md) oraz [procedura pomiarowa](./docs/guides/performance_baseline.md).

## Wdrożenie produkcyjne i polityka akwizycji runtime

Demo na żywo pod adresem [maplab.robertlacheta.pl](https://maplab.robertlacheta.pl) działa jako pojedynczy wieloetapowy kontener Docker za reverse proxy. Polityką akwizycji steruje `MDQ_RUNTIME_MODE` (fail-closed; domyślnie `disabled`):

- `disabled` — serwuje wyłącznie przygotowane migawki.
- `demo_fixed_aoi` — publiczny tryb VPS udostępniający `POST /api/aoi/demo-acquisitions/rybnik_gmina_demo` dla zwalidowanego punktu z promieniem (do 10 km w granicach Polski) lub wyboru PRG w obrębie jednego powiatu dla dowolnego podzbioru z 11 domen, budując prezentację PMTiles. Ogólne endpointy runtime, wymuszanie odświeżenia i mutacje przeglądów zwracają `403 demo_aoi_restricted`.
- `local_bounded` — tryb deweloperski/operatorski (do 30 km lub 3 sąsiadujące powiaty PRG); nie wystawiać publicznie.
- `trusted` — tryb uwierzytelnionej integracji wymagający tokena bearer `MDQ_TRUSTED_ACQUISITION_TOKEN`.

Wszystkie akwizycje działają w trybie cache-first (24 h świeżości), są koalescowane, weryfikowane sumami kontrolnymi i datowane źródłowo. Szczegóły konfiguracji reverse proxy, bundle'i, retencji i rollbacku opisuje [przewodnik wdrożenia VPS](./docs/guides/deployment.md).

## Atrybucja danych

Warstwy oparte na OSM zachowują atrybucję [© OpenStreetMap contributors](https://www.openstreetmap.org/copyright) i [ODbL 1.0](https://opendatacommons.org/licenses/odbl/1-0/) zarówno w manifestach (`licenses/openstreetmap-odbl.md`), jak i w interfejsie mapy. KIUT/GESUT oraz ortofotomapa Geoportalu pozostają wyłącznie zewnętrznymi nakładkami referencyjnymi WMS. Szczegóły w [DATA_LICENSES.md](./DATA_LICENSES.md).

## Dokumentacja

- [Spis dokumentacji](./docs/README.md)
- [Architektura i kontrakty dostawcy](./docs/architecture/architecture.md)
- [Baza projektowa UI/UX (DESIGN.md)](./DESIGN.md)
- [3–5 minutowe demo dostawcy](./docs/guides/demo.md)
- [Przewodnik wdrożenia VPS](./docs/guides/deployment.md)
- [Procedura pomiarowa](./docs/guides/performance_baseline.md)
- [Contributing i bramki weryfikacyjne](./CONTRIBUTING.md)
- [Licencjonowanie danych i atrybucja](./DATA_LICENSES.md)
