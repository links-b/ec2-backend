# Tokyo regional API for iOS and CLI clients

The API serves 30-minute environmental snapshots on a 1 m delivery grid, Tokyo PLATEAU building meshes and footprints, baked lighting textures, OpenStreetMap vectors, OSM place lookup, and pedestrian routes. Choose data coverage separately for each product. The environmental grid spans 300 km by 300 km, PLATEAU is limited to the available Tokyo 23-ward geometry, and OSM coverage depends on the published extract.

## Connection and client authentication

Use HTTPS on port 443, at `https://tokyo-r-edge-b2tcobqhljfo-2137223389.ap-northeast-1.elb.amazonaws.com`. The ALB verifies the provisioned X.509 client certificate during TLS negotiation. Provision an individual client identity with its private key for each installation or managed device. Store that identity in Keychain. Clients send their certificate in the TLS handshake and leave the internal `X-Amzn-Mtls-*` headers to the load balancer. No bearer token, API key, or request signature is required by the API. The WAF and application enforce limits independently. [AWS ALB mutual TLS](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/mutual-authentication.html)

The hostname resolves through public AWS DNS and uses the service’s private server CA. Provision that CA on the managed device. Devices can connect from any IPv4 source address. Validate the server certificate and hostname and keep ATS enabled. With a manually installed root, enable full trust in iOS Certificate Trust Settings. Managed enrollment can provision the root and trust settings. [Apple root certificate trust](https://support.apple.com/en-us/102390)

Use a dedicated `URLSession` for the API and supply the provisioned identity for the client-certificate challenge. Leave server trust to the platform with the managed CA already installed. Supply intermediate certificates if required by your certificate provisioning flow. [Apple URLSession authentication challenge](https://developer.apple.com/documentation/foundation/urlsessiondelegate/urlsession(_:didreceive:completionhandler:)) · [Apple client-certificate credential](https://developer.apple.com/documentation/foundation/urlcredential/init(identity:certificates:persistence:))

```swift
import Foundation
import Security

final class TokyoAPITLS: NSObject, URLSessionTaskDelegate {
    private let host: String
    private let identity: SecIdentity

    init(host: String, identity: SecIdentity) {
        self.host = host
        self.identity = identity
    }

    func urlSession(
        _ session: URLSession,
        didReceive challenge: URLAuthenticationChallenge,
        completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void
    ) {
        let space = challenge.protectionSpace
        guard space.authenticationMethod == NSURLAuthenticationMethodClientCertificate else {
            completionHandler(.performDefaultHandling, nil)
            return
        }
        guard space.host.caseInsensitiveCompare(host) == .orderedSame,
              challenge.previousFailureCount == 0 else {
            completionHandler(.cancelAuthenticationChallenge, nil)
            return
        }
        completionHandler(.useCredential,
                          URLCredential(identity: identity, certificates: nil, persistence: .forSession))
    }

    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }
}

let apiHost = "tokyo-r-edge-b2tcobqhljfo-2137223389.ap-northeast-1.elb.amazonaws.com"
let session = URLSession(configuration: .ephemeral,
                         delegate: TokyoAPITLS(host: apiHost, identity: enrolledIdentity),
                         delegateQueue: nil)
```

Here `enrolledIdentity` is a `SecIdentity` retrieved using the app's enrollment process. Build request URLs with `URLComponents` and `URLQueryItem`. After setting
`queryItems`, encode any remaining literal `+` in `percentEncodedQuery` as
`%2B`; the server interprets an unescaped plus as a space. In curl, use
`--get --data-urlencode 'q=A+B'` to encode a query value. Use this dedicated
foreground session so redirect responses surface without forwarding location
queries or telemetry. [Apple URL query items](https://developer.apple.com/documentation/foundation/nsurlcomponents/queryitems) Use the API hostname directly for SNI and certificate verification.

```sh
curl --fail-with-body --cacert "$SERVER_CA" --cert "$CLIENT_CERT" --key "$CLIENT_KEY" \
  'https://tokyo-r-edge-b2tcobqhljfo-2137223389.ap-northeast-1.elb.amazonaws.com/v1/snapshots'
```

## Request and response behavior

Read operations use `GET` with query parameters and an empty body. The walking loop job endpoint uses `POST` and `DELETE` with query parameters and an empty body. The optional telemetry endpoint uses `POST` with a JSON body. The request target permits at most 768 encoded bytes. Timestamps in requests are UTC in compact `YYYYMMDDTHHMMSSZ` format and aligned to `:00` or `:30`. Convert to local time only for display. Substitute a currently listed slot for the example timestamps when trying the requests. Responses are private. For transient GET failures, honor `Retry-After` when present, then use exponential backoff with jitter. Telemetry has its own retry rules. Cancel requests for off-screen tiles and coalesce repeated viewport or sample requests.

The same hostname and mTLS identity apply to every route. AWS WAF applies two independent 60-second rate limits per source IP. The asset limit covers `/v1/osm/{tiles,tile}`, `/v1/plateau/{tiles,mesh,buildings}`, and `/v1/lighting/{slots,tiles,mesh,texture}`. Its default threshold is approximately 480 requests, or 4,800 for approved shared IPv4 egress. The threshold for other requests, including walking routes, loop jobs and place search, is 100 requests, or 1,200 for approved shared IPv4 egress. [AWS WAF rate-based rule behavior](https://docs.aws.amazon.com/waf/latest/developerguide/waf-rule-statement-type-rate-based-caveats.html)

The ALB invokes Lambda for `GET /v1/grid`, `GET /v1/osm/tiles`, `GET /v1/plateau/tiles`, `GET /v1/snapshots`, `GET /v1/snapshot`, `GET /v1/plateau/buildings`, and `GET /v1/plateau/mesh` with explicit `lod=overview`. The serving instance publishes catalogs and bounded PLATEAU assets to private S3. The ALB also sends place search through Lambda to Amazon Location Service. Full meshes and the remaining endpoints are routed to the EC2 application. The exact telemetry POST uses a separate admission budget on EC2.

For EC2 requests in the asset group, each certificate refills at 32 asset credits per second up to 128, and the shared asset bucket defaults to 128 credits per second up to 512. Lighting catalogs use one credit. Full PLATEAU meshes, lighting meshes, and lighting textures each use eight. OSM vector tiles use four.

For the other EC2 GETs and route jobs, each certificate refills at 2 credits per second up to 120, and the production shared bucket refills at 90 credits per second up to 1,800. Raster requests use one credit per source block touched. Ordinary walking routes and walking exploration each use twelve. Environmental walking routes also charge for sampled raster blocks.

The backend returns `{"error":"machine_readable_code"}` for ordinary errors. An EC2 asset budget rejection uses HTTP 429 with `asset_budget_exhausted` and `Retry-After`. Four of the eight production EC2 request workers can serve assets concurrently. A full asset group returns HTTP 503 with `asset_delivery_busy` and `Retry-After: 1`. An asset rate rejection from WAF uses HTTP 429 with `Retry-After: 5`. An edge rejection can arrive during the TLS handshake or as an HTTP response with a different body format. Read the status and content type before decoding.

| Status | Client handling |
| --- | --- |
| `400` | Correct the query, encoding, or unsupported request body. Use each documented parameter once. |
| `403` | Check device identity, egress allowlist, and enrollment configuration. |
| `404` | Look up the current snapshot list or tile catalog when the requested resource is unavailable. Route lookup may report no connected route. |
| `413` | Reduce the request size, raster area or source-block count. |
| `414` | Shorten the URL. Keep search or point batches bounded. |
| `422` | Check coverage, endpoint snapping, and distance constraints when routing. |
| `429` | Pause request generation and retry with backoff. |
| `503` | Treat the service or product as temporarily unavailable. A busy response can have an empty body. |

TLS failures such as an untrusted server certificate or missing client identity may have no HTTP response. The ALB listener exposes the documented `/v1/` routes. The private target uses `/health` for liveness and `/ready` for data readiness.
Use GET with `curl -D - -o /dev/null` to inspect response headers. The edge
routes the documented methods and has no HEAD or CORS preflight route. For a
browser application, serve the viewer and its authorized API bridge on the
same origin. Fetch whole mesh and texture responses.

PLATEAU and baked-lighting USDZ meshes and footprint GeoJSON use HTTP `Content-Encoding: gzip`.
Use `curl --compressed` to decode HTTP content coding, or let URLSession
decode it before passing the bytes to your parser. A decoded USDZ starts with
the ZIP signature `PK`.
Decode a raster `application/zstd` body explicitly, and decode KTX2's
internal Zstandard mip levels in the KTX2 loader. These two formats use
compression within their payloads.


## Coordinate systems

Geographic points use decimal degrees in WGS84. Use longitude then latitude in GeoJSON and coordinate pair strings. For Apple MapKit assign `CLLocationCoordinate2D(latitude: position[1], longitude: position[0])`. Bounding boxes are `west,south,east,north`. OSM tiles are standard Web Mercator XYZ, where `y` increases south. PLATEAU mesh placement and raster queries use the local Tokyo projected plane described below.

The environment raster is 300,000 rows south by 300,000 columns east. Its northwest outer corner is `(x, z) = (-180000, -170000)` metres. The southeast outer corner is `(120000, 130000)` metres. Here `x` increases east and `z` increases south. The projection origin is WGS84 longitude `139.76713°`, latitude `35.68124°`. It is a local scale-adjusted spherical Mercator projection. Use double precision when projecting coordinates, particularly near cell boundaries.

```text
a = 6378137 m
R = a × cos(φ₀)
x = R × (λ − λ₀)
z = R × (asinh(tan φ₀) − asinh(tan φ))
col = floor(x + 180000)
row = floor(z + 170000)
```

Use radians for `λ` and `φ`. Valid cell indices are `0...299999`. The south and east outer boundaries are exclusive. The center of cell `(row, col)` maps back to WGS84 as follows.

```text
x = -180000 + col + 0.5
z = -170000 + row + 0.5
λ = λ₀ + x / R
φ = atan(sinh(asinh(tan φ₀) − z / R))
```

The projection origin lands in `row=170000,col=180000` under the floor rule. The raster north–south axis matches MVT tile orientation, but the numerical metre offsets and indices are specific to the Tokyo projection. Convert through WGS84 when moving between tile coordinates and the raster.

## Environmental snapshots

### `GET /v1/grid`

Return the machine-readable raster contract without loading a snapshot. It includes the local CRS, projection origin and radii, northwest corner, cell size and registration, WGS84 bounds, slot cadence, and typed layer descriptions. The geographic CRS is `OGC:CRS84` with longitude-first axis order. The following subset shows the fields used for alignment. The complete response includes `layers` with the serialization and meaning for each product.

```json
{
  "crs": "tokyo-local-mercator-v1",
  "geographic_crs": "OGC:CRS84",
  "geographic_axis_order": ["longitude", "latitude"],
  "projection": "scaled_spherical_mercator",
  "projection_origin_wgs84": [139.76713, 35.68124],
  "earth_radius_m": 6378137,
  "projected_radius_m": 5180798.352712563,
  "local_axes": ["east", "south"],
  "origin_m": [-180000, -170000],
  "cell_m": 1,
  "raster_shape": [300000, 300000],
  "cell_registration": "center",
  "bounds_wgs84": [137.7764637724764, 34.5049246385238, 141.09424081834908, 37.19367810656378],
  "slot_interval_s": 1800
}
```

### `GET /v1/snapshots`

List completed slots in descending UTC order. Production Lambda serves a contiguous 48-slot window with one slot per half-hour. During calculation, transfer, or recovery of a missing slot, the most recent listed timestamp can lag the device clock. Lambda returns `503 snapshot_catalog_unavailable` if no complete window is published or its latest slot is more than two half-hour intervals behind the current UTC half-hour boundary. The EC2 fallback can return a shorter list during initial provisioning if the Lambda route has been rolled back. Read the list before loading a time range and use the same listed slot for every layer in a comparison.

For up to 45 seconds after the serving host activates a new window, an explicitly requested slot just outside that window can still be read through `/v1/region`, `/v1/samples`, or the environmental walking profiles while its files remain on disk. The advertised list retains the normal 48-slot limit.

A response has the following shape. The example shows two timestamps for brevity.

```json
{
  "format": "tokyo-regional-1m-zstd256-v1",
  "cell_m": 1,
  "origin_m": [-180000, -170000],
  "raster_shape": [300000, 300000],
  "crs": "tokyo-local-mercator-v1",
  "slot_interval_s": 1800,
  "layers": {
    "uv": {"dtype": "|u1", "bytes_per_cell": 1, "units": "%", "nodata": 255},
    "wind": {"dtype": "<i2", "bytes_per_cell": 2, "units": "mm/s", "nodata": -32768},
    "solar": {"dtype": "<i2", "bytes_per_cell": 2, "units": "W/m²", "nodata": -32768}
  },
  "slots_utc": ["20261128T143000Z", "20261128T140000Z"]
}
```

### `GET /v1/snapshot?slot=YYYYMMDDTHHMMSSZ`

Return provenance for one completed slot. The response includes `slot_utc`, ISO 8601 `timestamp_utc`, `source`, `satellite_cloud` and `wind_model`. A true `satellite_cloud` means a satellite cloud input was available, false indicates the fallback when the flag is recorded, and null marks older records with absent provenance. Read `wind_model.method` for the model family and tolerate additional keys introduced by the computation worker. Urban and background metadata can coexist under the same slot. A missing or expired slot returns `404 snapshot_unavailable`.

### `GET /v1/samples`

Return all three layers at 1–16 WGS84 points. Specify `points` as semicolon-separated `lon,lat` pairs. The API accepts literal or percent-encoded separators. Pass the plain value to `URLQueryItem` so it handles URL encoding. Omit `slot` for the latest complete snapshot. Supply it for consistent display across batches and layers. Points must all fall inside the raster. To stay within the request-target limit, use dot-decimal coordinates with roughly six places for metre-scale display. Ordinary dot-decimal values without a leading plus sign also work with search and walking, which permit up to ten fractional digits and reject exponent notation.

```http
GET /v1/samples?points=139.758670%2C35.674710%3B139.756240%2C35.676600&slot=20261129T003000Z
```

Samples retain request order and each point resolves to the cell that contains it. The response includes the input `coordinate`, actual `cell_center_wgs84`, `row`, `col`, the modeled open-sky solar elevation `sun_elevation_deg`, and all three values. Only the three layer fields are nullable. These field names carry the units so the sample object can be consumed directly by a mobile display. This response was verified for the two points above. It contains valid zero direct solar values in a daylight slot.

```json
{
  "slot_utc": "20261129T003000Z",
  "cell_m": 1,
  "samples": [
    {
      "coordinate": [139.75867, 35.67471],
      "cell_center_wgs84": [139.75867519816146, 35.674713472568726],
      "row": 170726,
      "col": 179235,
      "sun_elevation_deg": 26.422,
      "uv_percent": 14,
      "direct_solar_w_m2": 0,
      "vertical_wind_mm_s": 66
    },
    {
      "coordinate": [139.75624, 35.6766],
      "cell_center_wgs84": [139.75624216166113, 35.67660006665862],
      "row": 170516,
      "col": 179015,
      "sun_elevation_deg": 26.42,
      "uv_percent": 17,
      "direct_solar_w_m2": 0,
      "vertical_wind_mm_s": 12
    }
  ]
}
```

Use JSON null as missing and show valid zero values separately. Coordinates in the same source block share work. A full 16-point batch spread over 16 blocks uses 48 application credits across three layers.

### `GET /v1/region`

Read a rectangular raster in one layer. Specify the slot, layer, dimensions and starting cell. Width counts columns, height counts rows, and both include the starting cell. This example is a 256 m square near central Tokyo.

```http
GET /v1/region?slot=20261128T143000Z&layer=solar&row=169744&col=179744&height=256&width=256
```

For a geographic-centered read, use both `lat` and `lon` in place of `row` and `col`. The server places the point's containing cell at offset `(floor(height / 2), floor(width / 2))` and returns the actual northwest indices in the response headers. An out-of-bounds rectangle produces `400 invalid_region`.

```http
GET /v1/region?slot=20261128T143000Z&layer=solar&lat=35.68124&lon=139.76713&height=256&width=256
```

The layer is `uv`, `solar` or `wind`. The requested rectangle must fit inside the raster. Each axis permits up to 1,024 cells, the response permits up to 2 MiB after decompression, and source reads may touch up to 24 blocks of 256 × 256 cells. Blocks restart at each 10,000-cell storage-tile boundary and can be shorter at an edge. A misaligned or tile-crossing rectangle can touch more blocks than an aligned window of the same size. Use smaller windows when the API returns `413 region_too_large`.

The response body is a single Zstandard frame with a checksum and `Content-Type: application/zstd`. Decompress it in the app as a payload. The result has no header, padding, or storage-block index. Raster elements are contiguous rows from north to south, with each row from west to east. Read these response headers case-insensitively.

| Header | Meaning |
| --- | --- |
| `X-Raster-Slot`, `X-Raster-Layer` | The resulting UTC slot and layer. |
| `X-Raster-Row`, `X-Raster-Col` | Zero-based northwest cell of the returned window. |
| `X-Raster-Height`, `X-Raster-Width` | Output dimensions in cells. |
| `X-Raster-Dtype` | `\|u1` for UV, `<i2` for solar and wind. |
| `X-Raster-Nodata` | The layer's integer missing-data sentinel. |
| `X-Raster-Wind-Model` | Wind provenance when available. The slot-level model can use different spatial resolutions within the domain. |

Use a Zstandard decoder such as `libzstd` bundled for the app's supported architectures. Compute the allowed decoded byte count from the checked headers before decompressing, then require exactly `height × width × bytesPerCell` bytes. Use the confirmed `Content-Type` to distinguish a raster from a JSON error. Swift can read signed little-endian values without relying on buffer alignment.

```swift
func signedCell(_ bytes: Data, index: Int) -> Int16? {
    let low = bytes.startIndex + 2 * index
    let high = low + 1
    let raw = UInt16(bytes[low]) | (UInt16(bytes[high]) << 8)
    let value = Int16(bitPattern: raw)
    return value == .min ? nil : value
}
```

Call this helper only when the total byte count and index have already been checked. For UV, read the single unsigned byte and map `255` to missing. A zero value is valid for all three layers. [Apple Compression algorithms](https://developer.apple.com/documentation/compression/compression_algorithm) · [Zstandard frame format](https://github.com/facebook/zstd/blob/dev/doc/zstd_compression_format.md)

### Layer meanings and coverage

| Layer | What a valid value means | Missing value |
| --- | --- | --- |
| `uv` | A modeled relative percentage of open, clear-sky ultraviolet at the same solar elevation. The urban model includes direct and diffuse UV and one facade reflection. The calculated range is 0–150, with 100 as the clear-sky reference. | `255` |
| `solar` | Direct shortwave irradiance on the horizontal ground surface in W/m². It includes modeled building obstruction and cloud transmission. Zero can occur in shade, at night, or under strong attenuation. | `-32768` |
| `wind` | Modeled vertical velocity 10 m above the modeled ground in mm/s. Positive values rise, negative values descend. Divide by 1,000 to display m/s. | `-32768` |

Absolute UV Index, UV dose, diffuse and total irradiance, surface temperature, air temperature, and horizontal wind are outside this data contract. Retain the distinction between missing data and low exposure. Building interiors and model edges can produce missing values. Building shadow detail is limited by the PLATEAU coverage and geometry vintage. Sun and wind can change between slots, and measurements taken in the field can differ from the model. Detailed wind in PLATEAU is solved on an 8 m grid and sampled onto the 1 m raster. The regional terrain-following solver uses JMA MSM inputs on a 20 km horizontal lattice, with 25 m vertical layers. Older slots can carry earlier JMA diagnostics. [Urban wind model](cfd-wind.md) · [Regional wind model](cfd-regional-wind.md) · [EPA UV Index definition](https://www.epa.gov/sunsafety/learn-about-uv-index)


## Building and street-object meshes

### `GET /v1/plateau/tiles`

Get the PLATEAU mesh catalog and the source/version information for Tokyo's 2022 CityGML v2 LOD1 buildings. Omit `bbox` for the complete inventory or filter with `bbox=west,south,east,north` in WGS84 longitude and latitude. The response includes `dataset`, `source`, `license`, `attribution`, `source_lod`, `mesh_format`, `axis_order`, `unit`, `vertical_reference`, `world_crs`, `world_origin` and `tiles`. An empty `tiles` array means no mesh tile intersects the requested area. When present, `street_object_layer` describes the supplemental Azabudai layer, its source revision, attribution, and vertical reference.

```http
GET /v1/plateau/tiles?bbox=139.755,35.675,139.779,35.690
```

For a 3D viewport, use the WGS84 envelope of the visible area and request the mesh for every returned tile. Update the envelope after moving or zooming the camera. Bbox filtering selects whole tiles that intersect the envelope. The catalog does not clip meshes to the requested bounds.

Each catalog tile has these fields.

| Field | Meaning |
| --- | --- |
| `id` | Eight-digit Japanese mesh code as a string. |
| `bounds` | WGS84 bounding box `[west, south, east, north]`. |
| `origin` | Tile mesh anchor in WGS84 `[longitude, latitude]`. The anchor stays fixed when the tile bounds expand. |
| `origin_world_m` | Tile mesh anchor in the local Tokyo plane `[east, south]` metres. |
| `buildings` | Number of buildings in the full-detail tile. |
| `street_objects` | Optional count of supplemental street-object nodes included in both mesh detail levels. |
| `lods` | `full` and `overview` objects containing `bytes` on the wire, `decoded_bytes`, `etag`, `vertices`, `triangles` and the mesh `path`. The catalog's `etag` is the bare digest. |
| `building_plans` | Optional 2D building asset with `features`, wire `bytes`, `etag` and `path`. |

### `GET /v1/plateau/mesh`

Read one USDZ mesh using the path from the tile catalog. Set `lod=overview`
for the lighter view or `lod=full` for full detail. Omit `lod` for `full`.
Both building detail levels come from PLATEAU LOD1. The overview keeps up to
100 prioritized buildings per tile. The catalog includes `format=usdz` in the
path to distinguish it from previously cached GLB responses. The same endpoint
also returns USDZ when `format` is omitted on the current map generation.

```http
GET /v1/plateau/mesh?tile=53393599&lod=overview&format=usdz
```

Responses use `model/vnd.usdz+zip` with HTTP `Content-Encoding: gzip` and a
representation-specific ETag. URLSession decodes the HTTP gzip stream. Save
the resulting USDZ with the `.usdz` extension when loading from a local URL.
The package contains a binary USDC layer, authored in metres with +X east,
+Y up and +Z south. For a local vertex `(vx, vy, vz)`, use
`x = origin_world_m[0] + vx`, `z = origin_world_m[1] + vz` to align it with
the raster. Use `vy` as relative height above the normalized flat scene
ground. The API returns `404 map_tile_not_found` when a tile, detail level,
or explicitly requested format is unavailable. [Apple USD assets](https://developer.apple.com/documentation/usd/creating-usd-files-for-apple-devices)

#### Source building detail levels

`lod=lod1` is an alias for `full`. Where source geometry is available, the
tile catalog also advertises `lods.lod2`, `lods.lod3`, and `lods.lod4`.
Each entry has a `source_lod`, a `source` key in the top-level
`detail_sources` index, a building count, and a list of `parts`. Load all
advertised part URLs for the level using the same tile anchor. If omitted,
`part` defaults to zero. An unavailable level or part returns
`404 map_tile_not_found`.

These variants contain buildings that have that exact source LOD, so an
LOD4 entry can cover fewer buildings than the standard map tile. The optional
higher-detail source variants are separate building geometry. The street
object layer is included in the standard `full` and `overview` variants.
Both the Tokyo 23 wards 2022 source and the separate Takeshiba sample retain
their own provenance. Source geometry is triangulated for delivery; source
photographic textures are outside this mesh product.

When a tile advertises `street_objects`, its standard scene contains the existing
building nodes and a separate group named `hikagemichi-azabudai` in both LODs.
Render the whole scene to show crossings, stairs, traffic signals, entrances,
station exits, elevators, vertical connections, accessible-toilet markers, and
yellow tactile paving.
Each supplemental USD prim has a `customData.layer` value of `hikagemichi-azabudai`,
along with `kind`, `source_id`, `source` and `confidence`. Some nodes also carry
the source's floor label or the basis for crossing markings and orientation.
These are schematic models at ground-projected positions. Entrance anchors
may be sidewalk viewpoints from the handoff. Model dimensions, heights and
ground alignment are illustrative. The `tactile_guide` nodes follow the
centerline of OSM pedestrian ways tagged for guidance paving. The
`tactile_warning` nodes mark explicit OSM attention or tactile kerb points.
The width and exact offset of blocks within the sidewalk are schematic.

### `GET /v1/plateau/buildings`

Fetch 2D polygons for a catalog tile ID. Use this asset for a flat building overlay and to inspect footprint context without loading meshes.

```http
GET /v1/plateau/buildings?tile=53394611
```

The response is a GeoJSON `FeatureCollection` as `application/geo+json` with HTTP `Content-Encoding: gzip`. Each `Polygon` or `MultiPolygon` has positions in WGS84 longitude–latitude order and the source CityGML building identifier as `Feature.id`. The `geometry_source` property describes the source surface as `lod0FootPrint` or `lod0RoofEdge`. `measured_height_m` is included when the source provides a usable height. Use the same tile catalog and missing-tile handling as for meshes. The polygons and meshes describe source buildings independently of environmental snapshot time.

## Baked lighting textures

Baked lighting shows sun, building shadows and reflected light on the visible building and ground surfaces. The asset includes surface albedo and the simulated illumination in tone-mapped sRGB. Use it as an appearance texture for 3D display. For numerical direct irradiance or relative UV use the corresponding environmental layer. The texture has no radiometric unit or safety classification.

### `GET /v1/lighting/slots`

Returns `slots_utc`, an array of up to 48 available bake timestamps from newest to oldest. The list has a one-minute private cache and may contain nonconsecutive timestamps. A listed environmental slot may have no baked lighting. Production normally bakes one slot per day and keeps the newest complete slot plus one compatible prior slot when available. Start with the lighting list when presenting the baked view.

### `GET /v1/lighting/tiles`

Request baked coverage for a listed UTC snapshot ID. The service uses the exact requested half-hour slot. Use `bbox=west,south,east,north` in WGS84 to limit the catalog to the map viewport. The JSON response contains `slot`, ISO 8601 `time_utc`, `model`, `color`, `mesh_format`, `texcoord`, `texcoord_origin`, `texture_origin`, `material` and `tiles`. Top-level `color` describes the tone-mapped sRGB appearance, using Reinhard tone mapping. An empty `tiles` array means the slot exists and the requested viewport has no published tile. Discover each published tile from this response before asking for a mesh or texture. PRT ground textures are 1024 × 1024 in both formats and continue to use the original atlas UVs. After an existing slot is replaced, revalidate its tile catalog on a texture revision 404. Environmental snapshot coverage and baked-lighting coverage are separate. The map view can use ordinary PLATEAU meshes where a bake is unavailable.

```http
GET /v1/lighting/tiles?slot=YYYYMMDDTHHMMSSZ&bbox=139.755,35.675,139.779,35.690
```

Each intersecting published tile is returned for the selected slot. Request the mesh and texture paths for each visible surface in those tiles. A viewport that spans several tiles can load them progressively while keeping the slot and atlas fixed for each pair.

| Tile field | Meaning |
| --- | --- |
| `tile`, `atlas` | Eight-digit PLATEAU tile ID and 64-digit lowercase hexadecimal atlas revision. |
| `bounds`, `origin_world_m`, `world_crs`, `axes` | WGS84 `[west, south, east, north]` bounds, mesh placement origin in local metres, local CRS, and east/up/south vertex axes. |
| `source_lod`, `mesh_detail`, `texcoord` | PLATEAU source detail, baked mesh variant and USD texture coordinate primvar `st`. |
| `method`, `samples_per_texel`, `maximum_diffuse_bounces`, `context_m`, `weather` | Bake settings, surrounding mesh search margin and weather input provenance. The method is `precomputed-radiance-transfer` for newly published PRT slots or `diffuse-path-tracing` for earlier slots. For PRT, the sample and bounce settings describe the cached indirect-light calculation. |
| `prt` | Optional PRT details. The UTC anchor date and hours describe the interpolated sun transfer. `ground_direct_samples`, `building_direct_samples`, `ground_indirect_edge`, and `indirect_denoised` describe the two direct-light paths and the filtered indirect layer. |
| `surfaces.building`, `surfaces.ground` | Each has the original bake `width`, `height`, WGS84 `bounds`, `valid_texels`, `mesh` and `textures`. Mesh entries have a relative `path`, wire `bytes`, and an `etag` digest without quotes. Texture entries are keyed by `ktx2` or `png` and add the delivered `width`, `height`, `compression` and `mip_levels`. |

The `weather.source` is `himawari`, `jma-msm-cloud-cover`, or `clear-sky`, according to the inputs used for that tile. For satellite weather, `weather.observed` is the cloud observation time. The number of bounces is a maximum for a ray path. A texture that would exceed 4 MiB is area-averaged in linear light across the complete atlas until its encoding fits. This can give PNG and KTX2 different dimensions. GPU allocation uses each texture's delivered dimensions. If an older catalog omits them, use the dimensions in the file header. The mesh and its normalized UVs remain aligned across formats. Ground tiles meet along Japan's basic grid square boundaries, spaced at 30 arcseconds of latitude and 45 arcseconds of longitude. [Statistics Bureau grid square demarcation](https://www.stat.go.jp/english/data/mesh/05.html)

### `GET /v1/lighting/mesh`

Load the USDZ path advertised for the tile and surface. `atlas` selects the
same layout revision as the existing texture. Use `surface=building` for walls
and roofs or `surface=ground` for the ground mesh. The response uses
`model/vnd.usdz+zip` with HTTP gzip content encoding and returns the atlas hash
in `X-Lighting-Atlas`. Use the advertised `format=usdz` URL to distinguish it
from any cached GLB response. Cache the USDZ by tile, surface, and atlas.
The mesh `bytes` and `etag` are optional catalog hints. The response always
includes an ETag.

```http
GET /v1/lighting/mesh?tile=53394611&surface=building&atlas=ATLAS_REVISION&format=usdz
```

The USDZ contains the geometry and the `st` texture coordinate on each vertex.
Apply the matching PNG or KTX2 from the same tile, surface, and slot using an
unlit material. The image bytes and their top-left row order are unchanged.
USD stores `st` bottom-left, so the mesh carries the converted vertical
coordinate `t = 1 - v`. Load the texture with your renderer's normal USD
conventions and apply no extra vertical flip. For each mesh vertex
`(x,y,z)`, add the tile's `origin_world_m` to `(x,z)` for placement in the
Tokyo projected plane. [OpenUSD texture-coordinate orientation](https://openusd.org/release/spec_usdpreviewsurface.html) · [RealityKit material](https://developer.apple.com/documentation/realitykit/material)

### `GET /v1/lighting/texture`

Use the texture URL advertised for this tile and surface at the chosen slot. `format=ktx2` is the default and returns `image/ktx2` with up to three mip levels of block-compressed ASTC 6 × 6 sRGB with Zstandard supercompression within KTX2. `format=png` returns a base-level sRGB PNG as `image/png`. The response's `X-Lighting-Atlas` header carries the atlas revision. Match it against the catalog on HTTP 200 before binding the texture to the mesh. For a manual HTTP 304, reuse the bytes and atlas identity you already verified. Use the slot along with the tile, surface and format in the private cache key.

```http
GET /v1/lighting/texture?slot=YYYYMMDDTHHMMSSZ&tile=53394611&surface=building&format=ktx2&revision=TEXTURE_REVISION
```

On Metal devices supporting `MTLPixelFormat.astc_6x6_srgb`, load the KTX2 container with a decoder that supports KTX2 Zstandard supercompression. Inflate each selected mip level from the container, then upload the ASTC blocks in that Metal pixel format. Each block occupies 16 bytes. For a mip level, compute `rowBytes = ceil(mipWidth / 6) × 16` and require the inflated byte count to equal `rowBytes × ceil(mipHeight / 6)`. Check the KTX2 level size against this bound before allocating. Upload the full mip with its edge blocks to a CPU-writable texture, then blit if the renderer needs private storage. For the PNG path, load the fetched image bytes through `MTKTextureLoader` with `.SRGB: true` and `.origin: MTKTextureLoader.Origin.topLeft`. [KTX 2.0 specification](https://registry.khronos.org/KTX/specs/2.0/ktxspec.v2.html) · [Apple Metal ASTC pixel format](https://developer.apple.com/documentation/metal/mtlpixelformat/astc_6x6_srgb) · [Apple MetalKit texture loading](https://developer.apple.com/documentation/metalkit/mtktextureloader) · [Apple Metal mip upload](https://developer.apple.com/documentation/metal/mtltexture/replace(region:mipmaplevel:withbytes:bytesperrow:))

Absent exact slots return `404 lighting_slot_not_found`. Absent tiles, surface assets, or atlas revisions return `404 lighting_tile_not_found`. A texture revision that has been replaced returns `404 lighting_texture_revision_not_found`. Invalid query values return `400` with `invalid_lighting_slot`, `invalid_lighting_surface`, `invalid_lighting_atlas`, `invalid_lighting_format`, or `invalid_lighting_revision` as applicable. A temporarily unavailable bake dataset returns `503 lighting_data_unavailable`. Tile catalogs can be refreshed after five minutes. Meshes and revision-pinned texture URLs are privately cacheable for one year and one day respectively, with an immutable directive. Texture URLs without `revision` use a five-minute private cache. The texture revision and HTTP `ETag` bind the encoded bytes to the atlas revision. Send the HTTP `ETag` verbatim as `If-None-Match`. When building a conditional
request from the bare catalog digest, wrap it in double quotes. Treat texture
revisions as opaque validation tokens. A conditional request still consumes
the endpoint's credits, so reuse fresh cache entries and limit simultaneous
mesh and texture requests to visible tiles.

The workspace WebGPU viewer applies a display curve that lifts the dark baked
appearance and softens the brightest sunlit surfaces. It leaves the texture
payload and environmental raster values intact. For ASTC on WebGPU both base
dimensions must align with the compression block. The workspace viewer uses
PNG for the current 1024 × 1024 ground textures because 1024 is not divisible
by 6. [WebGPU texture validation](https://www.w3.org/TR/webgpu/#dom-gpudevice-createtexture)

Load only visible tiles and switch a tile to the new slot after its matching mesh and textures are ready. Keep the supplied bake time visible if the app preserves an older texture while waiting for a newly selected slot.

## OpenStreetMap vector tiles

### `GET /v1/osm/tiles`

Read the Geofabrik Kantō Shortbread 1.0 vector tile catalog. The response has `dataset`, `attribution`, `license`, `source`, `source_updated_utc`, `format: "mvt"`, `scheme: "xyz"`, `schema`, WGS84 `bounds`, `minzoom`, `maxzoom`, `vector_layers` and `tile_template`. Resolve the template relative to the configured HTTPS base URL and substitute the XYZ integers. Choose source layers such as `streets`, `buildings` and `water_polygons` from `vector_layers` and apply your own visual styles. The current package provides zooms 0–14. Read the advertised zoom range when loading future data releases. An extract's bounds describe its envelope, where data completeness varies. Vector tiles, place search, and the route graph are independently versioned. [Shortbread 1.0 layer schema](https://shortbread-tiles.org/schema/1.0/) · [Geofabrik Kantō extract](https://download.geofabrik.de/asia/japan/kanto.html)

### `GET /v1/osm/tile`

Fetch one XYZ tile as a Mapbox Vector Tile protobuf. It contains vector geometry and feature properties for the layers advertised by the catalog.

```http
GET /v1/osm/tile?z=14&x=14552&y=6451
```

The content type is `application/vnd.mapbox-vector-tile`. When `Content-Encoding: gzip` is present, follow your HTTP library's content-decoding behavior before decoding the protobuf. Feed the vectors to a renderer that supports MVT and pass the same XYZ indices to its geometry transform. Empty tiles use `204 No Content`. A zoom or tile index outside the defined range returns `400 invalid_tile`. The asset endpoints can return `503 map_data_unavailable` while the data is unavailable. [Mapbox Vector Tile specification](https://github.com/mapbox/vector-tile-spec)

Catalogs and assets can be cached privately according to their response headers. Preserve each `ETag` and use `If-None-Match` for conditional refreshes. A `304` uses the existing cached representation. When an asset renderer cannot attach the app's client certificate, fetch the authenticated tile or mesh through the app's API session and give the decoded asset to the renderer.

## Cooling spots

### `GET /v1/cooling-spots?area=azabudai`

Returns the curated pilot catalog of places to cool off near Azabudai Hills.
Use the existing mTLS connection. The request costs one credit and requires
`area=azabudai`. Unknown or repeated parameters return
`400 invalid_cooling_spots_query`. A missing or unsupported area returns
`400 invalid_cooling_spots_area`.

The response is an `application/geo+json` FeatureCollection with `area`,
`verified_on` (date the sources were reviewed), and `sources` (name and URL).
Each feature has a stable string `id` and a WGS84 Point in longitude, latitude order.

| Feature property | Meaning |
| --- | --- |
| `name`, `address` | Japanese display name and street address. |
| `categories` | An array containing `cooling_shelter` for a designated cooling shelter and `tokyo_cool_share` for a registered TOKYO Cool Share Spot. A feature can carry both. |
| `indoor_location` | The floor and space listed for the facility. |
| `position_type` | `building` is a building-level map marker. `entrance` is reserved for a verified public entrance. |
| `guide_url`, `facility_url` | Official guidance on access and opening conditions, and the facility's information page. |

A building may contain separate features at identical coordinates. Show each
facility's indoor location. Use the links for seasonal and daily opening
information. The catalog provides no live availability. It is a reviewed
subset, with five facilities in the initial release. It is updated independently
of the half-hour environmental snapshots. The response is privately cacheable
for five minutes and supports `If-None-Match` with HTTP 304.

The initial catalog is maintained in `scripts/ec2_cooling_spots.py`. Use the
listed public guides to review designations, indoor locations and access before
updating a feature. Preserve feature IDs when correcting a location. The
municipal facility pages provide the Iikura and Azabu office coordinates.
The Azabudai Hills markers use points inside the OpenStreetMap footprints for
[Mori JP Tower](https://www.openstreetmap.org/way/1158739441) and
[Garden Plaza C](https://www.openstreetmap.org/way/1228833714), matched to the
operator's access and floor maps. Show the source credits, including
[© OpenStreetMap contributors](https://www.openstreetmap.org/copyright).

## Place search

### `GET /v1/places/search`

Search places and addresses in Japan with Amazon Location Service Places V2.
Supply a UTF-8 `q` of 2–80 characters after trimming. The optional `limit` is
1–20 (default 8). Supply `lat` and `lon` together in WGS84 to bias named
results. The default bias is Tokyo Station. Search uses the provider's spelling
tolerance and normalizes full-width characters and common variants of 京.
Common station aliases within 500 m are consolidated when their normalized
names match. The provider's first result represents the station.

```http
GET /v1/places/search?q=%E6%9D%B1%E4%BA%AC%E9%A7%85&limit=8&lat=35.68124&lon=139.76713
```

A category query such as `カフェ` searches within 2 km of the caller's point
or the default bias. A phrase such as `丸の内でカフェ` resolves Marunouchi
first and searches within 2 km of that point. Supported category terms are
`カフェ`, `喫茶店`, `coffee shop`, `cafe`, and `コンビニ`. Nearby results
are filtered by the primary provider category and sorted by straight-line distance from `search_center`, returned as
`[longitude, latitude]`. An unresolved area returns `404 search_area_not_found`.
Address patterns such as `千代田区丸の内1-9-1` are sent to the Geocode operation.

HTTP 200 returns an `application/geo+json` FeatureCollection. Each point has
`name`, `category`, `place_id`, `place_type`, `address`, and provider
`categories`. `distance_m` is present when there is an explicit location or
nearby search center. The feature ID is `amazon-location/<place_id>`; place IDs
are opaque and scoped to this provider. Use the point geometry for navigation
handoff and display the returned source attribution. Coordinates can represent
the facility or address rather than its pedestrian entrance. Responses use
`Cache-Control: private, no-store` and are for single use. A provider failure
returns `503 place_search_unavailable` with `Retry-After: 1`. During explicit
operator rollback, the endpoint serves its previous OSM-based name search
with OSM feature IDs and attribution. [Amazon Location Places V2](https://docs.aws.amazon.com/location/latest/developerguide/places.html) · [Data attribution](https://docs.aws.amazon.com/location/latest/developerguide/data-attribution.html)

## Walking routes

### `GET /v1/routes/walking`

Request a mapped walking route between two WGS84 coordinates. Provide `from_lat`, `from_lon`, `to_lat` and `to_lon`. Omit `slot` for the default or explicit `profile=walking`. The server returns `400 invalid_walking_profile` if that profile includes a slot. The API uses the offline OSM walking graph and shortest mapped distance for the closest eligible segments, up to 150 m from each end. If this pair is disconnected, the server may use other nearby segments. On short routes the alternative radius per end is limited to the greater of 5 m, 35% of straight-line separation, or the distance to the closest segment, up to 150 m. Straight-line separation is limited to 12 km, with a 25 km path-length cap and a bounded search. Use closer waypoints to divide longer requests.

```http
GET /v1/routes/walking?from_lat=35.68117&from_lon=139.76530&to_lat=35.67655&to_lon=139.75947
```

A successful `application/geo+json` response is a GeoJSON `FeatureCollection` with `profile: "walking"`, `source`, and `attribution`. Its single `LineString` contains snapped route vertices in travel order from start to end, using longitude then latitude. The feature has these properties.

| Property | Meaning |
| --- | --- |
| `distance_m` | Estimated along-graph route length in metres. |
| `estimated_duration_s` | Moving time estimate at 1.3 m/s, in seconds. Crossings, stops and personal pace can change actual time. |
| `start_snap_m`, `end_snap_m` | Distance from each requested position to the snapped route endpoint. |

Show the snap offsets when they affect the handoff to the route. Connectors from the requested coordinates to the graph are outside route distance and geometry. `404 walking_route_not_found` means no connected path was found within limits. `422 outside_osm_coverage`, `no_walkable_segment`, `route_span_too_large` and `route_search_limit` identify cases where the coordinates or search bounds need adjustment. `503 osm_data_unavailable` applies if the offline dataset is unavailable. Each API host runs at most two ordinary walking searches and queues up to three more for 220 ms. Retry `503 walking_route_busy` after the response's indicated delay.

#### Environmental route profiles

Add `profile=shade` to prefer lower modeled direct solar exposure during daylight, or `profile=shade_wind` to also prefer lower absolute vertical air speed. Both use the same walking graph and snapped endpoints as the default `profile=walking`. Supply `slot` from `GET /v1/snapshots` or omit it for the latest activated local frame. The same slot applies to the entire comparison. The environmental profiles support 1.5 km straight-line separation. Divide longer trips with waypoints.

```http
GET /v1/routes/walking?from_lat=35.68117&from_lon=139.76530&to_lat=35.67655&to_lon=139.75947&profile=shade&slot=20261128T030000Z
```

The planner compares the shortest mapped route with up to three alternatives. Each alternative can add up to 35% plus 15 m to that shortest route. The path search has a time and node budget. Each API host admits one environmental route at a time, through a separate admission slot from ordinary walking routes. Retry a busy response after the indicated delay. An alternative with less exposure can win when the saving outweighs its added distance. The planner samples the 1 m raster at intervals up to 8 m along each candidate, merges identical cells, and reads at most 24 source blocks per layer. The request costs 12 walking credits plus one per source block per layer read. For each active objective, the shortest route and every compared alternative need at least 80% valid samples. The scoring formula uses distance multiplied by one plus 1.4 times the average solar penalty and 0.35 times the average wind penalty. A per-point solar penalty is direct solar divided by 1,000 W/m², capped at one. The wind penalty uses absolute vertical wind divided by 500 mm/s, capped at one. A missing cell adds the maximum penalty for that objective. The shortest route remains available when meaningful comparisons cannot be made. Use invalid-profile and slot errors `400 invalid_walking_profile`, `400 invalid_snapshot`, and `404 snapshot_unavailable` as documented above.

The response echoes the requested `profile` and includes `features[0].properties.environment` for the two environmental profiles.

| Field | Meaning |
| --- | --- |
| `slot_utc`, `daylight`, `sun_elevation_deg` | Selected frame and modeled solar elevation near the midpoint of the requested endpoints. At night, solar is ineligible as an objective and relative UV and low-direct-sun share are null. |
| `sampling_model`, `sample_spacing_m`, `wind_height_agl_m` | Ground-projected sampling, maximum sample spacing, and modeled wind height of 10 m above ground. |
| `shortest_distance_m`, `selected_alternative` | Baseline along-graph distance and whether a different path won. |
| `candidate_count_evaluated`, `candidate_search_limited` | Number of routes sampled, including the baseline and candidates disqualified for insufficient coverage, and whether generation or sampling reached a bound. |
| `objectives_compared`, `selection_state` | Active objectives `solar` and/or `wind`, and whether they could be compared. Read these fields to determine whether both objectives, one objective, or neither were used. States are `compared`, `no_daylight`, `insufficient_data`, `no_comparable_alternative`, and `sample_budget_exceeded`. |
| `metrics`, `shortest_metrics` | Sample count, per-layer `coverage_fraction`, mean direct solar in W/m², mean relative UV in percent, signed and absolute mean vertical wind in mm/s, and fraction of valid daylight samples at or below 50 W/m². Means use valid observations only. `metrics` can be null when the baseline exceeds the sampling budget. `shortest_metrics` appears only after a comparison. |

These metrics describe the mapped line projected onto the modeled surface. Graph vertices do not include elevation or sidewalk level, so a bridge, tunnel, indoor path or elevated walk can differ materially from the raster at its longitude and latitude. Missing cells remain missing in the descriptive statistics. Low direct sunlight can come from buildings or clouds. It does not measure absolute UV dose, pavement temperature, horizontal wind, or personal comfort. [GeoJSON coordinate order](https://www.rfc-editor.org/rfc/rfc7946.html)

### `GET /v1/routes/walking/explore`

Generate a walk from a single WGS84 origin. One-way exploration lists nearby
landmarks whose actual walking route fits the target distance. Amazon Bedrock
ranks the verified names when inference is enabled and at least two candidates
are available. If inference is unavailable, the closest verified candidate by
walking distance to the target is first. When the shortlist is empty, the API
selects a reachable destination on the mapped network. Loop exploration returns to the
snapped start and uses each mapped walking segment at most once in either
direction. An origin in the middle of a segment splits it into two disjoint
stretches.

| Query field | Meaning |
| --- | --- |
| `from_lat`, `from_lon` | Required WGS84 starting coordinate in dot-decimal degrees. |
| `distance_m` | Required target along-graph distance in whole metres, from 100 to 5000. |
| `mode` | `one_way` (default) or `loop`. |
| `seed` | Optional unsigned decimal integer from 0 to 4294967295. Omit it for a fresh seed for loop or network fallback. |

```http
GET /v1/routes/walking/explore?from_lat=35.68117&from_lon=139.76530&distance_m=1200&mode=loop&seed=42
```

The response is a GeoJSON `FeatureCollection` with `profile: "walking"`, the
selected `mode`, the `seed` used, `source`, and `attribution`. Its single
`LineString` uses longitude then latitude in travel order. The first coordinate
is the snapped start. For `one_way`, the last coordinate is the selected
destination. For `loop` the first and last coordinates are identical. Record the
returned seed to repeat the loop or network fallback against the same walking
graph, subject to the search budget.

For `one_way`, `landmarks` contains up to six verified candidates in their
rank order. The returned line goes to the first landmark's snapped path
endpoint. Each candidate has `id` (OSM identity), `name`, `category`,
`coordinate` (the public map point as longitude then latitude), `distance_m`,
and `distance_delta_m` (absolute error against the requested distance). The
top-level `destination_selection` is `bedrock`, `landmark_fallback`, or
`network_fallback`. An empty shortlist accompanies the network fallback.
When enabled, the US Bedrock inference profile receives public landmark names,
categories, ordinal candidate IDs, and rounded distance errors. Origin and
destination coordinates, route geometry, and client identifiers stay on the API
host. Bedrock returns an ordering of existing candidates.

The feature properties are `distance_m` (actual along-graph distance),
`target_distance_m`, `estimated_duration_s` (at 1.3 m/s), and `start_snap_m` and
`end_snap_m` (offsets from requested positions). The destination in one-way mode
is already on the graph in network fallback, so `end_snap_m` is zero there.
For a landmark it measures the distance from the public map point to the
endpoint of the returned line. For a loop it equals the start offset. The distance excludes connectors between the requested origin and the
graph. An accepted route can differ from the target by up to the greater of 25 m
or 15% of the target. Use `distance_m` for display.

A graph that ends in a dead end or offers only a shared approach to a circuit can
make a nonrepeating loop impossible. `404 walking_route_not_found` means the
bounded search found no eligible route. Use a different starting point, mode, or
distance. The endpoint shares ordinary walking admission and the 12-credit
charge. Each API host admits one exploration request at a time, including an
exploration waiting for a shared walking slot. Successful responses are
`application/geo+json` and `private, no-store`.

| Error | Meaning |
| --- | --- |
| `400 invalid_query`, `invalid_coordinate`, `invalid_explore_distance`, `invalid_explore_mode`, `invalid_explore_seed` | Correct the query, coordinate, target distance, mode, or seed. |
| `422 outside_osm_coverage`, `no_walkable_segment` | Select a starting point within the mapped area and near a walkable segment. |
| `422 route_search_limit` | The search exceeded its work budget. Try a shorter target or a different seed. |
| `503 walking_route_busy`, `osm_data_unavailable` | Reuse a supplied seed to retry after the indicated delay. |

### Walking loop jobs

For interactive loop requests, use the background job endpoint. This uses the same directed walking graph and loop rules as `mode=loop` above. Finding a loop requires finding both outbound and return paths without reusing a segment. The synchronous endpoint retains its shorter search deadline. A dedicated loop worker can spend up to eight seconds on the search with higher node and probe caps. It keeps the target distance and loop shape unchanged. A search can still end with `422 route_search_limit` or `404 walking_route_not_found`.

```http
POST /v1/routes/walking/explore/jobs?from_lat=35.6626&from_lon=139.7414&distance_m=1200&mode=loop&request_id=4477c94a-f7d4-4ca9-b205-27dc6b9f0322
GET /v1/routes/walking/explore/jobs?id=4477c94a-f7d4-4ca9-b205-27dc6b9f0322
DELETE /v1/routes/walking/explore/jobs?id=4477c94a-f7d4-4ca9-b205-27dc6b9f0322
```

Submit with the existing `from_lat`, `from_lon`, and `distance_m` fields. Optional `mode` must be `loop` and `seed` has the same meaning as in the synchronous endpoint. Generate a fresh UUID as `request_id` for each walk. Reuse that UUID with the same parameters after an interrupted submission. The UUID becomes the job ID and is returned in lowercase. All three requests use the same mTLS client certificate. IDs and job results are scoped to its leaf certificate.

- A queued or running job returns `202` and `{"id":"…","status":"queued"}` or `{"id":"…","status":"running"}`, with `Location` and `Retry-After: 1`. Poll the returned resource at the indicated pace.
- A completed job returns `200` and the same GeoJSON response as the synchronous loop endpoint. A worker failure returns its HTTP status and a JSON body with `status: "failed"` and `error`. Stop polling a terminal response, including a terminal `503`.
- An unknown, expired, or other certificate's ID returns `404 route_job_not_found`. Reusing an ID with different input returns `409 route_job_request_mismatch`. A client may have one active job at a time (`429 route_job_already_active`), and the host queues at most four pending jobs (`503 route_job_queue_full`). Each new job costs 12 request credits. Polling, cancellation and idempotent replay cost one credit each.
- Send `DELETE` to abandon a job, even if the submit response was lost. The server returns `204`, discards queued work and stops a running search at a bounded search checkpoint. Cancelled polls return `409 route_job_cancelled` with `status: "failed"`.

The serving host keeps job state in process memory for up to five minutes after completion or cancellation, subject to a bounded per-certificate and host history. Restarting the serving process loses outstanding jobs. Start a new job if the user requests another search after an expired or lost job.

## Displaying route conditions

1. Search for a place or choose map coordinates, then fetch the pedestrian route. Use the environmental profile when comparing mapped paths. Render its GeoJSON line on your map and show OSM attribution. Label the result as a modeled route along mapped paths.
2. Pin the latest completed slot, or show the user's chosen historical slot. Sample coordinates along the route at practical intervals for the viewing scale. Densify between vertices along each route segment and keep the sample order. Point batches reduce requests compared with loading complete rasters. Use the full regional raster for a visible-area overlay.
3. Display relative UV and direct sun as separate overlays. For route comparisons, keep all candidates on the same timestamp and show the amount of route with missing data. Low direct irradiance is a useful exposure indicator. If labeling it as shade, explain that the value also responds to cloud attenuation, and distinguish daylight conditions from darkness using the sign of `sun_elevation_deg`.
4. Label the wind overlay as upward or downward air motion at 10 m. Use zero as the center of a diverging scale. This product provides no pedestrian-level wind chill, cooling effect, or apparent temperature.
5. Keep route geometry, observation time, and environmental results separable. Live closures, sidewalk accessibility and surface conditions depend on locally observed data. Provide a visible stale or unavailable state for gaps instead of reassuring the user with a zero.

For light-sensitive users, expose the relative contrast and data quality. Individual sensitivity and absolute exposure require other inputs. For pet walks, use direct solar as an indicator of modeled sun exposure only. Pavement temperature and burn risk also depend on temperature, surface material, recent exposure and local conditions. Describe routes as lower modeled sun exposure where supported, without labeling them safe to walk. [AVMA warm-weather pet safety](https://www.avma.org/resources/pet-owners/petcare/warm-weather-pet-safety)

## Attribution

Keep visible map attribution for OSM tiles, place results and routes. Attribute OSM data as “© OpenStreetMap contributors” and make the ODbL license information accessible. Attribute the PLATEAU 2022 Tokyo 23-ward dataset and identify the mesh as processed from the published source. [OpenStreetMap copyright and license](https://www.openstreetmap.org/copyright) · [PLATEAU source dataset](https://www.geospatial.jp/ckan/dataset/plateau-tokyo23ku-2022) · [PLATEAU terms](https://www.mlit.go.jp/plateau/site-policy/)

The environmental inputs include JMA MSM through Open-Meteo and JMA Himawari observations through the NOAA open data archive. [Open-Meteo data license](https://open-meteo.com/en/license) · [NOAA Himawari open-data catalog](https://registry.opendata.aws/noaa-himawari/)

## Optional location and route-search telemetry

### `POST /v1/telemetry`

Production accepts this best-effort observation after a separate, explicit
analytics opt-in. Use the existing hostname and enrolled client certificate.
Send an uncompressed UTF-8 `application/json` body of 384 bytes or fewer with a
`Content-Length` header. Use the exact URL with an empty query. Send a byte-backed payload, using `URLRequest.httpBody` with `JSONEncoder` or curl with `--data-binary @payload.json` and the JSON content-type header. Avoid streaming bodies, request compression, and `Expect: 100-continue`. Set `consent` to the JSON
boolean `true` on every submission. The client family is one of `ios`, `android`,
`web`, `cli`, or `other`.

Project any location on the device using the [Tokyo grid](#coordinate-systems).
Divide each resulting 1 m index by 2,000 using integer floor division. Send the
result as `[coarse_row, coarse_col]`. Both indices are integers in `0...149`;
skip samples outside the grid. For example, a 1 m cell at row 170001 and column
180001 is sent as `[85,90]`.

```json
{"event":"location","consent":true,"client":"ios","cell":[85,90]}
```

Send a single report per explicit location observation or route search. For
a route search, use the cells of the requested origin and destination and the
profile used in the search. The profiles are `walking`, `shade` and `shade_wind`.

```json
{"event":"route_search","consent":true,"client":"ios","origin":[85,90],"destination":[85,91],"profile":"shade"}
```

The service rejects extra fields. Keep exact coordinates, user or device
identifiers, request identifiers, free-text user-agent fields, and app version
strings out of the body. A route search contributes to separate origin and
destination counters. The service stores only counts by Japan-local receipt
day, event dimension, 2 km cell, client family and route profile. The retention job targets
30 local calendar days, including the current day. Cleanup can lag if the writer or database is unavailable. These are client-reported
counts. Calls to `GET /v1/routes/walking` work independently of collection.
The API exposes write-only counters. After consent is withdrawn, stop sending and cancel pending observations. Past aggregate counts have no per-device identity for individual retrieval or deletion.

| Status | Client handling |
| --- | --- |
| `202` | The observation entered an in-memory queue. It may be lost if the writer or process fails. Discard the queued event locally. |
| `400`, `404`, `413`, `415`, `417` | Correct the contract or treat telemetry as disabled at the edge. |
| `403` | Check the existing mTLS enrollment. |
| `408` | Stop sending the stalled request. |
| `429`, `503` | Drop this observation. Honor any `Retry-After` when scheduling future observations and continue the main app flow. |

Do not retry a report when its outcome is unknown, as a duplicate increments
the same aggregate again. Each certificate has a burst of 2 reports and
refills one per 30 seconds, shared across both event types. The API host
allows a global burst of 16 and refills four reports per second independently
of the functional route budget. On iOS, use the existing mTLS URLSession for
asynchronous submissions. Stop sending when the user revokes consent.
