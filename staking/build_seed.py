"""Build staking/seed.json: a snapshot of XTEN staking and airdrop events on Arc.

The page (staking/index.html) starts from this snapshot and reads newer blocks
itself, so the snapshot only needs refreshing now and then to keep first visits fast.

Usage: python build_seed.py   (public Arc RPC, no keys)
"""
import json, os, re, sys, time, urllib.request, urllib.error

RPC = "https://rpc.mainnet.arc.io"
XTEN = "0x10dedcbc9601aec2a941edbb4d13fca7fc820f38"
STAKING = "0x10dede5c643bb96759edfe6c482ae9ab25588cf1"
DISTRIBUTOR = "0xadf7147200edafeda05c06fcbaf823edb8d5f839"
STAKING_FROM = 33600999      # just before the first staking event (28 Nov 2026)
AIRDROP_FROM = 33400000      # before the distributor was funded (28 Nov 2026)
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
DEPOSIT = "0xb4df2acd396a7d7e6dbe05eaabef99dc19c288853ac689765e0622ed5cb50a91"
UNSTAKE = "0xc75feb2a14182a6e72c1f9a6ee29e3118f45b4690dfd4e0a6bba3176402f5c72"
POOL_STATE = "0x619f1b9a611cff2a0f36f401ebce186048b0a484379645f4f2ea3ae6e4cdb71a"
BUCKET = 1800                # history resolution in blocks (~15 min)
CHUNK = 5000


def rpc(method, params):
    last = None
    for attempt in range(8):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        req = urllib.request.Request(RPC, data=body, headers={"Content-Type": "application/json", "User-Agent": "xten-staking-seed"})
        try:
            r = json.load(urllib.request.urlopen(req, timeout=60))
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            last = repr(e); time.sleep(2 * (attempt + 1)); continue
        if "error" in r:
            raise RuntimeError(r["error"])
        return r["result"]
    raise RuntimeError("rpc failed: " + str(last))


def logs(address, topics, start, end):
    out, b = [], start
    while b <= end:
        e = min(b + CHUNK - 1, end)
        while True:
            try:
                out += rpc("eth_getLogs", [{"address": address, "topics": topics, "fromBlock": hex(b), "toBlock": hex(e)}])
                break
            except RuntimeError as ex:
                m = re.search(r"range (\d+)-(\d+)", str(ex))
                if not m:
                    raise
                e = int(m.group(2))
        b = e + 1
        time.sleep(0.12)
    out.sort(key=lambda l: (int(l["blockNumber"], 16), int(l["logIndex"], 16)))
    return out


def words(data):
    h = data[2:]
    return [int(h[i:i + 64], 16) for i in range(0, len(h), 64)]


def block_ts(n):
    return int(rpc("eth_getBlockByNumber", [hex(n), False])["timestamp"], 16)


def main():
    head = int(rpc("eth_blockNumber", []), 16) - 5   # stay a few blocks behind the tip
    stake_logs = logs(STAKING, [], STAKING_FROM, head)
    claim_logs = logs(XTEN, [TRANSFER, "0x" + "0" * 24 + DISTRIBUTOR[2:]], AIRDROP_FROM, head)

    shares, deposits, unstakes, history = {}, 0, 0, []
    for l in stake_logs:
        t, bn = l["topics"][0], int(l["blockNumber"], 16)
        if t == DEPOSIT:
            a = "0x" + l["topics"][2][-40:]
            shares[a] = shares.get(a, 0) + words(l["data"])[1] / 1e18
            deposits += 1
        elif t == UNSTAKE:
            a = "0x" + l["topics"][2][-40:]
            shares[a] = shares.get(a, 0) - words(l["data"])[0] / 1e18
            unstakes += 1
        elif t == POOL_STATE:
            w = words(l["data"])
            stakers = sum(1 for v in shares.values() if v > 1e-6)
            point = [bn, round(w[0] / 1e6, 6), round(w[1] / 1e18, 6), stakers]
            if history and history[-1][0] // BUCKET == bn // BUCKET:
                history[-1] = point
            else:
                history.append(point)

    claimed = sum(int(l["data"], 16) for l in claim_logs) / 1e6
    first = history[0][0] if history else STAKING_FROM
    marks = list(range(first, head, 20000)) + [head]
    anchors = [[n, block_ts(n)] for n in marks]

    seed = {
        "v": 1,
        "block": head,
        "ts": anchors[-1][1],
        "anchors": anchors,
        "deposits": deposits,
        "unstakes": unstakes,
        "claims": len(claim_logs),
        "claimed": round(claimed, 6),
        "shares": {a: round(v, 6) for a, v in sorted(shares.items()) if abs(v) > 1e-9},
        "history": history,
    }
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seed.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(seed, f, separators=(",", ":"))
    os.replace(tmp, path)
    print(f"seed at block {head}: {deposits} deposits, {unstakes} unstake requests, "
          f"{len(seed['shares'])} addresses, {len(history)} history points, {len(claim_logs)} claims")


if __name__ == "__main__":
    sys.exit(main())
