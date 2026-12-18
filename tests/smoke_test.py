"""Synthetic smoke test: drive main.py's Bot through a fake harness stream."""
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

MINT1 = "So11111111111111111111111111111111111111112"
MINT2 = "4Nd1mBQtrMJVYVf1fCMD9kNTLBMBcbW7FnBFTX3dDvYm"
BUYER_A = "A" * 44
BUYER_B = "B" * 44
BUYER_C = "C" * 44

CAPITAL = 10_000_000_000


def trade(mint, slot, side, lam, who):
    return {
        "event": "TradeEvent",
        "mint": mint,
        "slot": slot,
        "side": side,
        "quote_amount_lamports": str(lam),
        "buyer": who,
        "virtual_token_reserves": str(10**15),
        "virtual_quote_reserves": str(30 * 10**9 + lam),
        "real_token_reserves": str(10**15),
        "real_quote_reserves": str(6 * 10**9),
    }


def batch(seq, slot, events, marks=(), fills=()):
    return {
        "type": "batch",
        "seq": seq,
        "slot": slot,
        "events": list(events),
        "marks": list(marks),
        "fills": list(fills),
        "account": {"cash_lamports": str(CAPITAL), "positions": []},
    }


def main():
    hello = {
        "type": "hello",
        "protocol": "agent-fun/replay/v2",
        "seed": "1",
        "capital": {"lamports": str(CAPITAL)},
        "fees": {"base_fee_lamports": "5000", "priority_fee_lamports": "10000"},
        "caps": {
            "max_open_positions": 10,
            "max_orders_per_batch": 4,
            "max_order_bps_of_real_reserve": 1000,
        },
    }
    lines = [json.dumps(hello)]
    # warm-up: 30 buy trades on MINT1 across 150 slots, mixed buyers
    for i in range(30):
        slot = 10 + i * 5
        who = (BUYER_A, BUYER_B, BUYER_C)[i % 3]
        lines.append(json.dumps(batch(i, slot, [trade(MINT1, slot, "buy", 300_000_000, who)])))
    lines.append(json.dumps({"type": "done", "seq": 999,
                             "account": {"cash_lamports": str(CAPITAL), "positions": []}}))
    proc = subprocess.run(
        [sys.executable, "-P", "-s", os.path.join(HERE, "..", "main.py")],
        input="\n".join(lines) + "\n",
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, f"exit={proc.returncode}\nstderr:\n{proc.stderr}"
    replies = [json.loads(l) for l in proc.stdout.splitlines() if l.strip()]
    assert len(replies) == 30, f"expected 30 replies, got {len(replies)}"
    assert replies[0]["type"] == "reply" and replies[0]["seq"] == 0
    # somewhere after maturity the bot should send a buy on MINT1
    buys = [o for r in replies for o in r["orders"] if o["side"] == "buy"]
    assert buys, "bot never bought"
    assert all(o["mint"] in (MINT1, MINT2) for o in buys)
    # determinism: run again, byte-identical stdout
    proc2 = subprocess.run(
        [sys.executable, "-P", "-s", os.path.join(HERE, "..", "main.py")],
        input="\n".join(lines) + "\n",
        capture_output=True, text=True, timeout=60,
    )
    assert proc2.returncode == 0
    assert proc.stdout == proc2.stdout, "nondeterministic output"
    print("SMOKE OK:", len(replies), "replies,", len(buys), "buys")


if __name__ == "__main__":
    main()
