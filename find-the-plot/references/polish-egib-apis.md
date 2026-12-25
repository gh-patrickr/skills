# Official Polish Government Geospatial Services (EGiB, ULDK, ORTO, RCN)

All services below are official, free, public Polish geospatial endpoints operated by the Head Office of Geodesy and Cartography (**GUGiK**) or the Warsaw Office of Geodesy and Cadastre (**BGiK m.st. Warszawy**). No API key is required.

---

## 1. Warsaw BGiK GeoServer WFS (Fastest for Warsaw)

- **Endpoint:** `https://wms2.um.warszawa.pl/geoserver/wfs/wfs`
- **Protocol:** OGC WFS 2.0.0 (`outputFormat=application/json`, `CQL_FILTER` supported)
- **Feature types:**
  - `wfs:dzialki` — `ID_DZIALKI`, `NUMER_DZIALKI`, `NUMER_OBREBU`, `NAZWA_OBREBU`, `NAZWA_GMINY`, `DATA`, `GEOMETRY` (`MultiPolygon`). Note: `POLE_EWIDENCYJNE` is `null` in the public feed; use server-side ECQL `area(GEOMETRY)` in metric `EPSG:2178` instead!
  - `wfs:budynki` — `ID_BUDYNKU`, `RODZAJ` (`m` residential, `t` transport/garage, `g` farm/outbuilding, `b` office, `h` commercial, `i` other), `KONDYGNACJE_NADZIEMNE`, `KONDYGNACJE_PODZIEMNE`, `GEOMETRY` (`MultiPolygon`).
  - `wfs:punkty_adresowe` — `NAZWA_GMINY`, `NAZWA_MIEJSCOWOSCI`, `NAZWA_ULICY`, `NUMER_PORZADKOWY`, `KOD_POCZTOWY`, `ID_IIP`, `SHAPE` (`Point`).
  - `wfs:ulice`, `wfs:place`, `wfs:miejscowosci`.

### Crucial CRS & Axis-Order Gotcha

- Native CRS is **PUWG 2000 Zone 7 (`EPSG:2178`)** — metric Easting (~7,500,000 m), Northing (~5,780,000 m), with <0.01% area distortion across Warsaw.
- In `CQL_FILTER`, a bare `BBOX(GEOMETRY, minE, minN, maxE, maxN)` uses `Northing, Easting` axis order and returns zero features if you pass `(Easting, Northing)`. **Always include the 6th CRS argument:**
  ```text
  BBOX(GEOMETRY, 7505000, 5780000, 7507000, 5782000, 'EPSG:2178')
  ```
- Server-side area filtering works directly on `wfs:dzialki`:
  ```text
  ID_DZIALKI LIKE '146516_8.%' AND area(GEOMETRY) BETWEEN 470 AND 476
  ```
- **Avoid `count=` with `area(GEOMETRY)`:** Warsaw GeoServer returns `HTTP 400 NoApplicableCode` when `count` is combined with `area(GEOMETRY)` on larger result sets. Omit `count` (or retry without it on HTTP 400).
- **Batched `OR` BBOX queries work cleanly:** combining 10–20 parcel bboxes as `BBOX(GEOMETRY,...) OR BBOX(GEOMETRY,...)` fetches buildings or address points ~15× faster than per-parcel requests.

### Warsaw District TERYT Prefixes (`ID_DZIALKI` prefix)

| TERYT Prefix | District (`NAZWA_GMINY`) |
| --- | --- |
| `146502_8` | Dzielnica Bemowo |
| `146503_8` | Dzielnica Białołęka |
| `146504_8` | Dzielnica Bielany |
| `146505_8` | Dzielnica Mokotów |
| `146506_8` | Dzielnica Ochota |
| `146507_8` | Dzielnica Praga-Południe |
| `146508_8` | Dzielnica Praga-Północ |
| `146509_8` | Dzielnica Rembertów |
| `146510_8` | Dzielnica Śródmieście |
| `146511_8` | Dzielnica Targówek |
| `146512_8` | Dzielnica Ursus |
| `146513_8` | Dzielnica Ursynów |
| `146514_8` | Dzielnica Wawer |
| `146515_8` | Dzielnica Wesoła |
| `146516_8` | Dzielnica Wilanów |
| `146517_8` | Dzielnica Włochy |
| `146518_8` | Dzielnica Wola |
| `146519_8` | Dzielnica Żoliborz |

---

## 2. GUGiK National Aggregate EGiB WFS (All of Poland)

- **Endpoint:** `https://mapy.geoportal.gov.pl/wss/service/PZGIK/EGIB/WFS/UslugaZbiorcza`
- **Protocol:** OGC WFS 2.0.0 (GML 3.2 output, `EPSG:2180` PUWG 1992 metric coordinates)
- **Feature types:**
  - `ms:dzialki` — `geom`, `ID_DZIALKI`, `NUMER_DZIALKI`, `NUMER_OBREBU`, `NAZWA_OBREBU`, `NAZWA_GMINY`, `POLE_EWIDENYJNE` (note GUGiK spelling without `C`), `DATA`.
  - `ms:budynki` — `geom`, `ID_BUDYNKU`, `RODZAJ`, `KONDYGNACJE_NADZIEMNE`, `KONDYGNACJE_PODZIEMNE`.
- **Axis order note:** For WFS 2.0.0 with `urn:ogc:def:crs:EPSG::2180`, `BBOX` takes `minN,minE,maxN,maxE,urn:ogc:def:crs:EPSG::2180` (Northing first, Easting second). Query in tiles of ~500 m × 500 m to stay well below server feature limits.

---

## 3. GUGiK ULDK (Parcel Lookup Service)

- **Endpoint:** `https://uldk.gugik.gov.pl/`
- **By XY:** `?request=GetParcelByXY&xy=<lon>,<lat>,4326&result=id,voivodeship,county,commune,region,parcel,geom_wkt`
- **By ID:** `?request=GetParcelById&id=<ID_DZIALKI>&result=id,voivodeship,county,commune,region,parcel,geom_wkt&srid=2180`
- First response line is `0` on success, followed by pipe-delimited rows.

---

## 4. GUGiK High-Resolution Orthophoto WMS

- **Endpoint:** `https://mapy.geoportal.gov.pl/wss/service/PZGIK/ORTO/WMS/HighResolution`
- **Standard fallback:** `https://mapy.geoportal.gov.pl/wss/service/PZGIK/ORTO/WMS/StandardResolution`
- **Parameters (WMS 1.1.1 — always Easting, Northing order):**
  - `SERVICE=WMS&VERSION=1.1.1&REQUEST=GetMap&LAYERS=Raster&STYLES=&SRS=EPSG:2178` (or `EPSG:2180`)
  - `BBOX=<minE>,<minN>,<maxE>,<maxN>&WIDTH=600&HEIGHT=600&FORMAT=image/jpeg`
- High-resolution orthophotos in Warsaw and major cities reach ~5–10 cm/pixel — sharp enough to count individual skylights, solar panels, dormers, roof ridges, garden hedges, and parked cars.
- **Blank white tile gotcha:** `HighResolution` returns a valid `image/jpeg` that is solid white (~10–40 KB depending on `WIDTH×HEIGHT`) for sectors without high-res coverage (observed in Ursynów and southern Wilanów). Always verify payload size (`>= max(18 KB, 0.05 * W * H)`) and fall back to `StandardResolution` when a blank tile is returned.

---

## 5. GUGiK KIEG WMS (`GetFeatureInfo`) & Direct Geoportal Link

- **KIEG WMS:** `https://integracja.gugik.gov.pl/cgi-bin/KrajowaIntegracjaEwidencjiGruntow` (`LAYERS=dzialki,budynki`, `REQUEST=GetFeatureInfo`, `INFO_FORMAT=text/html`) — returns county-level EGiB metadata table.
- **Direct interactive parcel viewer URL:**
  `https://mapy.geoportal.gov.pl/imap/Imgp_2.html?identifyParcel=<ID_DZIALKI>`

---

## 6. GUGiK RCN WFS (Notarised Real Estate Transactions)

- **Endpoint:** `https://mapy.geoportal.gov.pl/wss/service/rcn`
- **Protocol:** OGC WFS 1.1.0 (`EPSG:2180`, XML `FILTER` with `msGeometry`)
- **Axis-order gotcha:** `<Box srsName="EPSG:2180"><coordinates>minN,minE maxN,maxE</coordinates></Box>` expects **Northing first, Easting second** (`n2180,e2180`). Passing `(e2180, n2180)` silently queries transposed coordinates in another voivodeship and returns unrelated sales!
- **Feature types:**
  - `ms:lokale` — flat/apartment sales
  - `ms:budynki` — building/house sales
  - `ms:dzialki` — land/parcel sales
  - `ms:powiaty` — county coverage
- Useful as a supplementary check on a confirmed parcel (`--check-rcn` in `find_plot.py ortho`), though only properties with recorded notarised sales appear in RCN.
- **Useful fields (verified 2026-12):** `DOK_DATA`, `TRAN_CENA_BRUTTO`, `TRAN_RODZAJ_RYNKU` (`rynekPierwotny`/`rynekWtorny`), `NIER_RODZAJ`, and per layer `DZI_ID_DZIALKI` + `DZI_POW_EWID` (m²) + `DZI_ADRES`, `BUD_ID_BUDYNKU` + `BUD_POW_UZYT` + `BUD_ADRES`, `LOK_POW_UZYT` + `LOK_LICZBA_IZB` + `LOK_ADRES`. Addresses look like `MSC:Warszawa;UL:ulica Syta;NR_PORZ:181`. Geometry `GEOMETRIA` posList is in **N E** order.
- Matching a listing's plot area against `DZI_POW_EWID`, or its usable area against `BUD_POW_UZYT`/`LOK_POW_UZYT`, near the pin is a strong address lead. `find_plot.py rcn` and `auto` do this automatically.

---

## 7. GUGiK UUG Reverse Geocoder (nationwide addresses)

- **Endpoint:** `https://services.gugik.gov.pl/uug/?request=GetAddressReverse&location=POINT(<lon> <lat>)&srid=4326`
- Returns JSON `results["1"]` with `street` (`"ulica Syta"`), `number`, `code` (postcode), `city`, `distance` (m, search radius 100 m). Used by `parcel-info` / `update-dreamhome` outside Warsaw, or when no EMUiA point lies inside the parcel.

## 8. ULDK point → parcel / TERYT

- `https://uldk.gugik.gov.pl/?request=GetParcelByXY&xy=<lon>,<lat>,4326&result=id` → `0\n<ID_DZIALKI>`. An ID starting with `1465` means Warsaw. `auto` uses this to choose Warsaw BGiK vs nationwide GUGiK.
