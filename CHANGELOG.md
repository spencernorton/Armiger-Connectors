# Changelog

Each entry is the release note of its `vX.Y.Z` tag.

## 1.2.10 — 2026-11-12

- **Torznab external-ID search rescue (`imdbid`, `tmdbid`, `tvdbid`):** Sonarr searches Torznab indexers by external ID first and skips title search whenever at least one linked result returns. Stock Bitmagnet's ID filter excludes torrents that Armiger classified by `contentType`/`languages` without linking a canonical `content_id`. The `/torznab` proxy now resolves external IDs (`imdbid`, `tmdbid`, `tvdbid`) to canonical show/movie titles + release years via Bitmagnet GraphQL `torrentContent.search` (with upstream XML fallback and bounded TTL cache) and merges matching unlinked/unclassified items behind linked items.
- **Title, year, and season/episode precision:** Enforces exact normalized leading-title boundary matching (including parenthetical/suffixed release-year disambiguation and article stripping) plus `season`/`ep` and whole-season pack filtering on rescued items.

## 1.2.6 — 2026-10-29

- **Torznab category promotion (`:8097/torznab`):** Maps Armiger's predicted category (`movie`, `tv_show`, `music`, `audiobook`, `ebook`, `course`, `comic`, `software`, `game`, `xxx`) to Bitmagnet's native Torznab category IDs and labels (`BITMAGNET_TORZNAB_CATEGORY_MAP`). When upstream Bitmagnet returns `<category>Unknown</category>` / `Other` and `<torznab:attr name="category" value="8000"/>` for torrents whose `torrent_contents.content_type` is `NULL`, the Torznab proxy now promotes `<category>` and `<torznab:attr name="category">` to the Armiger-classified Torznab category (`2000` `Movie`, `5000` `TV show`, `3000` `Music`, `3030` `Audiobook`, `7000` `E-book`, `7030` `Comic`, `4000` `Software`, `4050` `Game`, `6000` `XXX`).
- **Category-filtered search rescue (`t=tvsearch`, `t=movie`, `cat=5000*`, `cat=2000*`):** Stock Bitmagnet's Torznab adapter adds `WHERE torrent_contents.content_type = ...` in SQL whenever `t=tvsearch`/`t=movie` or `cat=` is passed, excluding `content_type IS NULL` rows before the XML reaches the proxy. When `:8097/torznab` receives a category-restricted search from Prowlarr, Sonarr, or Radarr, it now also rescues unclassified (`Unknown` / `8000`) matches via `t=search`, classifies them with Armiger, and admits only those whose predicted Torznab category matches the requested `t`/`cat` (and optional `season`/`ep`).
- **Bitmagnet `contentType` hint writeback (`POST /import`):** Stock Bitmagnet's GraphQL `TorrentMutation` only writes `torrent_tags` (`putTags`). `BitmagnetConnector` now submits NDJSON `contentType` hints (`{"source": "armiger", "infoHash": ..., "name": ..., "size": ..., "contentType": ...}`) to Bitmagnet's `/import` endpoint for `Unknown` (`contentType: null`) torrents during `sync_once`, and automatically backfills existing `Unknown` torrents already carrying an `armiger-<category>` tag on startup (`repair_unknown_content_types` / `POST /v1/bitmagnet/repair-content-types`).

## 1.2.5 — 2026-10-27

- Emit canonical human-readable Bitmagnet swarm viability tags (`armiger-viability-alive-viable`, `armiger-viability-degraded`, `armiger-viability-stalled`, `armiger-viability-dead`, `armiger-viability-unknown-cold`) within Bitmagnet's 30-character tag limit.
- Automatically migrate and delete legacy hash-truncated viability tags (`armiger-viability-dea-c24281f7`, `armiger-viability-deg-7c170f8b`, `armiger-viability-sus-cdc9d2c6`) on startup, during polling, and via `POST /v1/bitmagnet/repair-tags`.
- Refresh cached `/data/armiger/bitmagnet_connector.py` on startup in `bitmagnet/docker-compose.yml`.

## 1.2.4 — 2026-10-27

- Synchronizes Armiger-Connectors with Armiger v3.3.3 / Ultra v2.1.0 (`seq=7`), including the Bitmagnet sidecar compose template (`examples/bitmagnet/docker-compose.yml`), verified Mainline DHT + BEP-19 webseed compatibility, and consolidated Hugging Face repository links (`NorviTech/armiger-ultra` and `NorviTech/armiger`).

## 1.2.0 — 2026-10-25

- Remove the `dh-waypoint/` connector, which could not register with DH-Waypoint. DH-Waypoint has its own Armiger Ultra integration (#6).
- The Torznab proxy's default `UPSTREAM_TORZNAB_URL` is now `http://prowlarr:9696/1/api`, the value `arr-stack/docker-compose.yml` already sets (#6).
- The README links to DH-Waypoint as a more capable DHT crawler (#6).

The tags v1.0.0 to v1.1.1, v1.2.1 to v1.2.3 and v1.2.7 to v1.2.9 were published without release notes.
