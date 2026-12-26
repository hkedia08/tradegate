"""Exact share quantities: whole shares (``int``) or fractional shares (``Decimal``)."""

from __future__ import annotations

from decimal import ROUND_FLOOR, Decimal, InvalidOperation, localcontext
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import Instrument

Quantity = int | Decimal
DEFAULT_QTY_STEP = Decimal("0.000001")
MAX_QTY_DECIMALS = 9


def as_quantity(value: object) -> Quantity:
    """Normalize an int, Decimal, decimal string, or float into a ``Quantity``.

    Integral values always normalize to ``int``; genuinely fractional values
    normalize to ``Decimal`` with at most ``MAX_QTY_DECIMALS`` decimal places.
    Never round an order or fill into a different tradeable quantity.
    """
    if isinstance(value, bool):
        raise TypeError("a quantity cannot be a bool")
    if isinstance(value, int):
        return value
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, float):
        number = Decimal(repr(value))
    elif isinstance(value, str):
        try:
            number = Decimal(value.strip())
        except InvalidOperation as exc:
            raise ValueError(f"not a quantity: {value!r}") from exc
    else:
        raise TypeError(f"not a quantity: {value!r} ({type(value).__name__})")
    if not number.is_finite():
        raise ValueError(f"quantity must be finite, got {value!r}")
    if number and number.adjusted() >= 28:
        raise ValueError("quantity is outside the supported range")
    if number == number.to_integral_value():
        return int(number)
    with localcontext(prec=max(28, len(number.as_tuple().digits))):
        number = number.normalize()
    exponent = number.as_tuple().exponent
    if isinstance(exponent, int) and -exponent > MAX_QTY_DECIMALS:
        raise ValueError(f"quantity allows at most {MAX_QTY_DECIMALS} decimal places")
    return number


def quantity_text(value: Quantity) -> str:
    """Plain decimal text without scientific notation."""
    if isinstance(value, int):
        return str(value)
    return format(value, "f")


def quantity_json(value: Quantity) -> int | str:
    """JSON representation: ints for whole shares, decimal strings for fractions."""
    return value if isinstance(value, int) else quantity_text(value)


def is_fractional(value: Quantity) -> bool:
    return not isinstance(as_quantity(value), int)


def step_of(instrument: Instrument) -> Decimal:
    """Smallest tradeable increment: ``qty_step`` if fractionable, else ``lot_size``."""
    if instrument.fractionable:
        return instrument.qty_step
    return Decimal(max(1, instrument.lot_size))


def floor_quantity(raw: Quantity, instrument: Instrument) -> Quantity:
    """Round ``raw`` down to the instrument's tradeable increment."""
    step = step_of(instrument)
    steps = (Decimal(raw) / step).to_integral_value(rounding=ROUND_FLOOR)
    return as_quantity(steps * step)


def is_valid_quantity(value: Quantity, instrument: Instrument) -> bool:
    """Return True iff ``value`` is positive and an exact multiple of the tradeable step."""
    if value <= 0:
        return False
    step = step_of(instrument)
    if instrument.fractionable and not supported_step(step):
        return False
    with localcontext(prec=48):
        return Decimal(value) % step == 0


def supported_step(step: Decimal) -> bool:
    return step == step.quantize(Decimal(1).scaleb(-MAX_QTY_DECIMALS))


def format_quantity(value: object, *, group: bool = False) -> str:
    """Human-readable quantity string without scientific notation."""
    try:
        q = as_quantity(value)
    except (TypeError, ValueError):
        return "-"
    if isinstance(q, int):
        return f"{q:,}" if group else str(q)
    whole, _, frac = quantity_text(q).partition(".")
    sign = "-" if whole.startswith("-") else ""
    whole = whole.lstrip("-")
    body = f"{int(whole):,}" if group else whole
    return f"{sign}{body}.{frac}"
