"""Build staking/cbb.json: XTEN and USDC of one Extended account (CBB) and its XTEN stake, from Arc.

Extended publishes the state diff of every batch on Arc: the Extended contract logs BATCH and the
transaction's calldata holds (key, value) pairs of 32 bytes each. An account's balances are leaves
whose key starts with the account's key prefix: one leaf per asset (XTEN = asset 361, USDC collateral
= asset 0). A value holds the amount in its low 8 bytes (two 30-bit halves, signed 60 bits, 6 decimals)
and the asset id little-endian in bytes 17-18. A trade is a batch in which XTEN and USDC move in
opposite directions; price = USDC paid / XTEN received (fees included).

The stake is read from the staking contract: DEPOSIT / MOVE / UNSTAKE with the wallet as staker, valued
at each pool's latest POOL_STATE (total assets / total shares).

The page (staking/index.html) starts from this file and reads newer blocks itself, so the file only
needs refreshing now and then (hourly workflow) to keep first visits fast.

Usage: python build_cbb.py          continue from the existing cbb.json
       python build_cbb.py --full   rebuild from START
(public Arc RPC, no keys)
"""
import json, os, sys, time, datetime
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from build_seed import rpc, logs, words, pool_name, STAKING, DEPOSIT, UNSTAKE, MOVE, POOL_STATE

LABEL = "CBB"
WALLET = "0x49e96e255ba418d08e66c35b588e2f2f3766e1d0"   # shared by its owner; public on purpose (operator 2026-12-19)
ACCOUNT = 0x45f4d                                        # its Extended account
KEY = "007bdf018e639782"                                 # leaf key prefix of that account
EXTENDED = "0x4445aacacc2de174b77b37eb27529ce0b36bc580"
BATCH = "0x33b7d9fc4c4e3429b978557b0747997bee0bff3638f982f9330a743c0601fca7"
EXT_DEPOSIT = "0x0c0146bbc54d30a18a6a43531e980131f3cd5ec2b0cd0ccf6b786b07387dd725"
EXT_WITHDRAW = "0xe412d15270390963eb16b0ce09a58023715f3e545149a0da12e56943ae464f9b"
XTEN_ASSET = 361
START = 34000000          # 29 Nov 2026, before the account's first XTEN
PRICE_MIN, PRICE_MAX = 0.02, 2.0
PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cbb.json")


def amount(v):
    x = int.from_bytes(v[:4], "little") + (int.from_bytes(v[4:8], "little") << 30)
    return (x - (1 << 60) if x >= 1 << 59 else x) / 1e6


def leaves(tx_input):
    """{asset: amount} of the account's leaves in one batch's calldata."""
    d = bytes.fromhex(tx_input[10:])
    n = int.from_bytes(d[32:64], "big")
    d = d[64:64 + n]
    out = {}
    for i in range(32, len(d) - 63, 64):
        if d[i:i + 8].hex() == KEY:
            v = d[i + 32:i + 64]
            out[int.from_bytes(v[17:19], "little")] = amount(v)
    return out


def many(method, params):
    """JSON-RPC batch of up to 8 calls at a time, retried until every call has a result."""
    from build_seed import RPC
    import urllib.request
    out = [None] * len(params)
    todo = list(range(len(params)))
    tries = 0
    while todo:
        part = todo[:8]
        body = json.dumps([{"jsonrpc": "2.0", "id": i, "method": method, "params": params[i]} for i in part]).encode()
        req = urllib.request.Request(RPC, data=body, headers={"Content-Type": "application/json", "User-Agent": "xten-staking-seed"})
        try:
            got = json.load(urllib.request.urlopen(req, timeout=60))
        except Exception:
            got = []
        if isinstance(got, list):
            for x in got:
                if isinstance(x, dict) and x.get("result") is not None:
                    out[x["id"]] = x["result"]
        again = [i for i in part if out[i] is None]
        todo = todo[len(part):] + again
        tries = tries + 1 if again else 0
        if tries > 40:
            raise RuntimeError("batch rpc keeps failing")
        time.sleep(0.4 if not again else min(1 + tries, 10))
    return out


def day(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%d")


def topic(addr_or_int):
    h = addr_or_int[2:] if isinstance(addr_or_int, str) else "%x" % addr_or_int
    return "0x" + h.lower().rjust(64, "0")


def main():
    full = "--full" in sys.argv
    st = None if full or not os.path.exists(PATH) else json.load(open(PATH, encoding="utf-8"))
    if st is None:
        st = {"v": 1, "label": LABEL, "wallet": WALLET, "account": hex(ACCOUNT), "key": KEY,
              "extended": EXTENDED, "batch_topic": BATCH, "block": START - 1, "ts": 0,
              "xten": 0.0, "usdc": 0.0, "changes": [], "days": {}, "flows": [],
              "stake": {"pools": {}, "events": []}}
    head = int(rpc("eth_blockNumber", []), 16) - 2
    lo = st["block"] + 1
    if lo > head:
        print("nothing new"); return
    print(f"scan {lo}..{head}", flush=True)

    # --- Extended account: batches
    batch_logs = logs(EXTENDED, [BATCH], lo, head)
    print("batches", len(batch_logs), flush=True)
    found = []
    for k in range(0, len(batch_logs), 160):      # calldata is ~20-30 KB a batch: parse and drop in parts
        part = batch_logs[k:k + 160]
        for l, t in zip(part, many("eth_getTransactionByHash", [[l["transactionHash"]] for l in part])):
            lv = leaves(t["input"])
            if lv:
                found.append((int(l["blockNumber"], 16), lv))
        if k and k % 1600 == 0:
            print(f"  {k}/{len(batch_logs)} batches read, {len(found)} with the account", flush=True)
    stamps = many("eth_getBlockByNumber", [[hex(b), False] for b, _ in found]) if found else []
    x, u = st["xten"], st["usdc"]
    for (b, lv), blk in zip(found, stamps):
        ts = int(blk["timestamp"], 16)
        nx, nu = lv.get(XTEN_ASSET, x), lv.get(0, u)
        dx, du = round(nx - x, 6), round(nu - u, 6)
        if abs(dx) < 1e-6 and abs(du) < 1e-6:
            continue
        kind, price = "usdc", None
        if abs(dx) >= 1e-6:
            p = -du / dx if abs(du) >= 1e-6 else 0
            if PRICE_MIN < p < PRICE_MAX:
                kind, price = ("buy" if dx > 0 else "sell"), round(p, 6)
                agg = st["days"].setdefault(day(ts), [0.0, 0.0, 0.0, 0.0])
                i = 0 if dx > 0 else 2
                agg[i] = round(agg[i] + abs(dx), 6); agg[i + 1] = round(agg[i + 1] + abs(du), 6)
            else:
                kind = "xten_in" if dx > 0 else "xten_out"
        st["changes"].append([b, ts, round(nx, 6), round(nu, 6), kind, price])
        x, u = nx, nu
    st["xten"], st["usdc"] = round(x, 6), round(u, 6)

    # --- Extended account: deposits and withdrawals (account or wallet in the topics)
    for l in logs(EXTENDED, [[EXT_DEPOSIT, EXT_WITHDRAW]], lo, head):
        dep = l["topics"][0] == EXT_DEPOSIT
        acct = int(l["topics"][2] if dep else l["topics"][1], 16)
        who = None if dep else "0x" + l["topics"][2][-40:]
        if acct != ACCOUNT and who != WALLET:
            continue
        w = words(l["data"])
        st["flows"].append([int(l["blockNumber"], 16), "in" if dep else "out", int(l["topics"][3], 16), w[1] / 1e6])

    # --- Stake
    sk = st["stake"]
    me = topic(WALLET)
    for l in logs(STAKING, [[DEPOSIT, MOVE, UNSTAKE], None, me], lo, head):
        t, pool, w = l["topics"][0], "0x" + l["topics"][1][-40:], words(l["data"])
        p = sk["pools"].setdefault(pool, {"shares": 0.0, "assets": 0.0, "total_assets": 0.0, "total_shares": 0.0, "name": None})
        if t == DEPOSIT:
            ds, kind, amt = w[1] / 1e18, "stake", w[0] / 1e6
        elif t == MOVE:
            ds, kind, amt = -w[1] / 1e18, "move_out", w[0] / 1e6
        else:
            ds, kind, amt = -w[0] / 1e18, "unstake", None
        p["shares"] = round(p["shares"] + ds, 9)
        sk["events"].append([int(l["blockNumber"], 16), kind, pool, amt])
    for pool, p in sk["pools"].items():
        if p.get("name") is None:
            try:
                p["name"] = pool_name(pool)
            except Exception:
                p["name"] = None
        ls = logs(STAKING, [POOL_STATE, topic(pool)], max(lo, head - 200000), head)
        if ls:
            w = words(ls[-1]["data"])
            p["total_assets"], p["total_shares"] = w[0] / 1e6, w[1] / 1e18
        p["assets"] = round(p["shares"] * p["total_assets"] / p["total_shares"], 6) if p["total_shares"] else 0.0

    st["block"] = head
    st["ts"] = int(rpc("eth_getBlockByNumber", [hex(head), False])["timestamp"], 16)
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, separators=(",", ":"))
    os.replace(tmp, PATH)
    print(f"done block {head} xten {st['xten']:,.2f} usdc {st['usdc']:,.2f} changes {len(st['changes'])} "
          f"stake {sum(p['assets'] for p in sk['pools'].values()):,.2f}", flush=True)


if __name__ == "__main__":
    main()
