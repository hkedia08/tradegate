"""Broker adapter exceptions."""

from __future__ import annotations


class BrokerError(RuntimeError):
    """Base exception for broker adapter errors."""


class LiveEndpointRefusedError(BrokerError):
    """Raised fail-closed when a paper/sandbox adapter is pointed at a live endpoint or LIVE mode."""


class OrderRejectedError(BrokerError):
    """Raised when the broker explicitly rejects an order before acceptance."""


class DuplicateOrderError(OrderRejectedError):
    """Raised when a client_order_id has already been submitted to the broker."""


class UnknownOrderError(BrokerError):
    """Raised when referencing an order ID that does not exist at the broker."""
