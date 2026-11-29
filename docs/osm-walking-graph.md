# Public walking graph from OpenStreetMap

The walking graph uses shared node identifiers from the dated Geofabrik Kantō extract. A geometric intersection alone does not connect a bridge, tunnel, and street. Public routes can follow ordinary stairs, marked or unmarked mapped crossings, and a shared sidewalk represented on its street. In the last case the result follows the mapped street line because the extract provides no separate sidewalk coordinates.

The importer excludes explicit private, destination-only, and other restricted access; closed or locked barriers; indoor corridors; and an explicitly forbidden crossing way. A pedestrian-specific permission can override a general access restriction, except at an explicitly locked or physically impassable barrier. If both sidewalks are mapped separately, or one is mapped separately and the other is absent, use the separately mapped path unless the road explicitly permits pedestrians. Directional pedestrian access, pedestrian one-way tags, one-way stairs, and the fixed direction of escalators and moving walkways constrain graph edges.

The static graph keeps only directions that remain available under the modeled conditional restrictions. A closure or a prohibited direction in a supported conditional access tag is applied conservatively at all times. The snapshot time selects environmental data and does not evaluate gate opening hours, temporary works, or access rules outside those supported tags. The importer omits an escalator or moving walkway with an unspecified or reversible direction unless the map supplies a fixed pedestrian direction.

OSM coordinates and signs can be incomplete or stale, and the same two-dimensional coordinate can lie over multiple levels. The API routes between snaps to the mapped graph. Keep the reported offsets visible when relevant and leave off-graph connectors unconfirmed. A returned route can include stairs, narrow paths, or unsignalized crossings. It supports general walking guidance and provides no guarantee of wheelchair accessibility, pet access, or road safety.

The production EC2 release runs shortest-path graph traversal, landmark
reachability checks, and the bounded search for exploratory loops in Rust.
A read-only SQLite R-tree bounds the landmark shortlist. Legacy snapshots can
use a separate cache keyed by the immutable routing revision.
Loop searches identify blocked segments by both endpoint coordinates, in either
direction. The API handles snapping, request validation, Bedrock ranking and
GeoJSON serialization in Python. The solver reads the existing graph arrays as shared read-only memory
maps. Its per-request search state is independent and it releases the Python GIL
while running, so the two admitted ordinary walking searches can execute in
parallel. The weighted environmental alternative search uses its existing
walk costs and limits.

Tag references [OSM access](https://wiki.openstreetmap.org/wiki/Key:access) · [conditional restrictions](https://wiki.openstreetmap.org/wiki/Conditional_restrictions) · [pedestrian mapping](https://wiki.openstreetmap.org/wiki/Guidelines_for_pedestrian_navigation) · [conveyors](https://wiki.openstreetmap.org/wiki/Key:conveying).
