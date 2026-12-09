#!/usr/bin/env python3
"""Open Bridge Tracer: follow a cross-chain transfer using only public bridge APIs.

Give it a transaction hash (or, for some bridges, an address) and it asks each
bridge's own public, keyless API where the funds went: the source transaction,
the destination transaction, the sender, the recipient and the amounts.

    python bridge_tracer.py 0x73a59a12...            # try every bridge
    python bridge_tracer.py -p garden 0x73a59a12...  # one bridge
    python bridge_tracer.py -p across -j HASH1 HASH2 # JSON output

Requires Python 3.9+ and `requests`. No API keys, except optional RELAY_API_KEY.
Each bridge's API is run by that bridge; results are only as good as its data.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from decimal import Decimal

import requests

__version__ = "0.1.0"
TIMEOUT = 20
HEADERS = {"User-Agent": f"open-bridge-tracer/{__version__}", "Accept": "application/json"}

HEX64 = re.compile(r"^(?:0x)?[0-9a-fA-F]{64}$")
EVM_ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")

# EVM chain IDs (Across, Symbiosis, deBridge and others use these).
EVM_CHAINS = {
    1: "Ethereum", 10: "Optimism", 56: "BNB Chain", 100: "Gnosis", 130: "Unichain",
    137: "Polygon", 146: "Sonic", 232: "Lens", 324: "zkSync Era", 480: "World Chain",
    999: "HyperEVM", 1135: "Lisk", 1868: "Soneium", 5000: "Mantle", 8453: "Base",
    9745: "Plasma", 34443: "Mode", 42161: "Arbitrum", 43114: "Avalanche",
    57073: "Ink", 59144: "Linea", 81457: "Blast", 534352: "Scroll", 7777777: "Zora",
    728126428: "Tron", 34268394551451: "Solana",
}
DEBRIDGE_CHAINS = {7565164: "Solana", 100000001: "Neon", 100000002: "Gnosis",
                   100000003: "Lightlink", 100000004: "Metis", 100000005: "Bitrock",
                   100000014: "Sonic", 100000020: "HyperEVM"}
# Mayan reports Wormhole chain IDs.
WORMHOLE_CHAINS = {1: "Solana", 2: "Ethereum", 4: "BNB Chain", 5: "Polygon",
                   6: "Avalanche", 23: "Arbitrum", 24: "Optimism", 30: "Base",
                   38: "Linea", 44: "Unichain", 47: "HyperEVM", 65000: "HyperCore"}
CCTP_DOMAINS = {0: "Ethereum", 1: "Avalanche", 2: "Optimism", 3: "Arbitrum", 4: "Noble",
                5: "Solana", 6: "Base", 7: "Polygon PoS", 10: "Unichain", 11: "Linea",
                13: "Sonic", 14: "World Chain", 16: "Sei", 17: "BNB Chain", 19: "HyperEVM",
                21: "Ink", 22: "Plume"}
# Base-unit decimals for assets whose APIs return integers without decimals.
DECIMALS = {"btc": 8, "eth": 18, "sol": 9, "usdc": 6, "usdt": 6, "dot": 10, "flip": 18,
            "arbeth": 18, "arbusdc": 6, "solusdc": 6, "hubdot": 10, "hubusdc": 6,
            "hubusdt": 6, "trx": 6, "hype": 8, "spxs": 8, "pump": 8}


@dataclass
class Transfer:
    """One bridge transfer, normalized across providers."""
    bridge: str
    status: str = ""
    source_chain: str = ""
    source_tx: str = ""
    sender: str = ""
    destination_chain: str = ""
    destination_tx: str = ""
    recipient: str = ""
    amount_in: str = ""
    amount_out: str = ""
    refund_tx: str = ""
    order_id: str = ""
    explorer_url: str = ""
    source_api: str = ""
    raw: dict = field(default_factory=dict, repr=False)


class LookupError_(Exception):
    """A provider API was unreachable or answered with an error (not 'not found')."""


# --------------------------------------------------------------------------- helpers
def _get(session, url, **params):
    try:
        r = session.get(url, params=params or None, headers=HEADERS, timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise LookupError_(f"{url.split('/')[2]} unreachable: {type(exc).__name__}") from exc
    return r


def _post(session, url, body):
    try:
        return session.post(url, json=body, headers=HEADERS, timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise LookupError_(f"{url.split('/')[2]} unreachable: {type(exc).__name__}") from exc


def _json(r, what):
    try:
        return r.json()
    except ValueError as exc:
        raise LookupError_(f"{what} returned invalid JSON (HTTP {r.status_code})") from exc


def human(amount, decimals, symbol=""):
    """Format an integer base-unit amount; keep base units if decimals are unknown."""
    if amount in (None, ""):
        return ""
    if decimals is None:
        return f"{amount} {symbol} (base units)".replace("  ", " ").strip()
    value = Decimal(str(amount)).scaleb(-int(decimals))
    text = format(value.normalize(), "f")
    return f"{text} {symbol}".strip()


def chain_name(cid, table=EVM_CHAINS):
    try:
        return table.get(int(cid), EVM_CHAINS.get(int(cid), str(cid)))
    except (TypeError, ValueError):
        return str(cid or "")


def is_hash(value):
    # 64-hex (EVM, Bitcoin, Tron) or long base58 (Solana signatures).
    return bool(HEX64.fullmatch(value)) or len(value) >= 80


def with_0x(value):
    return value if value.lower().startswith("0x") else "0x" + value


def bare(value):
    return value[2:] if value.lower().startswith("0x") else value


def _sv(obj, *path):
    """deBridge wraps values as {'stringValue': ...}; walk a path and unwrap."""
    for key in path:
        obj = (obj or {}).get(key)
    if isinstance(obj, dict):
        return obj.get("stringValue") or obj.get("bigIntegerValue") or ""
    return obj or ""


# --------------------------------------------------------------------------- providers
_ACROSS_TOKENS = {}


def _across_token(s, chain_id, address):
    """(symbol, decimals) from Across's public token list, cached."""
    if not _ACROSS_TOKENS:
        try:
            r = _get(s, "https://app.across.to/api/token-list")
            for t in (_json(r, "Across") if r.ok else []):
                _ACROSS_TOKENS[(int(t["chainId"]), t["address"].lower())] = (t["symbol"], t["decimals"])
        except (LookupError_, KeyError, TypeError, ValueError):
            pass
        _ACROSS_TOKENS.setdefault(("loaded",), True)
    try:
        return _ACROSS_TOKENS.get((int(chain_id), (address or "").lower()), (address or "", None))
    except (TypeError, ValueError):
        return (address or "", None)


def across(ident, s):
    base = "https://app.across.to/api"
    if EVM_ADDRESS.fullmatch(ident):
        r = _get(s, f"{base}/deposits", depositor=ident, limit=25)
        deposits = _json(r, "Across") if r.ok else []
    elif HEX64.fullmatch(ident):
        r = _get(s, f"{base}/deposit/status", depositTxHash=with_0x(ident))
        if r.status_code == 404:
            return []
        if not r.ok:
            raise LookupError_(f"Across returned HTTP {r.status_code}")
        st = _json(r, "Across")
        r2 = _get(s, f"{base}/deposit", depositTxHash=with_0x(ident), originChainId=st.get("originChainId"))
        deposits = [(_json(r2, "Across").get("deposit") or st) if r2.ok else st]
    else:
        return []
    out = []
    for d in deposits:
        src, dst = d.get("depositTxHash") or "", d.get("fillTx") or ""
        in_sym, in_dec = _across_token(s, d.get("originChainId"), d.get("inputToken"))
        out_sym, out_dec = _across_token(s, d.get("destinationChainId"), d.get("outputToken"))
        out.append(Transfer(
            bridge="Across", status=str(d.get("status") or "").upper(),
            source_chain=chain_name(d.get("originChainId")), source_tx=src,
            sender=d.get("depositor") or "",
            destination_chain=chain_name(d.get("destinationChainId")), destination_tx=dst,
            recipient=d.get("recipient") or "",
            amount_in=human(d.get("inputAmount"), in_dec, in_sym),
            amount_out=human(d.get("outputAmount"), out_dec, out_sym) if dst else "",
            refund_tx=d.get("depositRefundTxHash") or "", order_id=str(d.get("depositId") or ""),
            explorer_url=f"https://app.across.to/transactions/{src}" if src else "",
            source_api="app.across.to/api", raw=d))
    return out


def cctp(ident, s):
    if not HEX64.fullmatch(ident):
        return []
    h = with_0x(ident)
    for domain, name in CCTP_DOMAINS.items():
        if domain in (4, 5):  # Noble and Solana use other hash formats
            continue
        r = _get(s, f"https://iris-api.circle.com/v2/messages/{domain}", transactionHash=h)
        if r.status_code in (400, 404):
            continue
        if r.status_code == 429:
            raise LookupError_("Circle Iris rate limit hit; wait a minute and retry")
        if not r.ok:
            continue
        out = []
        for m in _json(r, "Circle Iris").get("messages") or []:
            dm = m.get("decodedMessage") or {}
            body = dm.get("decodedMessageBody") or {}
            recipient = (body.get("mintRecipient") or "").lower()
            mint_tx = m.get("destinationMintTxHash") or ""
            out.append(Transfer(
                bridge="Circle CCTP",
                status="COMPLETED" if mint_tx else str(m.get("status") or "").upper(),
                source_chain=name, source_tx=h, sender=body.get("messageSender") or "",
                destination_chain=CCTP_DOMAINS.get(int(dm.get("destinationDomain", -1)), str(dm.get("destinationDomain"))),
                destination_tx=mint_tx,
                recipient="0x" + recipient[-40:] if recipient.startswith("0x") else recipient,
                amount_in=human(body.get("amount"), 6, "USDC"),
                amount_out=human(int(body["amount"]) - int(body.get("feeExecuted") or 0), 6, "USDC")
                if mint_tx and body.get("amount") else "",
                order_id=m.get("eventNonce") or "",
                source_api="iris-api.circle.com/v2", raw=m))
        if out:
            return out
    return []


def chainflip(ident, s):
    if not (HEX64.fullmatch(ident) or ident.isdigit() or "-" in ident):
        return []
    r = _get(s, f"https://chainflip-swap.chainflip.io/v2/swaps/{ident}")
    if r.status_code in (400, 404):
        return []
    if not r.ok:
        raise LookupError_(f"Chainflip returned HTTP {r.status_code}")
    d = _json(r, "Chainflip")
    dep, eg, refund = d.get("deposit") or {}, d.get("swapEgress") or {}, d.get("refundEgress") or {}
    src_asset, dst_asset = d.get("srcAsset") or "", d.get("destAsset") or ""
    return [Transfer(
        bridge="Chainflip", status=str(d.get("state") or "").upper(),
        source_chain=d.get("srcChain") or "", source_tx=dep.get("txRef") or "",
        sender=(d.get("fillOrKillParams") or {}).get("refundAddress") or "",
        destination_chain=d.get("destChain") or "", destination_tx=eg.get("txRef") or "",
        recipient=d.get("destAddress") or "",
        amount_in=human(dep.get("amount"), DECIMALS.get(src_asset.lower()), src_asset),
        amount_out=human(eg.get("amount"), DECIMALS.get(dst_asset.lower()), dst_asset),
        refund_tx=refund.get("txRef") or "", order_id=str(d.get("swapId") or ""),
        explorer_url=f"https://scan.chainflip.io/swaps/{d.get('swapId')}" if d.get("swapId") else "",
        source_api="chainflip-swap.chainflip.io/v2", raw=d)]


def _chain_of(asset, bridge):
    """'BTC.BTC' -> 'BTC'; trade/secured assets ('BTC~BTC', 'BTC-BTC') stay on the network."""
    asset = asset or ""
    if "~" in asset or ("." not in asset and "-" in asset):
        return f"{bridge} (trade account)"
    return asset.split(".")[0]


def _midgard(s, url, ident, bridge, cacao_decimals=False):
    if not HEX64.fullmatch(ident):
        return []
    r = _get(s, url, txid=bare(ident).upper())
    if not r.ok:
        raise LookupError_(f"{bridge} Midgard returned HTTP {r.status_code}")
    out = []
    for a in _json(r, bridge).get("actions") or []:
        ins, outs = a.get("in") or [], a.get("out") or []
        def amt(coins):
            return ", ".join(human(c.get("amount"), 10 if cacao_decimals and c.get("asset") == "MAYA.CACAO" else 8,
                                   c.get("asset", "")) for c in coins)
        first_in = ins[0] if ins else {}
        payouts = [o for o in outs if o.get("txID")]
        refund = a.get("status") == "refund" or a.get("type") == "refund"
        out.append(Transfer(
            bridge=bridge, status=str(a.get("status") or "").upper() + (" (REFUND)" if refund else ""),
            source_chain=_chain_of((first_in.get("coins") or [{}])[0].get("asset"), bridge),
            source_tx=first_in.get("txID") or "", sender=first_in.get("address") or "",
            destination_chain=", ".join(dict.fromkeys(_chain_of((o.get("coins") or [{}])[0].get("asset"), bridge) for o in payouts)),
            destination_tx=", ".join(o["txID"] for o in payouts),
            recipient=", ".join(dict.fromkeys(o.get("address", "") for o in payouts)),
            amount_in=amt(first_in.get("coins") or []),
            amount_out=", ".join(amt(o.get("coins") or []) for o in payouts),
            source_api=url.split("/")[2], raw=a))
    return out


def thorchain(ident, s):
    return _midgard(s, "https://gateway.liquify.com/chain/thorchain_midgard/v2/actions", ident, "THORChain")


def maya(ident, s):
    return _midgard(s, "https://midgard.mayachain.info/v2/actions", ident, "Maya Protocol", cacao_decimals=True)


def hyperunit(ident, s):
    base = "https://api.hyperunit.xyz"
    ops = []
    if is_hash(bare(ident.split(":")[0])):
        refs = [ident] if ":" in ident else [f"{bare(ident)}:{i}" for i in range(6)] + [with_0x(ident)]
        for ref in refs:
            r = _get(s, f"{base}/explorer/operations/{ref}")
            if r.ok:
                ops = [_json(r, "HyperUnit")]
                break
    else:
        r = _get(s, f"{base}/operations/{ident}")
        if r.ok:
            ops = (_json(r, "HyperUnit").get("operations") or [])[:50]
    out = []
    for op in ops:
        asset = op.get("asset") or ""
        out.append(Transfer(
            bridge="HyperUnit", status=str(op.get("state") or "").upper(),
            source_chain=op.get("sourceChain") or "", source_tx=op.get("sourceTxHash") or "",
            sender=op.get("sourceAddress") or "",
            destination_chain=op.get("destinationChain") or "", destination_tx=op.get("destinationTxHash") or "",
            recipient=op.get("destinationAddress") or "",
            amount_in=human(op.get("sourceAmount"), DECIMALS.get(asset.lower()), asset.upper()),
            order_id=op.get("operationId") or "", source_api="api.hyperunit.xyz", raw=op))
    return out


def debridge(ident, s):
    base = "https://dln-api.debridge.finance/api"
    order_ids = []
    if is_hash(ident):
        r = _get(s, f"{base}/Orders/creationTxHash/{ident}")
        if r.ok and r.text.strip():
            order_ids.append(_sv(_json(r, "deBridge"), "orderId"))
        if not order_ids:  # maybe a destination (fulfill) transaction
            r = _post(s, f"{base}/Orders/filteredList", {"skip": 0, "take": 5, "filter": ident})
            if r.ok:
                order_ids += [_sv(o, "orderId") for o in _json(r, "deBridge").get("orders") or []]
    elif EVM_ADDRESS.fullmatch(ident) or len(ident) in range(32, 45):
        r = _post(s, f"{base}/Orders/filteredList", {"skip": 0, "take": 25, "maker": ident})
        if r.ok:
            order_ids += [_sv(o, "orderId") for o in _json(r, "deBridge").get("orders") or []]
    out = []
    for oid in dict.fromkeys(x for x in order_ids if x):
        r = _get(s, f"{base}/Orders/{oid}")
        if not r.ok:
            continue
        o = _json(r, "deBridge")
        give, take = o.get("giveOfferWithMetadata") or {}, o.get("takeOfferWithMetadata") or {}
        def offer(x):
            meta = x.get("metadata") or {}
            return human(_sv(x, "amount"), meta.get("decimals"), meta.get("symbol", ""))
        src_tx = _sv(o, "createdSrcEventMetadata", "transactionHash")
        dst_tx = _sv(o, "fulfilledDstEventMetadata", "transactionHash")
        if is_hash(ident) and bare(ident).lower() not in (bare(src_tx).lower(), bare(dst_tx).lower()):
            continue  # filteredList matched something else
        out.append(Transfer(
            bridge="deBridge", status=str(o.get("state") or "").upper(),
            source_chain=chain_name(_sv(give, "chainId"), DEBRIDGE_CHAINS), source_tx=src_tx,
            sender=_sv(o, "makerSrc"),
            destination_chain=chain_name(_sv(take, "chainId"), DEBRIDGE_CHAINS), destination_tx=dst_tx,
            recipient=_sv(o, "receiverDst"), amount_in=offer(give), amount_out=offer(take),
            order_id=oid, explorer_url=f"https://app.debridge.finance/order?orderId={oid}",
            source_api="dln-api.debridge.finance", raw=o))
    return out


def mayan(ident, s):
    base = "https://explorer-api.mayan.finance/v3"
    if is_hash(ident):
        r = _get(s, f"{base}/swap/trx/{ident}")
        swaps = [_json(r, "Mayan")] if r.ok and r.text.strip() else []
    else:
        r = _get(s, f"{base}/swaps", trader=ident, limit=25)
        swaps = (_json(r, "Mayan").get("data") or []) if r.ok else []
    out = []
    for w in swaps:
        if not isinstance(w, dict) or not w.get("sourceTxHash"):
            continue
        out.append(Transfer(
            bridge="Mayan", status=str(w.get("clientStatus") or w.get("status") or "").upper(),
            source_chain=chain_name(w.get("sourceChain"), WORMHOLE_CHAINS), source_tx=w.get("sourceTxHash") or "",
            sender=w.get("trader") or "",
            destination_chain=chain_name(w.get("destChain"), WORMHOLE_CHAINS),
            destination_tx=w.get("fulfillTxHash") or w.get("redeemTxHash") or "",
            recipient=w.get("destAddress") or "",
            amount_in=f"{w.get('fromAmount', '')} {w.get('fromTokenSymbol', '')}".strip(),
            amount_out=f"{w.get('toAmount', '')} {w.get('toTokenSymbol', '')}".strip() if w.get("toAmount") else "",
            refund_tx=w.get("refundTxHash") or "", order_id=w.get("orderId") or "",
            explorer_url=f"https://explorer.mayan.finance/swap/{w.get('sourceTxHash')}",
            source_api="explorer-api.mayan.finance", raw=w))
    return out


def garden(ident, s):
    base = "https://api.garden.finance/v2"
    key = "tx_hash" if is_hash(ident) else "address"
    r = _get(s, f"{base}/orders", **{key: ident, "per_page": 25})
    if not r.ok:
        raise LookupError_(f"Garden returned HTTP {r.status_code}")
    orders = (_json(r, "Garden").get("result") or {}).get("data") or []
    out = []
    needle = bare(ident).lower()
    for o in orders:
        if needle not in json.dumps(o).lower():
            continue  # the API returns recent orders when a filter does not match
        src, dst = o.get("source_swap") or {}, o.get("destination_swap") or {}
        def amt(sw):
            asset = (sw.get("asset") or ":").split(":")[-1]
            dec = 8 if "btc" in asset.lower() else DECIMALS.get(asset.lower())
            return human(sw.get("filled_amount") or sw.get("amount"), dec, asset.upper())
        out.append(Transfer(
            bridge="Garden", status=str(o.get("status") or "").upper(),
            source_chain=src.get("chain") or "", source_tx=src.get("initiate_tx_hash") or "",
            sender=src.get("initiator") or "",
            destination_chain=dst.get("chain") or "", destination_tx=dst.get("redeem_tx_hash") or "",
            recipient=dst.get("redeemer") or "", amount_in=amt(src), amount_out=amt(dst),
            refund_tx=src.get("refund_tx_hash") or "", order_id=o.get("order_id") or "",
            explorer_url=f"https://explorer.garden.finance/order/{o.get('order_id')}",
            source_api="api.garden.finance/v2", raw=o))
    return out


def layerzero(ident, s):
    base = "https://scan.layerzero-api.com/v1/messages"
    if is_hash(ident):
        r = _get(s, f"{base}/tx/{ident}")
    elif EVM_ADDRESS.fullmatch(ident):
        r = _get(s, f"{base}/wallet/{ident}", limit=25)
    else:
        return []
    if r.status_code == 404:
        return []
    if not r.ok:
        raise LookupError_(f"LayerZero Scan returned HTTP {r.status_code}")
    out = []
    for m in _json(r, "LayerZero").get("data") or []:
        p, src, dst = m.get("pathway") or {}, (m.get("source") or {}).get("tx") or {}, (m.get("destination") or {}).get("tx") or {}
        status = m.get("status") or {}
        out.append(Transfer(
            bridge="LayerZero", status=str(status.get("name") if isinstance(status, dict) else status).upper(),
            source_chain=(p.get("sender") or {}).get("chain") or "", source_tx=src.get("txHash") or "",
            sender=src.get("from") or "",
            destination_chain=(p.get("receiver") or {}).get("chain") or "", destination_tx=dst.get("txHash") or "",
            recipient=(p.get("receiver") or {}).get("address") or "",
            order_id=m.get("guid") or "", explorer_url=f"https://layerzeroscan.com/tx/{m.get('guid')}",
            source_api="scan.layerzero-api.com", raw=m))
    return out


def symbiosis(ident, s):
    r = _get(s, "https://api.symbiosis.finance/explorer/v1/transactions", search=ident)
    if not r.ok:
        raise LookupError_(f"Symbiosis returned HTTP {r.status_code}")
    out = []
    for t in _json(r, "Symbiosis").get("records") or []:
        if bare(ident).lower() not in json.dumps(t).lower():
            continue
        tok_in, tok_out = t.get("from_route") or [{}], t.get("to_route") or [{}]
        def amt(route):
            x = route[0] if isinstance(route, list) and route else {}
            tok = x.get("token") or {}
            return human(x.get("amount"), tok.get("decimals"), tok.get("symbol", ""))
        out.append(Transfer(
            bridge="Symbiosis", status={0: "SUCCESS", 1: "PENDING", 2: "STUCK", 3: "REVERTED"}.get(t.get("state"), str(t.get("state"))),
            source_chain=chain_name(t.get("from_chain_id")), source_tx=t.get("from_tx_hash") or "",
            sender=t.get("from_address") or "",
            destination_chain=chain_name(t.get("to_chain_id")), destination_tx=t.get("to_tx_hash") or "",
            recipient=t.get("to_address") or "", amount_in=amt(tok_in), amount_out=amt(tok_out),
            order_id=str(t.get("id") or ""), explorer_url=f"https://explorer.symbiosis.finance/transactions/{t.get('from_chain_id')}/{t.get('from_tx_hash')}",
            source_api="api.symbiosis.finance", raw=t))
    return out


def lifi(ident, s):
    if not HEX64.fullmatch(ident):
        return []
    r = _get(s, "https://li.quest/v1/status", txHash=with_0x(ident))
    if r.status_code in (400, 404):
        return []
    if not r.ok:
        raise LookupError_(f"LI.FI returned HTTP {r.status_code}")
    d = _json(r, "LI.FI")
    snd, rcv = d.get("sending") or {}, d.get("receiving") or {}
    def amt(x):
        tok = x.get("token") or {}
        return human(x.get("amount"), tok.get("decimals"), tok.get("symbol", ""))
    return [Transfer(
        bridge=f"LI.FI ({d.get('tool', '?')})", status=str(d.get("status") or "").upper(),
        source_chain=chain_name(snd.get("chainId")), source_tx=snd.get("txHash") or "",
        sender=d.get("fromAddress") or "",
        destination_chain=chain_name(rcv.get("chainId")), destination_tx=rcv.get("txHash") or "",
        recipient=d.get("toAddress") or "", amount_in=amt(snd), amount_out=amt(rcv),
        order_id=d.get("transactionId") or "", explorer_url=d.get("lifiExplorerLink") or "",
        source_api="li.quest/v1", raw=d)]


def relay(ident, s):
    key = os.environ.get("RELAY_API_KEY")
    if not key:
        raise LookupError_("Relay's request API needs RELAY_API_KEY (no keyless endpoint)")
    try:
        r = s.get("https://api.relay.link/requests/v3", params={"term": ident},
                  headers={**HEADERS, "x-api-key": key}, timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise LookupError_(f"api.relay.link unreachable: {type(exc).__name__}") from exc
    if not r.ok:
        raise LookupError_(f"Relay returned HTTP {r.status_code}")
    out = []
    for q in _json(r, "Relay").get("requests") or []:
        data = q.get("data") or {}
        ins, outs = data.get("inTxs") or [], data.get("outTxs") or []
        out.append(Transfer(
            bridge="Relay", status=str(q.get("status") or "").upper(),
            source_chain=chain_name((ins[0] if ins else {}).get("chainId")), source_tx=(ins[0] if ins else {}).get("hash") or "",
            sender=q.get("user") or "",
            destination_chain=chain_name((outs[0] if outs else {}).get("chainId")), destination_tx=(outs[0] if outs else {}).get("hash") or "",
            recipient=q.get("recipient") or "", order_id=q.get("id") or "",
            explorer_url=f"https://relay.link/transaction/{q.get('id')}", source_api="api.relay.link", raw=q))
    return out


PROVIDERS = {
    "across": across, "cctp": cctp, "chainflip": chainflip, "debridge": debridge,
    "garden": garden, "hyperunit": hyperunit, "layerzero": layerzero, "lifi": lifi,
    "maya": maya, "mayan": mayan, "relay": relay, "symbiosis": symbiosis, "thorchain": thorchain,
}


# --------------------------------------------------------------------------- API
def trace(identifier: str, providers=None, session=None):
    """Look up one hash or address. Returns (transfers, errors_by_provider)."""
    ident = identifier.strip().strip('"').strip("'")
    names = providers or [p for p in PROVIDERS if p != "relay" or os.environ.get("RELAY_API_KEY")]
    own = session is None
    session = session or requests.Session()

    def run(name):
        try:
            return name, PROVIDERS[name](ident, session), None
        except LookupError_ as exc:
            return name, [], str(exc)
        except Exception as exc:  # a schema change in one API should not stop the others
            return name, [], f"unexpected response: {type(exc).__name__}: {exc}"

    transfers, errors = [], {}
    try:
        with ThreadPoolExecutor(max_workers=min(8, len(names))) as pool:
            for name, found, err in pool.map(run, names):
                transfers += found
                if err:
                    errors[name] = err
    finally:
        if own:
            session.close()
    return transfers, errors


# --------------------------------------------------------------------------- CLI
def _print_table(ident, transfers, errors):
    print(f"\n{ident}")
    if not transfers:
        print("  No transfer found by the bridges queried.")
    for t in transfers:
        print(f"  [{t.bridge}] {t.status}")
        print(f"    from {t.source_chain or '?'}: {t.amount_in or '?'}")
        print(f"      sender  {t.sender or '-'}")
        print(f"      tx      {t.source_tx or '-'}")
        print(f"    to   {t.destination_chain or '?'}: {t.amount_out or '?'}")
        print(f"      recipient {t.recipient or '-'}")
        print(f"      tx        {t.destination_tx or '-'}")
        if t.refund_tx:
            print(f"    refund tx {t.refund_tx}")
        if t.explorer_url:
            print(f"    {t.explorer_url}")
    for name, err in errors.items():
        print(f"  ! {name}: {err}")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Trace cross-chain bridge transfers with public bridge APIs.")
    ap.add_argument("identifiers", nargs="*", help="transaction hashes or addresses (or use --file / stdin)")
    ap.add_argument("-p", "--provider", action="append", choices=sorted(PROVIDERS),
                    help="bridge to query (repeatable); default: all")
    ap.add_argument("-f", "--file", help="file with one identifier per line")
    ap.add_argument("-j", "--json", action="store_true", help="print JSON")
    ap.add_argument("--raw", action="store_true", help="include each API's raw response in JSON")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args(argv)

    idents = list(args.identifiers)
    if args.file:
        with open(args.file) as fh:
            idents += [line.strip() for line in fh if line.strip()]
    if not idents and not sys.stdin.isatty():
        idents = [line.strip() for line in sys.stdin if line.strip()]
    if not idents:
        ap.error("give at least one transaction hash or address")

    results = []
    with requests.Session() as s:
        for ident in idents:
            transfers, errors = trace(ident, args.provider, session=s)
            if args.json:
                rows = [asdict(t) for t in transfers]
                if not args.raw:
                    for row in rows:
                        row.pop("raw", None)
                results.append({"input": ident, "transfers": rows, "errors": errors})
            else:
                _print_table(ident, transfers, errors)
    if args.json:
        json.dump(results, sys.stdout, indent=2)
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
