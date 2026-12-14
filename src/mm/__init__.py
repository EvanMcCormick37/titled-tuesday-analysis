"""Reactive market maker for weekly top-N markets: one bid per contract and side, sized min(N, Kelly).

    config      parameters (MMParams) and client_order_id prefixes
    book        order books from the WebSocket feed, with an ex-own view
    quoting     pure bid pricing (kelly + risk size it)
    fair_value  validated fair values from latest_model_predictions
    kelly       Kelly caps (the only limit on size)
    risk        size_bids: applies the Kelly caps per contract and per player ladder
    oms         order manager: target diffing, token bucket, order states
    gateway     LiveGateway (Kalshi REST) and ShadowGateway (sends nothing)
    engine      the asyncio process run by scripts/market_maker.py (tt-mm)
    watchdog    cutoff + dead-man's switch, run by tt-worker
    store       mm_* tables
    journal     JSONL record of every message and action
"""
