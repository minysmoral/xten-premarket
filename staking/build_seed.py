"""Build staking/seed.json: a snapshot of XTEN staking, airdrop and burn events on Arc.

The page (staking/index.html) starts from this snapshot and reads newer blocks
itself, so the snapshot only needs refreshing now and then to keep first visits fast.

Burns are XTEN transfers to the zero address or to 0x...dEaD. Burns made by the CCTP
token minter are transfers to other chains, not supply cuts, and are only summed;
every other burn is listed.

The staking contract serves several pools. Leagues, stakers and history count only the
users' pool (POOL); validator self-stake pools (since 10 Dec 2026) are kept in "vpools".

Usage: python build_seed.py          continue from the existing seed.json
       python build_seed.py --full   rebuild from the first staking block
(public Arc RPC, no keys)
"""
import json, os, re, sys, time, urllib.request, urllib.error

RPC = "https://rpc.mainnet.arc.io"
XTEN = "0x10dedcbc9601aec2a941edbb4d13fca7fc820f38"
STAKING = "0x10dede5c643bb96759edfe6c482ae9ab25588cf1"
POOL = "0x9c6374250ed72d159a6225547637f903626d1b0f"   # the users' pool; validator pools are kept apart
FIRST_VPOOL_BLOCK = 35640355  # first validator pool on the staking contract, 10 Dec 2026 13:57 UTC
DISTRIBUTOR = "0xadf7147200edafeda05c06fcbaf823edb8d5f839"
STAKING_FROM = 33600999      # just before the first staking event (28 Nov 2026)
AIRDROP_FROM = 33400000      # before the distributor was funded (28 Nov 2026)
# XTEN was deployed at block 28342090. totalSupply stayed at exactly 1 000 000 000 until
# block 31056598 and first fell (by 1 XTEN, a CCTP transfer) at 31056599, 13 Nov 2026, so
# the burn scan starts just before that rather than at deployment (~1 300 fewer RPC calls).
BURN_FROM = 31050000
ZERO = "0x0000000000000000000000000000000000000000"
DEAD = "0x000000000000000000000000000000000000dead"
# CCTP token minter on Arc: its burns come in the same transaction as a CCTP MessageSent
# event, i.e. they move XTEN to Ethereum, Arbitrum or Base and are not supply cuts.
CCTP_MINTER = "0xa201f9015204d5578fa811faa84a1870e6a1b563"
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
DEPOSIT = "0xb4df2acd396a7d7e6dbe05eaabef99dc19c288853ac689765e0622ed5cb50a91"
UNSTAKE = "0xc75feb2a14182a6e72c1f9a6ee29e3118f45b4690dfd4e0a6bba3176402f5c72"
POOL_STATE = "0x619f1b9a611cff2a0f36f401ebce186048b0a484379645f4f2ea3ae6e4cdb71a"
# stake moved out of a pool into another (users' pool -> validator pool): topics pool, staker;
# data assets, shares. The target pool logs it as a DEPOSIT.
MOVE = "0xebccf27cd0238eacc20e161efd9421c1ec7f4cf2b919a47795839f644427b9d3"
FIRST_MOVE_BLOCK = 35648765   # first such move, 10 Dec 2026
BUCKET = 1800                # history resolution in blocks (~15 min)
CHUNK = 5000
ANCHOR_STEP = 20000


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


def load_previous(path):
    try:
        with open(path, encoding="utf-8") as f:
            s = json.load(f)
    except (OSError, ValueError):
        return None
    if s.get("v") != 1 or not isinstance(s.get("block"), int) or not s.get("anchors"):
        return None
    if ("vpools" not in s and s["block"] >= FIRST_VPOOL_BLOCK) or (not s.get("moveEvents") and s["block"] >= FIRST_MOVE_BLOCK):
        # built by a version that counted validator pools, or stake moved to them, as users' stake
        print("previous seed mixes validator pools into the users' pool; rebuilding from scratch")
        return None
    return s


def main():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seed.json")
    full = "--full" in sys.argv[1:]
    prev = None if full else load_previous(path)
    head = int(rpc("eth_blockNumber", []), 16) - 5   # stay a few blocks behind the tip
    if prev and prev["block"] >= head:
        print(f"seed already at block {prev['block']}, nothing to do")
        return 0

    if prev:   # continue from the previous snapshot
        start = prev["block"] + 1
        shares = dict(prev["shares"])
        deposits, unstakes = prev["deposits"], prev["unstakes"]
        history, anchors = list(prev["history"]), list(prev["anchors"])
        claims, claimed = prev["claims"], prev["claimed"]
        vpools = json.loads(json.dumps(prev.get("vpools", {})))
        stake_from = claim_from = start
    else:      # full rebuild from the first staking and airdrop blocks
        shares, deposits, unstakes, history, anchors, claims, claimed = {}, 0, 0, [], [], 0, 0.0
        vpools = {}
        stake_from, claim_from = STAKING_FROM, AIRDROP_FROM
    if prev and isinstance(prev.get("burnsBlock"), int):   # older snapshots have no burns yet
        burn_from = prev["burnsBlock"] + 1
        burn_zero, burn_bridge, burn_list = prev["burnZero"], prev["burnBridge"], list(prev["burnList"])
    else:
        burn_from, burn_zero, burn_bridge, burn_list = BURN_FROM, 0.0, 0.0, []

    stake_logs = logs(STAKING, [], stake_from, head)
    claim_logs = logs(XTEN, [TRANSFER, "0x" + "0" * 24 + DISTRIBUTOR[2:]], claim_from, head)
    burn_logs = logs(XTEN, [TRANSFER, None, ["0x" + "0" * 24 + a[2:] for a in (ZERO, DEAD)]], burn_from, head)

    for l in stake_logs:
        t, bn = l["topics"][0], int(l["blockNumber"], 16)
        if t not in (DEPOSIT, UNSTAKE, POOL_STATE, MOVE):
            continue
        pool = "0x" + l["topics"][1][-40:]
        if pool != POOL:   # a validator pool: kept apart from the users' pool
            vp = vpools.setdefault(pool, {"b": bn, "assets": 0.0, "shares": 0.0, "s": {}})
            if t == DEPOSIT:
                a = "0x" + l["topics"][2][-40:]
                vp["s"][a] = round(vp["s"].get(a, 0) + words(l["data"])[1] / 1e18, 6)
            elif t == UNSTAKE:
                a = "0x" + l["topics"][2][-40:]
                vp["s"][a] = round(vp["s"].get(a, 0) - words(l["data"])[0] / 1e18, 6)
            elif t == MOVE:
                a = "0x" + l["topics"][2][-40:]
                vp["s"][a] = round(vp["s"].get(a, 0) - words(l["data"])[1] / 1e18, 6)
            else:
                w = words(l["data"])
                vp["assets"], vp["shares"] = round(w[0] / 1e6, 6), round(w[1] / 1e18, 6)
            continue
        if t == DEPOSIT:
            a = "0x" + l["topics"][2][-40:]
            shares[a] = shares.get(a, 0) + words(l["data"])[1] / 1e18
            deposits += 1
        elif t == MOVE:
            a = "0x" + l["topics"][2][-40:]
            shares[a] = shares.get(a, 0) - words(l["data"])[1] / 1e18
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

    claims += len(claim_logs)
    claimed += sum(int(l["data"], 16) for l in claim_logs) / 1e6

    for l in burn_logs:
        frm, to, amount = "0x" + l["topics"][1][-40:], "0x" + l["topics"][2][-40:], int(l["data"], 16) / 1e6
        if to == ZERO:
            burn_zero += amount
        if frm == CCTP_MINTER and to == ZERO:
            burn_bridge += amount
        else:   # [block, tx, from, XTEN, 1 if sent to 0x...dEaD]
            burn_list.append([int(l["blockNumber"], 16), l["transactionHash"], frm, round(amount, 6), 1 if to == DEAD else 0])

    # block -> time anchors on a 20 000-block grid from the first one, plus one at the snapshot head
    origin = anchors[0][0] if anchors else (history[0][0] if history else STAKING_FROM)
    if len(anchors) > 1 and (anchors[-1][0] - origin) % ANCHOR_STEP:
        anchors.pop()   # the previous snapshot's head anchor, off the grid
    begin = anchors[-1][0] + ANCHOR_STEP if anchors else origin
    for n in range(begin, head, ANCHOR_STEP):
        anchors.append([n, block_ts(n)])
    if anchors[-1][0] != head:
        anchors.append([head, block_ts(head)])

    seed = {
        "v": 1,
        "block": head,
        "ts": anchors[-1][1],
        "anchors": anchors,
        "deposits": deposits,
        "unstakes": unstakes,
        "claims": claims,
        "claimed": round(claimed, 6),
        "shares": {a: round(v, 6) for a, v in sorted(shares.items()) if abs(v) > 1e-9},
        "history": history,
        "vpools": vpools,
        "moveEvents": True,
        "burnsBlock": head,
        "burnZero": round(burn_zero, 6),
        "burnBridge": round(burn_bridge, 6),
        "burnList": burn_list,
    }
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(seed, f, separators=(",", ":"))
    os.replace(tmp, path)
    print(f"seed at block {head} ({'full rebuild' if not prev else 'from block ' + str(stake_from)}): "
          f"{deposits} deposits, {unstakes} unstake requests, {len(seed['shares'])} addresses, "
          f"{len(history)} history points, {len(vpools)} validator pools, {claims} claims, "
          f"burns from block {burn_from}: {burn_bridge:,.2f} XTEN via CCTP, {len(burn_list)} other burns")
    return 0


if __name__ == "__main__":
    sys.exit(main())
