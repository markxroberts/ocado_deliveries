"""Minimal read-only Ocado web client."""

from __future__ import annotations

from collections import Counter
import logging
import re
import shlex
from typing import Any

import aiohttp

from .const import BASE_URL, GRAPHQL_URL, USER_AGENT
from .models import OcadoOrder, parse_datetime

_LOGGER = logging.getLogger(__name__)

CSRF_RE = re.compile(r'"csrf":\{"token":"([^"]+)"')

UPCOMING_ORDERS_QUERY = r"""
query GetUpcomingOrders {
  ordersUpcoming {
    orderId
    status
    region {
      regionId
      retailerRegionId
    }
    prices {
      total {
        currency
        amount
      }
    }
    recurringOrderDefinition {
      recurringOrderDefinitionId
      name
    }
    editInfo {
      isEditable
      isUnderEdit
      edited
      guaranteedEditableBy
      restrictions {
        description
      }
    }
    slot {
      slotId
      type
      shippingGroupType
      timeWindow {
        start
        end
        timeZone
      }
    }
    delivery {
      __typename
      deliveryMethod
      ... on HomeDelivery {
        destination {
          name
          deliveryDestinationId
        }
        carrier {
          carrierId
          deliveryTrackingMode
        }
        externalLocker {
          externalLockerId
        }
        tracking {
          status
          eta {
            status
            time
            window {
              from
              to
            }
          }
        }
      }
      ... on CollectionPointDelivery {
        destination {
          name
          deliveryDestinationId
        }
      }
    }
  }
}
""".strip()


def _safe_graphql_error_summary(errors: Any) -> str:
    """Return privacy-safe GraphQL error metadata for logs and exceptions."""
    if not isinstance(errors, list):
        return "unknown GraphQL errors"

    details: list[tuple[str, str | None]] = []

    for error in errors:
        if not isinstance(error, dict):
            details.append(("<unknown>", None))
            continue

        raw_path = error.get("path")
        path_parts: list[str] = []
        if isinstance(raw_path, list):
            for part in raw_path:
                if isinstance(part, str):
                    path_parts.append(part)
                elif isinstance(part, int):
                    if path_parts:
                        path_parts[-1] = f"{path_parts[-1]}[]"
                    else:
                        path_parts.append("[]")

        safe_path = ".".join(path_parts) if path_parts else "<unknown>"

        code: str | None = None
        extensions = error.get("extensions")
        if isinstance(extensions, dict):
            raw_code = extensions.get("code")
            if isinstance(raw_code, (str, int)):
                candidate = str(raw_code)
                if re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", candidate):
                    code = candidate

        details.append((safe_path, code))

    counts = Counter(details)
    labels: list[str] = []
    for (path, code), count in counts.most_common(8):
        label = path
        if code:
            label += f" [{code}]"
        if count > 1:
            label += f" x{count}"
        labels.append(label)

    hidden = max(0, len(counts) - len(labels))
    if hidden:
        labels.append(f"+{hidden} other path(s)")

    error_count = len(errors)
    return f"{error_count} GraphQL error{'s' if error_count != 1 else ''}; paths: " + ", ".join(labels)


class OcadoError(Exception):
    """Base Ocado error."""


class OcadoAuthError(OcadoError):
    """The browser session has expired or is invalid."""


class OcadoApiError(OcadoError):
    """Ocado returned an unexpected response."""


class OcadoPartialDataError(OcadoApiError):
    """Ocado returned orders but required fields were incomplete."""

    def __init__(
        self,
        summary: str,
        *,
        raw_order_count: int,
        invalid_order_count: int,
    ) -> None:
        self.summary = summary
        self.raw_order_count = raw_order_count
        self.invalid_order_count = invalid_order_count
        super().__init__(
            f"Ocado returned {raw_order_count} upcoming order(s), but "
            f"{invalid_order_count} had incomplete required data ({summary})"
        )


def _partial_errors_affect_required_data(errors: Any) -> bool:
    """Return whether GraphQL errors affect delivery times or edit deadlines."""
    if not isinstance(errors, list):
        return False

    for error in errors:
        if not isinstance(error, dict):
            continue
        path = error.get("path")
        if not isinstance(path, list):
            continue
        if "slot" in path or "guaranteedEditableBy" in path:
            return True

    return False


def extract_cookie(value: str) -> str:
    """Extract a Cookie value from raw cookie text, request headers or cURL."""
    text = value.strip()
    if not text:
        raise ValueError("empty input")

    # Raw request headers copied from a browser/network inspector.
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("cookie:"):
            cookie = stripped.split(":", 1)[1].strip()
            if cookie:
                return cookie

    # Chrome's "Copy as cURL (bash)" commonly serialises the Cookie header as
    # -b/--cookie instead of -H 'cookie: ...'.  shlex also handles Chrome's
    # backslash-newline formatting safely.
    if text.lstrip().lower().startswith("curl "):
        try:
            args = shlex.split(text, posix=True)
        except ValueError:
            args = []

        idx = 0
        while idx < len(args):
            arg = args[idx]
            lower = arg.lower()

            if lower in ("-b", "--cookie") and idx + 1 < len(args):
                cookie = args[idx + 1].strip()
                if cookie:
                    return cookie
                idx += 2
                continue

            if lower.startswith("--cookie="):
                cookie = arg.split("=", 1)[1].strip()
                if cookie:
                    return cookie

            if lower in ("-h", "--header") and idx + 1 < len(args):
                header = args[idx + 1].strip()
                if header.lower().startswith("cookie:"):
                    cookie = header.split(":", 1)[1].strip()
                    if cookie:
                        return cookie
                idx += 2
                continue

            if lower.startswith("--header="):
                header = arg.split("=", 1)[1].strip()
                if header.lower().startswith("cookie:"):
                    cookie = header.split(":", 1)[1].strip()
                    if cookie:
                        return cookie

            idx += 1

    # Fallback for cURL snippets that do not parse cleanly with shlex.
    curl_match = re.search(
        r"(?:-H|--header)\s+[\"']cookie:\s*([^\"']+)[\"']",
        text,
        flags=re.IGNORECASE,
    )
    if curl_match:
        return curl_match.group(1).strip()

    cookie_arg_match = re.search(
        r"(?:-b|--cookie)\s+[\"']([^\"']+)[\"']",
        text,
        flags=re.IGNORECASE,
    )
    if cookie_arg_match:
        return cookie_arg_match.group(1).strip()

    # Allow the raw Cookie header value itself.
    if "=" in text and ";" in text and "\n" not in text and "\r" not in text:
        return text

    raise ValueError("No Cookie header found")


class OcadoApi:
    """Read-only client for the Ocado website APIs."""

    def __init__(self, session: aiohttp.ClientSession, cookie: str) -> None:
        self._session = session
        self._cookie = cookie
        self._csrf_token: str | None = None

    @property
    def cookie(self) -> str:
        """Return the configured cookie header value."""
        return self._cookie

    def set_cookie(self, cookie: str) -> None:
        """Replace the browser session cookie."""
        self._cookie = cookie
        self._csrf_token = None

    def _base_headers(self) -> dict[str, str]:
        return {
            "Cookie": self._cookie,
            "User-Agent": USER_AGENT,
        }

    async def async_get_csrf_token(self, *, force_refresh: bool = False) -> str:
        """Fetch a fresh CSRF token from Ocado page HTML."""
        if self._csrf_token and not force_refresh:
            return self._csrf_token

        headers = self._base_headers()
        headers["Accept"] = "text/html,application/xhtml+xml"

        try:
            async with self._session.get(
                f"{BASE_URL}/",
                headers=headers,
                allow_redirects=True,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as response:
                if response.status in (401, 403):
                    raise OcadoAuthError(f"Ocado rejected the browser session (HTTP {response.status})")
                if response.status >= 400:
                    raise OcadoApiError(f"Ocado home page returned HTTP {response.status}")
                html = await response.text()
                final_url = str(response.url)
        except aiohttp.ClientError:
            raise

        match = CSRF_RE.search(html)
        if not match:
            if "/login" in final_url:
                raise OcadoAuthError("Ocado browser session has expired")
            raise OcadoAuthError(
                "No CSRF token was found in Ocado page HTML; the browser session may have expired"
            )

        self._csrf_token = match.group(1)
        return self._csrf_token

    async def _async_graphql(
        self, *, retry_csrf: bool = True
    ) -> tuple[dict[str, Any], str | None, bool]:
        token = await self.async_get_csrf_token()
        headers = self._base_headers()
        headers.update(
            {
                "Accept": "application/json",
                "Content-Type": "application/json",
                "x-csrf-token": token,
                "ecom-request-source": "web",
            }
        )
        payload = {
            "operationName": "GetUpcomingOrders",
            "query": UPCOMING_ORDERS_QUERY,
            "variables": {},
        }

        async with self._session.post(
            GRAPHQL_URL,
            headers=headers,
            json=payload,
            timeout=aiohttp.ClientTimeout(total=20),
        ) as response:
            if response.status == 403 and retry_csrf:
                await response.read()
                await self.async_get_csrf_token(force_refresh=True)
                return await self._async_graphql(retry_csrf=False)
            if response.status in (401, 403):
                raise OcadoAuthError(f"Ocado rejected the browser session (HTTP {response.status})")
            if response.status >= 400:
                await response.read()
                raise OcadoApiError(
                    f"Ocado GraphQL returned HTTP {response.status}"
                )
            try:
                data = await response.json(content_type=None)
            except (ValueError, aiohttp.ContentTypeError) as err:
                raise OcadoApiError("Ocado returned a non-JSON GraphQL response") from err

        errors = data.get("errors")
        if errors:
            messages = "; ".join(
                str(item.get("message", ""))
                for item in errors
                if isinstance(item, dict)
            )
            lowered = messages.lower()

            # Authentication failures must never be treated as partial success.
            if "auth" in lowered or "forbidden" in lowered or "csrf" in lowered:
                raise OcadoAuthError("Ocado GraphQL authentication failed")

            error_summary = _safe_graphql_error_summary(errors)
            required_data_affected = _partial_errors_affect_required_data(errors)
            response_data = data.get("data")
            raw_orders = (
                response_data.get("ordersUpcoming")
                if isinstance(response_data, dict)
                else None
            )

            # GraphQL may return useful data alongside errors from optional
            # fields/resolvers. Keep the valid upcoming-order list rather than
            # making every entity unavailable, but log only privacy-safe error
            # metadata so a broken field can be identified.
            if isinstance(raw_orders, list):
                _LOGGER.warning(
                    "Ocado GraphQL returned partial data (%s); "
                    "using the available upcoming-order data",
                    error_summary,
                )
                return data, error_summary, required_data_affected

            raise OcadoApiError(f"Ocado GraphQL returned {error_summary}")

        return data, None, False

    async def async_get_upcoming_orders(self) -> list[OcadoOrder]:
        """Return Ocado's upcoming orders."""
        result, partial_error_summary, required_data_affected = await self._async_graphql()
        raw_orders = result.get("data", {}).get("ordersUpcoming")
        if raw_orders is None:
            raise OcadoApiError("Ocado response did not contain ordersUpcoming")
        if not isinstance(raw_orders, list):
            raise OcadoApiError("Ocado returned an invalid ordersUpcoming value")

        orders: list[OcadoOrder] = []
        invalid_required_count = 0
        for raw in raw_orders:
            if not isinstance(raw, dict):
                invalid_required_count += 1
                continue

            slot = raw.get("slot") or {}
            time_window = slot.get("timeWindow") or {}
            start = parse_datetime(time_window.get("start"))
            end = parse_datetime(time_window.get("end"))
            if start is None or end is None or end <= start:
                invalid_required_count += 1
                continue

            prices = raw.get("prices") or {}
            total = prices.get("total") or {}
            amount = total.get("amount")
            try:
                total_amount = float(amount) if amount is not None else None
            except (TypeError, ValueError):
                total_amount = None

            edit_info = raw.get("editInfo") or {}
            delivery = raw.get("delivery") or {}
            destination = delivery.get("destination") or {}
            recurring = raw.get("recurringOrderDefinition") or {}
            tracking = delivery.get("tracking") or {}
            eta = tracking.get("eta") or {}
            eta_window = eta.get("window") or {}

            orders.append(
                OcadoOrder(
                    order_id=str(raw.get("orderId", "")),
                    status=raw.get("status"),
                    start=start,
                    end=end,
                    time_zone=time_window.get("timeZone"),
                    total_amount=total_amount,
                    currency=total.get("currency"),
                    is_editable=bool(edit_info.get("isEditable")),
                    edit_deadline=parse_datetime(edit_info.get("guaranteedEditableBy")),
                    delivery_method=delivery.get("deliveryMethod"),
                    destination_name=destination.get("name"),
                    recurring_name=recurring.get("name"),
                    tracking_status=tracking.get("status"),
                    eta_status=eta.get("status"),
                    eta_time=parse_datetime(eta.get("time")),
                    eta_from=parse_datetime(eta_window.get("from")),
                    eta_to=parse_datetime(eta_window.get("to")),
                )
            )

        if partial_error_summary and (
            required_data_affected or invalid_required_count > 0
        ):
            raise OcadoPartialDataError(
                partial_error_summary,
                raw_order_count=len(raw_orders),
                invalid_order_count=max(invalid_required_count, 1),
            )

        orders.sort(key=lambda order: order.start)
        return orders
