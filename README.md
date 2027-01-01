# mc-viet-resourcepack
Custom Minecraft 26.3 pixel-art resource pack for Vietnamese survival server

The six cooking item sprites in `pack/assets/viet/textures/item/` use 32 × 32 textures. Their recipe-book glyphs use an 8-pixel height and a 7-pixel ascent in `pack/assets/minecraft/font/default.json`.

## Build & Local Dev Sync

`server-pack.zip` is built deterministically from `pack/` plus pinned upstream vendor assets declared in `vendor/manifest.json` (downloaded and SHA-1 verified into `%TEMP%\mc-viet-rp-cache`, never committed inside the repo):

- **Sparkles `v1.1.12`** (Incendium visuals + biome/item `vi_vn` localizations; overlays flattened up to `[97, 1]`, OptiFine/shaders/`gpu_warnlist.json`/legacy `overrides` stripped)
- **Dungeons and Taverns `v6.2.0`**, **Ancient City Overhaul `v4`**, and **Woodland Mansion Overhaul `2.2.1`** (`assets/` only; the other 8 MC 26.3 DnT addon zips contain zero `assets/` files)

Lang JSONs merge in manifest order with `pack/` winning locally. Local `vi_vn` overrides live in `pack/assets/<namespace>/lang/vi_vn.json` (dnt, incendium, minecraft, nullscape, structory, structory_towers, terralith, towns_and_towers); Towns and Towers ships zero `assets/` in its official datapack zip, so its structure names exist only as a local override. The builder fails if any namespace with `en_us` is missing `vi_vn` keys, has placeholder mismatches, or copies English values outside a small proper-name allowlist, and it LF-normalises text files before zipping (see `.gitattributes`) so the zip SHA-1 is stable across operating systems. Item definition collisions (12 Sparkles `range_dispatch` items + DnT `structure_block.json`) are wrapped around `pack/` as `fallback`, and unconfigured path collisions fail closed.

```powershell
python build_pack.py --sync-dev
```

`--sync-dev` atomically copies `server-pack.zip` to both `%APPDATA%\.minecraft\resourcepacks\Viet-Dev.zip` and `%APPDATA%\ModrinthApp\profiles\Fabulously Optimized\resourcepacks\Viet-Dev.zip` and verifies both SHA-1s match.

> [!NOTE]
> `resource-pack-id` stays constant (`835b9d52-50fe-4627-9528-8df0e4b1ca31`) in `mc-viet-server`; pin `server.properties` to the commit-SHA raw URL and SHA-1 of `server-pack.zip`.
