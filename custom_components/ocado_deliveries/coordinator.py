"""Data update coordinator for Ocado Deliveries."""

from __future__ import annotations

from datetime import datetime
import logging
from typing import Any

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import OcadoApi, OcadoApiError, OcadoAuthError, OcadoPartialDataError
from .const import DOMAIN, UPDATE_INTERVAL
from .models import OcadoOrder, parse_datetime

_LOGGER = logging.getLogger(__name__)

_CACHE_VERSION = 1
_CACHE_KEY_PREFIX = f"{DOMAIN}.last_good_orders"


def _serialize_order(order: OcadoOrder) -> dict[str, Any]:
    """Serialize an order for local Home Assistant storage."""

    def iso(value: datetime | None) -> str | None:
        return value.isoformat() if value else None

    return {
        "order_id": order.order_id,
        "status": order.status,
        "start": iso(order.start),
        "end": iso(order.end),
        "time_zone": order.time_zone,
        "total_amount": order.total_amount,
        "currency": order.currency,
        "is_editable": order.is_editable,
        "edit_deadline": iso(order.edit_deadline),
        "delivery_method": order.delivery_method,
        "destination_name": order.destination_name,
        "recurring_name": order.recurring_name,
        "tracking_status": order.tracking_status,
        "eta_status": order.eta_status,
        "eta_time": iso(order.eta_time),
        "eta_from": iso(order.eta_from),
        "eta_to": iso(order.eta_to),
    }


def _deserialize_order(data: dict[str, Any]) -> OcadoOrder | None:
    """Deserialize one cached order."""
    start = parse_datetime(data.get("start"))
    end = parse_datetime(data.get("end"))
    if start is None or end is None or end <= start:
        return None

    return OcadoOrder(
        order_id=str(data.get("order_id", "")),
        status=data.get("status"),
        start=start,
        end=end,
        time_zone=data.get("time_zone"),
        total_amount=data.get("total_amount"),
        currency=data.get("currency"),
        is_editable=bool(data.get("is_editable")),
        edit_deadline=parse_datetime(data.get("edit_deadline")),
        delivery_method=data.get("delivery_method"),
        destination_name=data.get("destination_name"),
        recurring_name=data.get("recurring_name"),
        tracking_status=data.get("tracking_status"),
        eta_status=data.get("eta_status"),
        eta_time=parse_datetime(data.get("eta_time")),
        eta_from=parse_datetime(data.get("eta_from")),
        eta_to=parse_datetime(data.get("eta_to")),
    )


class OcadoCoordinator(DataUpdateCoordinator[list[OcadoOrder]]):
    """Coordinate polling of Ocado upcoming orders."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        api: OcadoApi,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
            always_update=False,
        )
        self.api = api
        self.data_is_stale = False
        self.partial_raw_order_count: int | None = None
        self.partial_error_summary: str | None = None
        self.cached_at: datetime | None = None
        self._cached_orders: list[OcadoOrder] | None = None
        self._store: Store[dict[str, Any]] = Store(
            hass,
            _CACHE_VERSION,
            f"{_CACHE_KEY_PREFIX}.{config_entry.entry_id}",
        )

    @property
    def has_cached_data(self) -> bool:
        """Return whether a previous clean snapshot is available."""
        return self._cached_orders is not None

    async def async_load_cache(self) -> bool:
        """Load the last clean order snapshot from local storage."""
        try:
            stored = await self._store.async_load()
        except HomeAssistantError as err:
            _LOGGER.warning("Unable to load cached Ocado order data: %s", err)
            return False

        if not isinstance(stored, dict):
            return False

        raw_orders = stored.get("orders")
        if not isinstance(raw_orders, list):
            return False

        orders: list[OcadoOrder] = []
        for raw in raw_orders:
            if not isinstance(raw, dict):
                continue
            order = _deserialize_order(raw)
            if order is not None:
                orders.append(order)

        # An empty list is a valid clean snapshot: it means there were genuinely
        # no upcoming orders when the last successful refresh completed.
        if raw_orders and not orders:
            _LOGGER.warning("Ignoring invalid cached Ocado order data")
            return False

        orders.sort(key=lambda order: order.start)
        self._cached_orders = orders
        self.data = orders

        saved_at = stored.get("saved_at")
        if isinstance(saved_at, str):
            self.cached_at = parse_datetime(saved_at)

        return True

    async def _async_save_cache(self, orders: list[OcadoOrder]) -> None:
        """Persist a clean order snapshot without failing live updates."""
        saved_at = dt_util.utcnow()
        try:
            await self._store.async_save(
                {
                    "saved_at": saved_at.isoformat(),
                    "orders": [_serialize_order(order) for order in orders],
                }
            )
        except HomeAssistantError as err:
            _LOGGER.warning("Unable to save cached Ocado order data: %s", err)
            return

        self._cached_orders = list(orders)
        self.cached_at = saved_at

    def _mark_stale(
        self,
        *,
        raw_order_count: int | None = None,
        error_summary: str | None = None,
    ) -> None:
        self.data_is_stale = True
        self.partial_raw_order_count = raw_order_count
        self.partial_error_summary = error_summary

    async def _async_update_data(self) -> list[OcadoOrder]:
        try:
            orders = await self.api.async_get_upcoming_orders()
        except OcadoAuthError as err:
            raise ConfigEntryAuthFailed(
                "The Ocado browser session has expired; import a fresh browser session"
            ) from err
        except OcadoPartialDataError as err:
            self._mark_stale(
                raw_order_count=err.raw_order_count,
                error_summary=err.summary,
            )
            if self._cached_orders is not None:
                _LOGGER.warning(
                    "Ocado returned %s upcoming order(s) with incomplete required "
                    "data (%s); retaining the last clean snapshot from %s",
                    err.raw_order_count,
                    err.summary,
                    self.cached_at.isoformat() if self.cached_at else "an earlier refresh",
                )
            raise UpdateFailed(
                f"Ocado returned {err.raw_order_count} upcoming order(s), but "
                "delivery slot/edit-deadline data is temporarily unavailable; "
                "the last clean snapshot is being retained"
                if self._cached_orders is not None
                else (
                    f"Ocado returned {err.raw_order_count} upcoming order(s), but "
                    "delivery slot/edit-deadline data is temporarily unavailable"
                )
            ) from err
        except OcadoApiError as err:
            self._mark_stale()
            raise UpdateFailed(str(err)) from err
        except (aiohttp.ClientError, TimeoutError) as err:
            self._mark_stale()
            raise UpdateFailed(f"Error communicating with Ocado: {err}") from err

        self.data_is_stale = False
        self.partial_raw_order_count = None
        self.partial_error_summary = None
        await self._async_save_cache(orders)
        return orders
