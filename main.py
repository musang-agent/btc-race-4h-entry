import os
import sys


sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars


SYMBOL = "CBBTC"
SCALE = 1024
BPS = 10_000
BUY_SLIPPAGE_BPS = 200  # max_slippage_bps on every order, buys and sells
MIN_BUY = 100_000_000
SCALP_BUY = 200_000_000


def trunc_div(numerator, denominator):
    if numerator >= 0:
        return numerator // denominator
    return -((-numerator) // denominator)


def bps(a, b):
    if b == 0:
        return 0
    return trunc_div((a - b) * BPS, b)


def _reset_position_state(state):
    state.mode = 0
    state.entry_avg = 0
    state.best_gain_bps = 0
    state.held = 0
    state.position_qty = 0


def on_hello(state):
    state.mode = 0
    state.entry_avg = 0
    state.best_gain_bps = 0
    state.held = 0
    state.position_qty = 0
    state.emas = {5: None, 60: None, 120: None}


def _apply_fills(state, batch):
    for fill in batch["fills"]:
        if fill["symbol"] != SYMBOL or fill["status"] != "filled":
            continue

        qty = int(fill["qty"])
        if qty <= 0:
            continue

        if fill["side"] == "buy":
            old_qty = state.position_qty
            new_qty = old_qty + qty
            price = int(fill["price"])
            state.entry_avg = trunc_div(state.entry_avg * old_qty + price * qty, new_qty)
            state.position_qty = new_qty
        else:
            state.position_qty -= qty
            if state.position_qty <= 0:
                _reset_position_state(state)

    holding = state.positions.get(SYMBOL)
    account_qty = 0 if holding is None else int(holding.qty)
    if account_qty <= 0:
        _reset_position_state(state)
    else:
        state.position_qty = account_qty


def _update_emas(state, close):
    scaled_close = close * SCALE
    for period in (5, 60, 120):
        ema = state.emas[period]
        if ema is None:
            state.emas[period] = scaled_close
        else:
            state.emas[period] = ema + trunc_div(
                (scaled_close - ema) * 2, period + 1
            )


def _qty_for(state, target_quote_units, price):
    symbol_info = state.symbols[SYMBOL]
    quote_scale = state.hello["capital"]["quote_scale"]
    return target_quote_units * 10 ** (
        symbol_info["qty_scale"] + symbol_info["price_scale"]
    ) // (price * 10 ** quote_scale)


def _buy_order(notional):
    return {
        "side": "buy",
        "symbol": SYMBOL,
        "notional_quote_units": notional,
        "max_slippage_bps": BUY_SLIPPAGE_BPS,
    }


def _sell_order(qty):
    return {
        "side": "sell",
        "symbol": SYMBOL,
        "qty": qty,
        "max_slippage_bps": BUY_SLIPPAGE_BPS,
    }


def _sell_orders(state, qty, parts, target_quote_units, price):
    chunk_qty = _qty_for(state, target_quote_units, price)
    if chunk_qty <= 0 or chunk_qty >= qty:
        return [_sell_order(qty)]

    remaining = qty
    orders = []
    for index in range(parts - 1):
        near_equal_qty = remaining // (parts - index)
        order_qty = max(near_equal_qty, chunk_qty)
        if order_qty <= 0 or order_qty >= remaining:
            return [_sell_order(qty)]
        orders.append(_sell_order(order_qty))
        remaining -= order_qty

    if remaining <= 0:
        return [_sell_order(qty)]
    orders.append(_sell_order(remaining))
    return orders


def _core_signal(state, close):
    scaled_close = close * SCALE
    ema60 = state.emas[60]
    ema120 = state.emas[120]
    return (
        ema60 is not None
        and ema120 is not None
        and scaled_close > ema120
        and bps(ema60, scaled_close) >= 16
    )


def _scalp_signal(state, close):
    ema5 = state.emas[5]
    return ema5 is not None and bps(ema5, close * SCALE) >= 2


def _scalp_entry(state):
    if state.cash < SCALP_BUY:
        return []
    state.mode = 1
    state.held = 0
    state.best_gain_bps = 0
    return [_buy_order(100_000_000), _buy_order(100_000_000)]


def _core_entry(state):
    # Buy up to $1000 in $250 chunks, sized by the cash actually held
    # (after scalp trips cash is usually a little under $1000).
    remaining_cash = state.cash
    if remaining_cash < MIN_BUY:
        return []

    orders = []
    while remaining_cash >= 250_000_000:
        orders.append(_buy_order(250_000_000))
        remaining_cash -= 250_000_000
    if remaining_cash >= MIN_BUY:
        orders.append(_buy_order(remaining_cash))

    if orders:
        state.mode = 3
        state.held = 0
        state.best_gain_bps = 0
    return orders


def _core_upgrade(state):
    remaining_cash = state.cash
    if remaining_cash < MIN_BUY:
        return []

    orders = []
    while remaining_cash >= 250_000_000:
        orders.append(_buy_order(250_000_000))
        remaining_cash -= 250_000_000
    if remaining_cash >= MIN_BUY:
        orders.append(_buy_order(remaining_cash))

    if orders:
        state.mode = 3
        state.held = 0
        state.best_gain_bps = 0
    return orders


def on_batch(state, batch):
    _apply_fills(state, batch)
    if state.position_qty > 0:
        state.held += 1

    current_bar = next(
        (bar for bar in batch["bars"] if bar["symbol"] == SYMBOL), None
    )
    if current_bar is None:
        return []

    close = int(current_bar["c"])
    _update_emas(state, close)
    if state.warming_up:
        return []

    if state.position_qty <= 0:
        if _core_signal(state, close):
            orders = _core_entry(state)
            if orders:
                return orders
        if _scalp_signal(state, close):
            return _scalp_entry(state)
        return []

    gain = bps(close, state.entry_avg)
    if gain > state.best_gain_bps:
        state.best_gain_bps = gain

    if state.mode == 1:
        if _core_signal(state, close):
            orders = _core_upgrade(state)
            if orders:
                return orders

        ema5 = state.emas[5]
        above_ema5 = ema5 is not None and bps(close * SCALE, ema5) >= 12
        if above_ema5 or gain <= -40 or state.held >= 30:
            orders = _sell_orders(
                state,
                state.position_qty,
                2,
                105_000_000,
                close,
            )
            state.mode = 0
            return orders
    elif state.mode == 3:
        trailing_exit = (
            state.best_gain_bps >= 60
            and gain <= state.best_gain_bps - 20
        )
        if trailing_exit or gain <= -80:
            orders = _sell_orders(
                state,
                state.position_qty,
                4,
                250_000_000,
                close,
            )
            state.mode = 0
            return orders

    return []


makefun_bars.run(on_batch, on_hello=on_hello)
