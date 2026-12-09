# Open Bridge Tracer

Follow a cross-chain transfer from one blockchain to another using only the bridges' own public APIs.

Bridges break the trail. Funds go into a contract on one chain and come out of a different contract on another. An ordinary block explorer can't connect the two sides. Most bridges run a public API that can, but each one has its own URL, parameters and response format. This tool asks all of them for you and returns one consistent answer:

- the source chain, transaction, sender and amount
- the destination chain, transaction, recipient and amount
- refunds, order IDs and a link to the bridge's own explorer

It needs no API keys and no account. Everything it uses is public.

## Install

You need Python 3.9 or later and `requests`.

```bash
pip install requests
```

## Usage

Paste a hash. The tool asks every supported bridge at once (in parallel) and prints the ones that recognise it:

```bash
python bridge_tracer.py 0x20913fe36a44c2b0d8b496c0c6ca42ecda21a94696139232880836e79a655a9d
```

```
0x20913fe36a44c2b0d8b496c0c6ca42ecda21a94696139232880836e79a655a9d
  [Garden] COMPLETED
    from base: 0.02706267 CBBTC
      sender  0xedd65Bb92EDF1E8555fb7c1af42f299AcD019343
      tx      0x20913fe36a44c2b0d8b496c0c6ca42ecda21a94696139232880836e79a655a9d
    to   bitcoin: 0.02702594 BTC
      recipient 354334WEHBGkaa2VnHF2sLW1rYCSFSe7nE
      tx        e176fc3d0209ebd266b404e5346ff70fe846be653318204d4ade2099b5037ca2
    https://explorer.garden.finance/order/b9c51ec0d3b49465873822364088b2d9dcd95a0e85feaa569518d4f8f27fc9b6
```

Either side of a transfer works as input. For most bridges, the destination hash finds the same transfer as the source hash.

More options:

```bash
# Ask a single bridge (faster); repeat -p for several
python bridge_tracer.py -p thorchain 8CBB62A574A627DC9F774042DD5BE75C1C18802394564DC43D766A05E1538F47

# Several hashes, or a file with one per line
python bridge_tracer.py HASH1 HASH2
python bridge_tracer.py -f hashes.txt

# JSON output (add --raw to include each API's full response)
python bridge_tracer.py -j 59tV2mNjLdWEZABXfPu9MrZjPLiPf5RrVz6Hmi3vCJVMHn9CBMtpmAoW4ZMiAYbBarjoGtUKxFbqDsUxFPFe9ByW

# Address history, where the bridge supports it
python bridge_tracer.py -p across 0x2Bc02525880b490B00aE4136d68d2d3b051F5FF0
```

You can also use it as a library:

```python
from bridge_tracer import trace

transfers, errors = trace("0xe468e8e12b3d3ac572add073736b2716dfe9509485d70b4bc2e1454171addfc7")
for t in transfers:
    print(t.bridge, t.source_chain, "->", t.destination_chain, t.destination_tx)
```

## Supported bridges

| Bridge | `-p` name | Public API | Hash lookup | Address lookup |
|---|---|---|---|---|
| Across | `across` | `app.across.to/api` | source | depositor |
| Circle CCTP | `cctp` | `iris-api.circle.com/v2` | source (EVM chains) | — |
| Chainflip | `chainflip` | `chainflip-swap.chainflip.io/v2` | deposit tx, swap ID | — |
| deBridge (DLN) | `debridge` | `dln-api.debridge.finance` | source or destination | maker |
| Garden | `garden` | `api.garden.finance/v2` | source or destination | yes |
| HyperUnit | `hyperunit` | `api.hyperunit.xyz` | deposit tx | yes |
| LayerZero | `layerzero` | `scan.layerzero-api.com/v1` | source | wallet |
| LI.FI | `lifi` | `li.quest/v1` | source or destination | — |
| Maya Protocol | `maya` | `midgard.mayachain.info/v2` | inbound tx | — |
| Mayan | `mayan` | `explorer-api.mayan.finance/v3` | source or destination | trader |
| Relay | `relay` | `api.relay.link/requests/v3` | needs `RELAY_API_KEY` | — |
| Symbiosis | `symbiosis` | `api.symbiosis.finance/explorer` | source or destination | — |
| THORChain | `thorchain` | Midgard via `gateway.liquify.com` | inbound tx | — |

## Things to know

- **The data comes from the bridges.** Each result is only as accurate as that bridge's API. For anything that matters, confirm the transactions on a block explorer.
- **One transfer can appear under two bridges.** Some bridges settle through others. For example, an Across transfer can travel over Circle CCTP, and LI.FI always routes through another bridge. Both answers are correct.
- **Amounts.** Most amounts are converted with the decimals the API reports. If an API gives no decimals, the amount is labelled "(base units)".
- **Chain names.** Each API identifies chains in its own way (EVM chain IDs, Wormhole IDs, LayerZero endpoint names). If the tool doesn't know an ID, it prints the raw number.
- **THORChain and Maya trade accounts.** Swaps between assets held inside THORChain or Maya never leave that network. They show as "(trade account)" and use the same hash on both sides.
- **APIs change.** None of these APIs promise a stable format. If one changes, that bridge reports an error and the others keep working.

## License

MIT — see [LICENSE](LICENSE).
