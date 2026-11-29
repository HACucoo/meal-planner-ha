"""Meal Planner integration for Home Assistant."""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import random

from aiohttp import web
from homeassistant.components.frontend import async_register_built_in_panel, async_remove_panel
from homeassistant.components.http import HomeAssistantView, StaticPathConfig
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.storage import Store

from .const import (
    DEFAULT_DISHES,
    DOMAIN,
    IMAGE_CONTENT_TYPES,
    IMAGE_DIR_NAME,
    IMAGE_FETCH_ALLOWED_HOSTS,
    IMAGE_URL_BASE,
    MAX_IMAGE_BYTES,
    MAX_INGREDIENT_LENGTH,
    MAX_INGREDIENTS,
    MAX_RECIPE_LENGTH,
    PANEL_ICON,
    PANEL_TITLE,
    PANEL_URL,
    PLACE_TYPES,
    STORAGE_KEY,
    STORAGE_VERSION,
    TYPE_CUSTOM,
    TYPE_DISH,
    TYPE_EATING_OUT,
    TYPE_NOTHING,
    TYPE_ORDER,
)

_LOGGER = logging.getLogger(__name__)

FRONTEND_DIR = Path(__file__).parent / "frontend"

# HTTP routes can only be registered once per HA run — survives entry reloads
DATA_HTTP_REGISTERED = f"{DOMAIN}_http_registered"


@dataclass
class MealPlannerRuntimeData:
    """Runtime state of the Meal Planner config entry."""

    store: Store
    data: dict[str, Any]
    rejected_sessions: dict[str, list[str]] = field(default_factory=dict)
    sensors: list[Any] = field(default_factory=list)


MealPlannerConfigEntry = ConfigEntry[MealPlannerRuntimeData]


async def async_setup_entry(hass: HomeAssistant, entry: MealPlannerConfigEntry) -> bool:
    """Set up Meal Planner from a config entry."""
    store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
    data = await store.async_load()

    if data is None:
        data = _default_data()
        await store.async_save(data)
    # Added in 1.8.0 — older stores simply start without place photos
    data.setdefault("places", [])
    # Added in 1.10.0 — dishes from older stores start without a recipe
    for dish in data.get("dishes", []):
        dish.setdefault("ingredients", [])
        dish.setdefault("recipe", "")

    # Usage counters are derived from the plan — heals any drift from older versions
    _recompute_dish_usage(data)

    runtime = MealPlannerRuntimeData(store=store, data=data)
    entry.runtime_data = runtime

    # Static files + API views — register once per HA run (reload-safe)
    if not hass.data.get(DATA_HTTP_REGISTERED):
        images_dir = _image_dir(hass)
        await hass.async_add_executor_job(_ensure_dir, images_dir)
        await hass.http.async_register_static_paths([
            StaticPathConfig(f"/{DOMAIN}_frontend", str(FRONTEND_DIR), cache_headers=False),
            # Photo file names carry a random suffix, so they can be cached hard
            StaticPathConfig(IMAGE_URL_BASE, str(images_dir), cache_headers=True),
        ])
        for view_cls in (
            MealPlannerDishesView,
            MealPlannerDishView,
            MealPlannerDishImageView,
            MealPlannerDishImageFetchView,
            MealPlannerDishRecipeView,
            MealPlannerPlacesView,
            MealPlannerPlaceImageView,
            MealPlannerPlanView,
            MealPlannerDayView,
            MealPlannerMoveView,
            MealPlannerSuggestView,
            MealPlannerRejectView,
            MealPlannerUnblockView,
            MealPlannerHistoryCSVView,
            MealPlannerChefkochView,
            MealPlannerSettingsView,
            MealPlannerStatsView,
            MealPlannerHolidaysView,
        ):
            hass.http.register_view(view_cls(hass))
        hass.data[DATA_HTTP_REGISTERED] = True

    # Set up sensor platform
    await hass.config_entries.async_forward_entry_setups(entry, ["sensor"])

    # At midnight the just-arrived day starts counting towards dish usage
    async def _midnight_refresh(_now: datetime) -> None:
        _recompute_dish_usage(runtime.data)
        _cleanup_rejected_sessions(runtime.rejected_sessions)
        await runtime.store.async_save(runtime.data)
        _push_sensor_update(runtime)

    entry.async_on_unload(
        async_track_time_change(hass, _midnight_refresh, hour=0, minute=0, second=30)
    )

    # Apply option changes (language, holiday country/state) without an HA restart
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    # Register sidebar panel
    async_register_built_in_panel(
        hass,
        component_name="iframe",
        sidebar_title=PANEL_TITLE,
        sidebar_icon=PANEL_ICON,
        frontend_url_path=PANEL_URL,
        config={"url": f"/{DOMAIN}_frontend/index.html"},
        require_admin=False,
    )

    return True


async def async_unload_entry(hass: HomeAssistant, entry: MealPlannerConfigEntry) -> bool:
    """Unload a config entry.

    The HTTP views stay registered for the lifetime of the HA process (routes
    cannot be removed); they resolve the loaded entry per request and answer
    503 while no entry is loaded.
    """
    unloaded = await hass.config_entries.async_unload_platforms(entry, ["sensor"])
    if unloaded:
        async_remove_panel(hass, PANEL_URL)
    return unloaded


async def _async_options_updated(
    hass: HomeAssistant, entry: MealPlannerConfigEntry
) -> None:
    """Reload the integration when options change so they apply immediately."""
    await hass.config_entries.async_reload(entry.entry_id)


def _push_sensor_update(runtime: MealPlannerRuntimeData) -> None:
    """Trigger a state refresh on all meal plan sensors."""
    for sensor in runtime.sensors:
        # Skip entities that are not fully added yet — writing state would raise
        if getattr(sensor, "hass", None) is not None:
            sensor.async_write_ha_state()


def _recompute_dish_usage(data: dict, today_iso: str | None = None) -> None:
    """Derive use_count / last_used for every dish from the meal plan.

    The plan is the single source of truth, so usage stays exact no matter how
    entries are added, edited, moved, swapped or deleted. Days planned for the
    future don't count until they arrive (the midnight job re-runs this).
    Entries without a dish_id are matched by name, so a deleted and re-added
    dish regains its history.
    """
    if today_iso is None:
        today_iso = date.today().isoformat()
    dishes = data.get("dishes", [])
    by_id = {d["id"]: d for d in dishes}
    by_name = {d["name"].lower(): d for d in dishes}
    for d in dishes:
        d["use_count"] = 0
        d["last_used"] = None
    for day_iso, plan_entry in data.get("meal_plan", {}).items():
        if day_iso > today_iso or plan_entry.get("type") not in (TYPE_DISH, TYPE_CUSTOM):
            continue
        dish = by_id.get(plan_entry.get("dish_id")) or by_name.get(
            (plan_entry.get("dish_name") or "").strip().lower()
        )
        if dish is None:
            continue
        dish["use_count"] += 1
        if not dish["last_used"] or dish["last_used"] < day_iso:
            dish["last_used"] = day_iso


def _cleanup_rejected_sessions(sessions: dict[str, list[str]]) -> None:
    """Remove stale rejection sessions for past dates."""
    if not sessions:
        return
    today_iso = date.today().isoformat()
    stale = [k for k in sessions if k < today_iso]
    for k in stale:
        del sessions[k]


def _new_dish(name: str) -> dict:
    """Create a fresh dish record."""
    return {
        "id": str(uuid.uuid4()),
        "name": name,
        "last_used": None,
        "blocked_until": None,
        "use_count": 0,
        "image": None,
        "ingredients": [],
        "recipe": "",
        "created_at": date.today().isoformat(),
    }


# ---------------------------------------------------------------------------
# Dish photos (optional — a plain text-only dish list keeps working)
# ---------------------------------------------------------------------------

def _image_dir(hass: HomeAssistant) -> Path:
    """Directory holding the dish photos, inside the HA config folder."""
    return Path(hass.config.path(IMAGE_DIR_NAME))


def _ensure_dir(path: Path) -> None:
    """Create a directory including parents. Safe to call in an executor."""
    path.mkdir(parents=True, exist_ok=True)


def _store_image(directory: Path, filename: str, payload: bytes, old: str | None) -> None:
    """Write a photo and drop the one it replaces. Safe to call in an executor."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / filename).write_bytes(payload)
    if old and old != filename:
        _remove_image(directory, old)


def _looks_like_image(payload: bytes, extension: str) -> bool:
    """Check the file signature, so a wrong Content-Type cannot smuggle junk in."""
    if extension == ".webp":
        return payload[:4] == b"RIFF" and payload[8:12] == b"WEBP"
    if extension == ".png":
        return payload.startswith(b"\x89PNG\r\n\x1a\n")
    if extension == ".jpg":
        return payload.startswith(b"\xff\xd8\xff")
    return False


def _fetch_host_allowed(url: str) -> bool:
    """Only allow the recipe sources the surprise feature actually uses."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    return any(
        host == allowed or host.endswith(f".{allowed}")
        for allowed in IMAGE_FETCH_ALLOWED_HOSTS
    )


def _remove_image(directory: Path, filename: str | None) -> None:
    """Delete a photo if it exists. Safe to call in an executor."""
    if not filename:
        return
    # Defensive: never step outside the image directory
    candidate = directory / Path(filename).name
    try:
        candidate.unlink(missing_ok=True)
    except OSError as err:  # noqa: BLE001
        _LOGGER.warning("Could not remove dish photo %s: %s", candidate, err)


def _new_place(place_type: str, name: str) -> dict:
    """Create a place record — it exists only to carry a photo."""
    return {
        "id": str(uuid.uuid4()),
        "type": place_type,
        "name": name,
        "image": None,
    }


def _place_key(place_type: str, name: str | None) -> tuple[str, str]:
    """Places match by type and case-insensitive name; "" is the type's default."""
    return place_type, (name or "").strip().lower()


def _default_data() -> dict:
    return {
        "dishes": [_new_dish(name) for name in DEFAULT_DISHES],
        "meal_plan": {},
        "places": [],
    }


def _get_suggestions(data: dict, day_str: str, session_rejected_ids: list[str]) -> list[dict]:
    """Return up to 3 dish suggestions, prioritising least recently used.

    Excludes:
    - dishes still blocked on the day being planned (a block that expires
      before a future target day no longer hides the dish for that day)
    - dishes skipped in the current session (session_rejected_ids)
    """
    effective_day = max(date.today().isoformat(), day_str or "")
    dishes = [
        d for d in data["dishes"]
        if d["id"] not in session_rejected_ids
        and (d.get("blocked_until") is None or d["blocked_until"] <= effective_day)
    ]
    # Sort: never used first, then by last_used ascending
    dishes.sort(key=lambda d: (d["last_used"] is not None, d["last_used"] or ""))
    # Pick randomly from the oldest-used candidates for variety
    pool = dishes[:max(3, min(10, len(dishes)))]
    random.shuffle(pool)
    return pool[:3]


# ---------------------------------------------------------------------------
# API Views
# ---------------------------------------------------------------------------

class MealPlannerBaseView(HomeAssistantView):
    """Shared plumbing for the Meal Planner API views.

    requires_auth is False on purpose: the sidebar panel is an iframe whose
    fetch() calls carry no HA auth token. The API is intended for trusted
    local networks only.

    Routes cannot be unregistered, so the views outlive any single config
    entry. Every handler therefore resolves the currently loaded entry on
    demand; while none is loaded the request fails with 503 instead of an
    internal error.
    """

    requires_auth = False

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    @property
    def entry(self) -> MealPlannerConfigEntry | None:
        """The loaded config entry, or None while the integration is unloaded."""
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.state is ConfigEntryState.LOADED:
                return entry
        return None

    @property
    def rt(self) -> MealPlannerRuntimeData:
        """Runtime data of the loaded entry; raises 503 when unloaded."""
        entry = self.entry
        if entry is None:
            raise web.HTTPServiceUnavailable(text="Meal Planner is not loaded")
        return entry.runtime_data

    @staticmethod
    async def read_json(request: web.Request) -> dict | None:
        """Return the request body as a dict, or None if it isn't valid JSON."""
        try:
            body = await request.json()
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    async def read_image(self, request: web.Request) -> tuple[bytes, str] | web.Response:
        """Return (payload, extension) of an uploaded photo, or an error response.

        Expects the raw image bytes with a matching Content-Type. The panel
        downscales and re-encodes in the browser, so no image library is
        needed here.
        """
        content_type = (request.content_type or "").lower()
        extension = IMAGE_CONTENT_TYPES.get(content_type)
        if extension is None:
            return self.json_message(
                f"content type must be one of {sorted(IMAGE_CONTENT_TYPES)}",
                status_code=415,
            )

        payload = await request.read()
        if not payload:
            return self.json_message("empty image body", status_code=400)
        if len(payload) > MAX_IMAGE_BYTES:
            return self.json_message(
                f"image too large (max {MAX_IMAGE_BYTES // 1024 // 1024} MB)",
                status_code=413,
            )
        if not _looks_like_image(payload, extension):
            return self.json_message(
                "payload does not look like an image", status_code=400
            )
        return payload, extension


class MealPlannerDishesView(MealPlannerBaseView):
    """GET /api/meal_planner/dishes  – list all dishes.
    POST /api/meal_planner/dishes  – add a new dish."""

    url = "/api/meal_planner/dishes"
    name = "api:meal_planner:dishes"

    async def get(self, request: web.Request) -> web.Response:
        data = self.rt.data
        return self.json(sorted(data["dishes"], key=lambda d: d["name"].lower()))

    async def post(self, request: web.Request) -> web.Response:
        body = await self.read_json(request)
        if body is None:
            return self.json_message("invalid JSON body", status_code=400)
        name = (body.get("name") or "").strip()
        if not name:
            return self.json_message("name is required", status_code=400)
        if len(name) > 200:
            return self.json_message("name too long (max 200 characters)", status_code=400)

        data = self.rt.data
        # Avoid duplicates (case-insensitive)
        if any(d["name"].lower() == name.lower() for d in data["dishes"]):
            return self.json_message("dish already exists", status_code=409)

        dish = _new_dish(name)
        data["dishes"].append(dish)
        # A re-added dish regains its history from matching plan entries
        _recompute_dish_usage(data)
        await self.rt.store.async_save(data)
        return self.json(dish, status_code=201)


class MealPlannerDishView(MealPlannerBaseView):
    """PATCH  /api/meal_planner/dishes/{dish_id}  – rename a dish.
    DELETE /api/meal_planner/dishes/{dish_id}  – remove a dish."""

    url = "/api/meal_planner/dishes/{dish_id}"
    name = "api:meal_planner:dish"

    async def patch(self, request: web.Request, dish_id: str) -> web.Response:
        """Rename in place: id, photo, block and history stay with the dish.

        Plan entries keep a copy of the name (statistics and the CSV count by
        it), so every day that belongs to the dish is renamed too. That is
        each entry linked by dish_id, plus unlinked entries carrying the old
        name, which usage tracking already attributes to this dish.
        """
        body = await self.read_json(request)
        if body is None:
            return self.json_message("invalid JSON body", status_code=400)
        name = (body.get("name") or "").strip()
        if not name:
            return self.json_message("name is required", status_code=400)
        if len(name) > 200:
            return self.json_message("name too long (max 200 characters)", status_code=400)

        data = self.rt.data
        dish = next((d for d in data["dishes"] if d["id"] == dish_id), None)
        if dish is None:
            return self.json_message("not found", status_code=404)
        # A pure case change of the same dish is fine; clashing with another is not
        if any(
            d["id"] != dish_id and d["name"].lower() == name.lower()
            for d in data["dishes"]
        ):
            return self.json_message("dish already exists", status_code=409)

        old_key = dish["name"].strip().lower()
        existing_ids = {d["id"] for d in data["dishes"]}
        renamed_days = 0
        for plan_entry in data.get("meal_plan", {}).values():
            if plan_entry.get("type") not in (TYPE_DISH, TYPE_CUSTOM):
                continue
            linked = plan_entry.get("dish_id") == dish_id
            # Same rule as _recompute_dish_usage: no id, or the id of a deleted
            # dish, falls back to the name
            by_name = (
                plan_entry.get("dish_id") not in existing_ids
                and (plan_entry.get("dish_name") or "").strip().lower() == old_key
            )
            if linked or by_name:
                plan_entry["dish_name"] = name
                plan_entry["dish_id"] = dish_id
                renamed_days += 1

        dish["name"] = name
        _recompute_dish_usage(data)
        await self.rt.store.async_save(data)
        # Today's / tomorrow's sensors show the name
        _push_sensor_update(self.rt)
        return self.json({**dish, "renamed_days": renamed_days})

    async def delete(self, request: web.Request, dish_id: str) -> web.Response:
        data = self.rt.data
        removed = next((d for d in data["dishes"] if d["id"] == dish_id), None)
        if removed is None:
            return self.json_message("not found", status_code=404)
        data["dishes"] = [d for d in data["dishes"] if d["id"] != dish_id]
        if image := removed.get("image"):
            await self.hass.async_add_executor_job(
                _remove_image, _image_dir(self.hass), image
            )
        await self.rt.store.async_save(data)
        return self.json_message("deleted")


class MealPlannerDishRecipeView(MealPlannerBaseView):
    """PUT /api/meal_planner/dishes/{dish_id}/recipe  – store a dish's recipe.

    Body: { "ingredients": ["200 g Mehl", ...], "recipe": "free text" }

    Both parts are optional and replace what was stored. The recipe lives on
    the dish record, so renaming keeps it; deleting the dish removes it.
    """

    url = "/api/meal_planner/dishes/{dish_id}/recipe"
    name = "api:meal_planner:dish_recipe"

    async def put(self, request: web.Request, dish_id: str) -> web.Response:
        body = await self.read_json(request)
        if body is None:
            return self.json_message("invalid JSON body", status_code=400)

        raw_ingredients = body.get("ingredients", [])
        if not isinstance(raw_ingredients, list) or not all(
            isinstance(i, str) for i in raw_ingredients
        ):
            return self.json_message("ingredients must be a list of strings", status_code=400)
        # Blank lines are what the editor leaves behind; drop them quietly
        ingredients = [i.strip() for i in raw_ingredients if i.strip()]
        if len(ingredients) > MAX_INGREDIENTS:
            return self.json_message(
                f"too many ingredients (max {MAX_INGREDIENTS})", status_code=400
            )
        if any(len(i) > MAX_INGREDIENT_LENGTH for i in ingredients):
            return self.json_message(
                f"ingredient too long (max {MAX_INGREDIENT_LENGTH} characters)",
                status_code=400,
            )

        recipe = body.get("recipe", "")
        if not isinstance(recipe, str):
            return self.json_message("recipe must be a string", status_code=400)
        recipe = recipe.strip()
        if len(recipe) > MAX_RECIPE_LENGTH:
            return self.json_message(
                f"recipe too long (max {MAX_RECIPE_LENGTH} characters)", status_code=400
            )

        data = self.rt.data
        dish = next((d for d in data["dishes"] if d["id"] == dish_id), None)
        if dish is None:
            return self.json_message("dish not found", status_code=404)
        dish["ingredients"] = ingredients
        dish["recipe"] = recipe
        await self.rt.store.async_save(data)
        return self.json(dish)


class MealPlannerDishImageView(MealPlannerBaseView):
    """POST/DELETE /api/meal_planner/dishes/{dish_id}/image  – dish photo.

    POST expects the raw image bytes (see read_image). Photos are optional:
    a dish without one simply has image = null.
    """

    url = "/api/meal_planner/dishes/{dish_id}/image"
    name = "api:meal_planner:dish_image"

    async def post(self, request: web.Request, dish_id: str) -> web.Response:
        data = self.rt.data
        dish = next((d for d in data["dishes"] if d["id"] == dish_id), None)
        if dish is None:
            return self.json_message("dish not found", status_code=404)

        upload = await self.read_image(request)
        if isinstance(upload, web.Response):
            return upload
        payload, extension = upload

        # Random suffix busts the browser cache when a photo is replaced
        filename = f"{dish_id}_{uuid.uuid4().hex[:8]}{extension}"
        await self.hass.async_add_executor_job(
            _store_image, _image_dir(self.hass), filename, payload, dish.get("image")
        )
        dish["image"] = filename
        await self.rt.store.async_save(data)
        return self.json(dish)

    async def delete(self, request: web.Request, dish_id: str) -> web.Response:
        data = self.rt.data
        dish = next((d for d in data["dishes"] if d["id"] == dish_id), None)
        if dish is None:
            return self.json_message("dish not found", status_code=404)

        if image := dish.get("image"):
            await self.hass.async_add_executor_job(
                _remove_image, _image_dir(self.hass), image
            )
        dish["image"] = None
        await self.rt.store.async_save(data)
        return self.json(dish)


class MealPlannerDishImageFetchView(MealPlannerBaseView):
    """POST /api/meal_planner/dishes/{dish_id}/image/fetch – adopt a recipe photo.

    Body: { "url": "https://…", "keep_existing": true }

    Used by the surprise-me flow, so an accepted recipe brings its picture
    along. Only the recipe sources in IMAGE_FETCH_ALLOWED_HOSTS can be
    downloaded: the API is unauthenticated, so an open URL fetcher would let
    anyone probe the network from inside Home Assistant.
    """

    url = "/api/meal_planner/dishes/{dish_id}/image/fetch"
    name = "api:meal_planner:dish_image_fetch"

    async def post(self, request: web.Request, dish_id: str) -> web.Response:
        data = self.rt.data
        dish = next((d for d in data["dishes"] if d["id"] == dish_id), None)
        if dish is None:
            return self.json_message("dish not found", status_code=404)

        body = await self.read_json(request)
        if body is None:
            return self.json_message("invalid JSON body", status_code=400)

        # Never silently replace a photo the user picked themselves
        if body.get("keep_existing") and dish.get("image"):
            return self.json(dish)

        source = (body.get("url") or "").strip()
        if not _fetch_host_allowed(source):
            return self.json_message("url host not allowed", status_code=400)

        session = async_get_clientsession(self.hass)
        try:
            async with session.get(source, timeout=15) as resp:
                if resp.status != 200:
                    _LOGGER.warning("Recipe photo fetch returned %s", resp.status)
                    return self.json_message(
                        "could not download image", status_code=502
                    )
                extension = IMAGE_CONTENT_TYPES.get((resp.content_type or "").lower())
                if extension is None:
                    return self.json_message("url is not an image", status_code=415)
                payload = b""
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    payload += chunk
                    if len(payload) > MAX_IMAGE_BYTES:
                        return self.json_message("image too large", status_code=413)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Recipe photo fetch failed: %s", err)
            return self.json_message("could not download image", status_code=502)

        if not payload or not _looks_like_image(payload, extension):
            return self.json_message(
                "downloaded file is not a valid image", status_code=415
            )

        filename = f"{dish_id}_{uuid.uuid4().hex[:8]}{extension}"
        await self.hass.async_add_executor_job(
            _store_image, _image_dir(self.hass), filename, payload, dish.get("image")
        )
        dish["image"] = filename
        await self.rt.store.async_save(data)
        return self.json(dish)


class MealPlannerPlacesView(MealPlannerBaseView):
    """GET  /api/meal_planner/places  – places known from the plan, with photos.
    POST /api/meal_planner/places  – get or create the record for a place.

    Eating out and ordering have no dish to hang a photo on, so a place
    record carries it instead, matched by type and name. The record with an
    empty name is that type's default photo, shown for unnamed days and for
    places that have no photo of their own.
    """

    url = "/api/meal_planner/places"
    name = "api:meal_planner:places"

    async def get(self, request: web.Request) -> web.Response:
        data = self.rt.data
        meal_plan = data.get("meal_plan", {})
        today_iso = date.today().isoformat()

        def row(place_type: str, name: str) -> dict:
            return {
                "id": None, "type": place_type, "name": name,
                "image": None, "count": 0, "last_used": None,
            }

        # The default row of each type is always offered
        rows = {_place_key(t, ""): row(t, "") for t in PLACE_TYPES}
        for day_iso in sorted(meal_plan):
            plan_entry = meal_plan[day_iso]
            place_type = plan_entry.get("type")
            if place_type not in PLACE_TYPES:
                continue
            name = (plan_entry.get("dish_name") or "").strip()
            item = rows.setdefault(_place_key(place_type, name), row(place_type, name))
            item["name"] = name  # days are sorted, so the latest spelling wins
            # Like the statistics: only days that have arrived count as visits
            if day_iso <= today_iso:
                item["count"] += 1
                item["last_used"] = day_iso
        for place in data.get("places", []):
            key = _place_key(place["type"], place["name"])
            item = rows.setdefault(key, row(place["type"], place["name"]))
            item["id"] = place["id"]
            item["image"] = place.get("image")
        return self.json(list(rows.values()))

    async def post(self, request: web.Request) -> web.Response:
        body = await self.read_json(request)
        if body is None:
            return self.json_message("invalid JSON body", status_code=400)
        place_type = body.get("type")
        if place_type not in PLACE_TYPES:
            return self.json_message(
                f"type must be one of {list(PLACE_TYPES)}", status_code=400
            )
        name = (body.get("name") or "").strip()
        if len(name) > 200:
            return self.json_message("name too long (max 200 characters)", status_code=400)

        data = self.rt.data
        key = _place_key(place_type, name)
        place = next(
            (p for p in data["places"] if _place_key(p["type"], p["name"]) == key), None
        )
        if place is not None:
            return self.json(place)
        place = _new_place(place_type, name)
        data["places"].append(place)
        await self.rt.store.async_save(data)
        return self.json(place, status_code=201)


class MealPlannerPlaceImageView(MealPlannerBaseView):
    """POST/DELETE /api/meal_planner/places/{place_id}/image  – place photo.

    A place record exists only for its photo, so removing the photo removes
    the record as well.
    """

    url = "/api/meal_planner/places/{place_id}/image"
    name = "api:meal_planner:place_image"

    async def post(self, request: web.Request, place_id: str) -> web.Response:
        data = self.rt.data
        place = next((p for p in data["places"] if p["id"] == place_id), None)
        if place is None:
            return self.json_message("place not found", status_code=404)

        upload = await self.read_image(request)
        if isinstance(upload, web.Response):
            return upload
        payload, extension = upload

        filename = f"place_{place_id}_{uuid.uuid4().hex[:8]}{extension}"
        await self.hass.async_add_executor_job(
            _store_image, _image_dir(self.hass), filename, payload, place.get("image")
        )
        place["image"] = filename
        await self.rt.store.async_save(data)
        return self.json(place)

    async def delete(self, request: web.Request, place_id: str) -> web.Response:
        data = self.rt.data
        place = next((p for p in data["places"] if p["id"] == place_id), None)
        if place is None:
            return self.json_message("place not found", status_code=404)

        if image := place.get("image"):
            await self.hass.async_add_executor_job(
                _remove_image, _image_dir(self.hass), image
            )
        data["places"] = [p for p in data["places"] if p["id"] != place_id]
        await self.rt.store.async_save(data)
        return self.json_message("deleted")


class MealPlannerPlanView(MealPlannerBaseView):
    """GET /api/meal_planner/plan?week=YYYY-WNN  – return the full week plan."""

    url = "/api/meal_planner/plan"
    name = "api:meal_planner:plan"

    async def get(self, request: web.Request) -> web.Response:
        from_param = request.query.get("from")
        to_param = request.query.get("to")
        week_param = request.query.get("week")

        if from_param and to_param:
            try:
                start = date.fromisoformat(from_param)
                end = date.fromisoformat(to_param)
            except ValueError:
                return self.json_message("invalid date format, use YYYY-MM-DD", status_code=400)
            span = (end - start).days
            if span < 0 or span > 366:
                return self.json_message("date range must be 0–366 days", status_code=400)
            days = [start + timedelta(days=i) for i in range(span + 1)]
        elif week_param:
            try:
                year, week = week_param.split("-W")
                monday = datetime.strptime(f"{year}-W{week}-1", "%G-W%V-%u").date()
            except (ValueError, TypeError):
                return self.json_message("invalid week format, use YYYY-WNN", status_code=400)
            days = [monday + timedelta(days=i) for i in range(7)]
        else:
            today = date.today()
            monday = today - timedelta(days=today.weekday())
            days = [monday + timedelta(days=i) for i in range(7)]

        data = self.rt.data
        result = {}
        for d in days:
            ds = d.isoformat()
            result[ds] = data["meal_plan"].get(ds)
        return self.json(result)


class MealPlannerDayView(MealPlannerBaseView):
    """POST /api/meal_planner/plan/{date}  – set or update a day's meal."""

    url = "/api/meal_planner/plan/{day}"
    name = "api:meal_planner:day"

    async def post(self, request: web.Request, day: str) -> web.Response:
        try:
            date.fromisoformat(day)
        except ValueError:
            return self.json_message("invalid date format", status_code=400)

        body = await self.read_json(request)
        if body is None:
            return self.json_message("invalid JSON body", status_code=400)
        plan_type = body.get("type")
        allowed_types = {TYPE_DISH, TYPE_EATING_OUT, TYPE_ORDER, TYPE_NOTHING, TYPE_CUSTOM}
        if plan_type not in allowed_types:
            return self.json_message(f"type must be one of {allowed_types}", status_code=400)

        data = self.rt.data
        entry: dict[str, Any] = {"type": plan_type}
        dish_name = (body.get("dish_name") or "").strip()
        if len(dish_name) > 200:
            return self.json_message("dish_name too long (max 200 characters)", status_code=400)

        if plan_type == TYPE_DISH:
            dish = next((d for d in data["dishes"] if d["id"] == body.get("dish_id")), None)
            if dish is None:
                return self.json_message("dish not found", status_code=404)
            entry["dish_id"] = dish["id"]
            entry["dish_name"] = dish["name"]
        elif plan_type == TYPE_CUSTOM:
            if not dish_name:
                return self.json_message("dish_name is required for custom type", status_code=400)
            entry["dish_name"] = dish_name
            # Optionally add to the dish list
            if body.get("add_to_list") and not any(
                d["name"].lower() == dish_name.lower() for d in data["dishes"]
            ):
                data["dishes"].append(_new_dish(dish_name))
            # Link the entry to a matching dish so usage tracking finds it
            match = next(
                (d for d in data["dishes"] if d["name"].lower() == dish_name.lower()), None
            )
            if match:
                entry["dish_id"] = match["id"]
        elif plan_type in (TYPE_EATING_OUT, TYPE_ORDER):
            entry["dish_name"] = dish_name
        elif plan_type == TYPE_NOTHING:
            entry["dish_name"] = ""

        data["meal_plan"][day] = entry
        _recompute_dish_usage(data)
        # Clear rejection session for this day
        self.rt.rejected_sessions.pop(day, None)
        await self.rt.store.async_save(data)
        _push_sensor_update(self.rt)
        return self.json(entry, status_code=201)

    async def delete(self, request: web.Request, day: str) -> web.Response:
        data = self.rt.data
        data["meal_plan"].pop(day, None)
        _recompute_dish_usage(data)
        self.rt.rejected_sessions.pop(day, None)
        await self.rt.store.async_save(data)
        _push_sensor_update(self.rt)
        return self.json_message("deleted")


class MealPlannerMoveView(MealPlannerBaseView):
    """POST /api/meal_planner/plan/{day}/move  – move or swap a day's meal.

    Body: { "target": "YYYY-MM-DD" }

    - If the target day is empty, the source entry is moved there and the
      source day is cleared.
    - If the target day already has an entry, the two entries are swapped.

    Usage counters are recomputed from the plan afterwards, so moves across
    the today boundary are reflected immediately.
    """

    url = "/api/meal_planner/plan/{day}/move"
    name = "api:meal_planner:move"

    async def post(self, request: web.Request, day: str) -> web.Response:
        try:
            date.fromisoformat(day)
        except ValueError:
            return self.json_message("invalid date format", status_code=400)

        body = await self.read_json(request)
        if body is None:
            return self.json_message("invalid JSON body", status_code=400)
        target = body.get("target")
        try:
            date.fromisoformat(target)
        except (ValueError, TypeError):
            return self.json_message("invalid or missing target date", status_code=400)

        if target == day:
            return self.json_message("target must differ from source", status_code=400)

        data = self.rt.data
        meal_plan = data.setdefault("meal_plan", {})

        src_entry = meal_plan.get(day)
        if src_entry is None:
            return self.json_message("nothing planned on source day", status_code=404)

        dst_entry = meal_plan.get(target)
        if dst_entry is None:
            # Move: relocate to target, clear source
            meal_plan[target] = src_entry
            meal_plan.pop(day, None)
        else:
            # Swap the two days' entries
            meal_plan[day] = dst_entry
            meal_plan[target] = src_entry

        _recompute_dish_usage(data)

        # Rejection sessions are per-day planning aids — drop them for both days
        sessions = self.rt.rejected_sessions
        sessions.pop(day, None)
        sessions.pop(target, None)

        await self.rt.store.async_save(data)
        _push_sensor_update(self.rt)
        return self.json({
            "source": {"date": day, "entry": meal_plan.get(day)},
            "target": {"date": target, "entry": meal_plan.get(target)},
        })


class MealPlannerSuggestView(MealPlannerBaseView):
    """GET /api/meal_planner/suggest/{date}  – get 3 suggestions for a day."""

    url = "/api/meal_planner/suggest/{day}"
    name = "api:meal_planner:suggest"

    async def get(self, request: web.Request, day: str) -> web.Response:
        data = self.rt.data
        rejected = self.rt.rejected_sessions.get(day, [])
        suggestions = _get_suggestions(data, day, rejected)
        return self.json(suggestions)


class MealPlannerRejectView(MealPlannerBaseView):
    """POST /api/meal_planner/suggest/{date}/reject

    Body: { "dish_id": "...", "mode": "session" | "temporary" }

    - "session"   : skip only for this planning session (default)
    - "temporary" : block dish for 14 days (blocked_until = today + 14)
    """

    url = "/api/meal_planner/suggest/{day}/reject"
    name = "api:meal_planner:reject"

    async def post(self, request: web.Request, day: str) -> web.Response:
        body = await self.read_json(request)
        if body is None:
            return self.json_message("invalid JSON body", status_code=400)
        dish_id = body.get("dish_id")
        mode = body.get("mode", "session")  # "session" or "temporary"

        if not dish_id:
            return self.json_message("dish_id is required", status_code=400)
        if mode not in ("session", "temporary"):
            return self.json_message("mode must be 'session' or 'temporary'", status_code=400)

        data = self.rt.data
        sessions = self.rt.rejected_sessions

        if mode == "temporary":
            dish = next((d for d in data["dishes"] if d["id"] == dish_id), None)
            if dish is None:
                return self.json_message("dish not found", status_code=404)
            blocked_until = (date.today() + timedelta(days=14)).isoformat()
            dish["blocked_until"] = blocked_until
            await self.rt.store.async_save(data)
            # Also add to session so it disappears immediately
            sessions.setdefault(day, [])
            if dish_id not in sessions[day]:
                sessions[day].append(dish_id)
        else:
            # Session-only: skip for today's planning, no persistent change
            sessions.setdefault(day, [])
            if dish_id not in sessions[day]:
                sessions[day].append(dish_id)

        suggestions = _get_suggestions(data, day, sessions[day])
        return self.json(suggestions)


class MealPlannerUnblockView(MealPlannerBaseView):
    """POST /api/meal_planner/dishes/{dish_id}/unblock  – clear a temporary block."""

    url = "/api/meal_planner/dishes/{dish_id}/unblock"
    name = "api:meal_planner:unblock"

    async def post(self, request: web.Request, dish_id: str) -> web.Response:
        data = self.rt.data
        dish = next((d for d in data["dishes"] if d["id"] == dish_id), None)
        if dish is None:
            return self.json_message("not found", status_code=404)
        dish["blocked_until"] = None
        await self.rt.store.async_save(data)
        return self.json(dish)


class MealPlannerHistoryCSVView(MealPlannerBaseView):
    """GET /api/meal_planner/history.csv  – download full meal history as CSV."""

    url = "/api/meal_planner/history.csv"
    name = "api:meal_planner:history_csv"

    _TYPE_LABELS: dict[str, dict[str, str]] = {
        "de": {
            "dish": "Gekocht", "custom": "Gekocht",
            "eating_out": "Auswärts", "order": "Bestellt", "nothing": "Kein Kochen",
        },
        "en": {
            "dish": "Cooked", "custom": "Cooked",
            "eating_out": "Eating out", "order": "Ordered", "nothing": "No cooking",
        },
    }
    _CSV_HEADERS: dict[str, str] = {
        "de": "Datum,Gericht,Typ",
        "en": "Date,Dish,Type",
    }

    async def get(self, request: web.Request) -> web.Response:
        config_entry = self.entry
        lang = config_entry.options.get("lang", "de") if config_entry else "de"
        type_labels = self._TYPE_LABELS.get(lang, self._TYPE_LABELS["de"])

        data = self.rt.data
        meal_plan = data.get("meal_plan", {})

        rows = [self._CSV_HEADERS[lang]]
        for day_iso in sorted(meal_plan.keys()):
            plan_entry = meal_plan[day_iso]
            dish_name = (plan_entry.get("dish_name") or "").replace('"', '""')
            # Guard against spreadsheet formula injection (leading =, +, -, @)
            if dish_name[:1] in ("=", "+", "-", "@"):
                dish_name = "'" + dish_name
            typ = type_labels.get(plan_entry.get("type", ""), plan_entry.get("type", ""))
            rows.append(f'{day_iso},"{dish_name}",{typ}')

        csv_content = "\n".join(rows) + "\n"
        return web.Response(
            body=csv_content.encode("utf-8-sig"),  # utf-8-sig for Excel compatibility
            content_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=meal-history.csv"},
        )


class MealPlannerChefkochView(MealPlannerBaseView):
    """GET /api/meal_planner/surprise/chefkoch  – random recipe via Chefkoch JSON API."""

    url = "/api/meal_planner/surprise/chefkoch"
    name = "api:meal_planner:surprise_chefkoch"

    # Rotating search terms for variety
    _QUERIES = [
        "Abendessen", "Pasta", "Suppe", "Auflauf", "Pfanne",
        "Salat", "Eintopf", "Ofengericht", "Curry", "Fleisch",
        "vegetarisch", "Fisch", "Hähnchen", "Rind", "Gemüse",
    ]

    _HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0 Safari/537.36"
        ),
        "Accept": "application/json",
        "Accept-Language": "de-DE,de;q=0.9",
        "Referer": "https://www.chefkoch.de/",
    }

    async def get(self, request: web.Request) -> web.Response:
        session = async_get_clientsession(self.hass)
        query = random.choice(self._QUERIES)

        # Step 1: get total count for this query with a minimal request
        api_url = "https://api.chefkoch.de/v2/recipes"
        params = {"query": query, "limit": 1, "offset": 0}
        try:
            async with session.get(
                api_url, params=params, headers=self._HEADERS, timeout=10
            ) as resp:
                if resp.status != 200:
                    _LOGGER.warning("Chefkoch API status %s for query '%s'", resp.status, query)
                    return self.json_message("chefkoch api error", status_code=502)
                data = await resp.json(content_type=None)
        except Exception as exc:
            _LOGGER.warning("Chefkoch API fetch failed: %s", exc)
            return self.json_message("chefkoch unreachable", status_code=502)

        total = data.get("count", 0)
        if not total:
            _LOGGER.warning("Chefkoch: no results for query '%s'", query)
            return self.json_message("no recipes found", status_code=404)

        # Step 2: pick a random recipe within the first 200 results
        offset = random.randint(0, min(total - 1, 199))
        params = {"query": query, "limit": 1, "offset": offset}
        try:
            async with session.get(
                api_url, params=params, headers=self._HEADERS, timeout=10
            ) as resp:
                if resp.status != 200:
                    _LOGGER.warning("Chefkoch API status %s on offset fetch", resp.status)
                    return self.json_message("chefkoch api error", status_code=502)
                data = await resp.json(content_type=None)
        except Exception as exc:
            _LOGGER.warning("Chefkoch API fetch (offset) failed: %s", exc)
            return self.json_message("chefkoch unreachable", status_code=502)

        results = data.get("results") or []
        if not results:
            return self.json_message("no recipes found", status_code=404)

        raw = results[0]
        # API may return the recipe directly or nested under a "recipe" key
        meal = raw.get("recipe") or raw

        title = (
            meal.get("title")
            or meal.get("name")
            or meal.get("headline")
            or ""
        )
        site_url = meal.get("siteUrl") or meal.get("url") or ""

        # Image: template URL carries a <format> placeholder
        img_template = meal.get("previewImageUrlTemplate") or meal.get("previewImageUrl") or ""
        _LOGGER.debug("Chefkoch image template: %s", img_template)
        image = (
            img_template.replace("<format>", "crop-960x540")
            if img_template else None
        )

        if not title:
            _LOGGER.warning(
                "Chefkoch: could not extract title. Available keys: %s",
                list(meal.keys()),
            )
            return self.json_message("no recipe title found", status_code=404)

        return self.json({
            "name": title,
            "image": image,
            "url": site_url,
            "source": "Chefkoch",
        })


class MealPlannerSettingsView(MealPlannerBaseView):
    """Return integration options (e.g. language) to the frontend."""

    url = "/api/meal_planner/settings"
    name = "api:meal_planner:settings"

    async def get(self, request: web.Request) -> web.Response:
        entry = self.entry
        lang = entry.options.get("lang", "de") if entry else "de"
        return self.json({"lang": lang})


class MealPlannerStatsView(MealPlannerBaseView):
    """GET /api/meal_planner/stats – aggregated cooking statistics.

    Every dish, eating-out place and order source planned up to today, each
    with how often and when last, so the panel can sort the lists freely.
    """

    url = "/api/meal_planner/stats"
    name = "api:meal_planner:stats"

    async def get(self, request: web.Request) -> web.Response:
        data = self.rt.data
        meal_plan = data.get("meal_plan", {})

        # One tally per section, keyed case-insensitively
        tallies: dict[str, dict[str, dict]] = {"dishes": {}, "eating_out": {}, "order": {}}
        section_of = {
            TYPE_DISH: "dishes", TYPE_CUSTOM: "dishes",
            TYPE_EATING_OUT: "eating_out", TYPE_ORDER: "order",
        }
        totals = {"dishes": 0, "eating_out": 0, "order": 0, "nothing": 0}
        total_days = 0

        today_iso = date.today().isoformat()
        # Statistics reflect what has actually been cooked — skip future-planned days
        for day_iso, entry in meal_plan.items():
            if day_iso > today_iso:
                continue
            total_days += 1
            entry_type = entry.get("type", "")
            if entry_type == TYPE_NOTHING:
                totals["nothing"] += 1
                continue
            section = section_of.get(entry_type)
            if section is None:
                continue
            totals[section] += 1
            name = (entry.get("dish_name") or "").strip()
            if not name:
                continue
            item = tallies[section].setdefault(
                name.lower(), {"name": name, "count": 0, "last_used": day_iso}
            )
            item["count"] += 1
            if day_iso >= item["last_used"]:
                # Show the spelling that was used most recently
                item["last_used"] = day_iso
                item["name"] = name

        def ranked(tally: dict[str, dict]) -> list[dict]:
            # Most often first, ties broken by the more recent date
            return sorted(
                tally.values(), key=lambda i: (i["count"], i["last_used"]), reverse=True
            )

        return self.json({
            "dishes": ranked(tallies["dishes"]),
            "eating_out": ranked(tallies["eating_out"]),
            "order": ranked(tallies["order"]),
            "total_days": total_days,
            "total_cooked": totals["dishes"],
            "total_eating_out": totals["eating_out"],
            "total_order": totals["order"],
            "total_nothing": totals["nothing"],
        })


class MealPlannerHolidaysView(MealPlannerBaseView):
    """GET /api/meal_planner/holidays?from=YYYY-MM-DD&to=YYYY-MM-DD

    Returns {"YYYY-MM-DD": "Holiday Name", ...} for the configured country/state.
    Returns {} when no country is configured or the holidays library is unavailable.
    """

    url = "/api/meal_planner/holidays"
    name = "api:meal_planner:holidays"

    async def get(self, request: web.Request) -> web.Response:
        entry = self.entry
        if entry is None:
            return self.json({})

        country = (entry.options.get("holiday_country") or "").strip()
        state = (entry.options.get("holiday_state") or "").strip()
        if not country:
            return self.json({})

        from_param = request.query.get("from")
        to_param = request.query.get("to")
        try:
            from_date = date.fromisoformat(from_param) if from_param else date.today()
            to_date = date.fromisoformat(to_param) if to_param else from_date + timedelta(days=21)
        except (TypeError, ValueError):
            return self.json({})

        if to_date < from_date or (to_date - from_date).days > 366:
            return self.json({})

        # Compute holidays in executor — the holidays library does some I/O on first import
        result = await self.hass.async_add_executor_job(
            _compute_holidays, country, state, from_date, to_date,
        )
        return self.json(result)


def _compute_holidays(country: str, state: str, from_date: date, to_date: date) -> dict[str, str]:
    """Build a {iso_date: name} mapping for the given range. Safe to call in executor."""
    try:
        import holidays as _holidays_lib
    except ImportError:
        _LOGGER.warning("python-holidays library not available")
        return {}

    years = list(range(from_date.year, to_date.year + 1))
    try:
        kwargs = {"years": years}
        # State only applies for Germany in our supported set
        if country == "DE" and state:
            kwargs["subdiv"] = state
        cal = _holidays_lib.country_holidays(country, **kwargs)
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Failed to load holidays for %s/%s: %s", country, state, err)
        return {}

    result: dict[str, str] = {}
    d = from_date
    while d <= to_date:
        name = cal.get(d)
        if name:
            result[d.isoformat()] = name
        d += timedelta(days=1)
    return result
