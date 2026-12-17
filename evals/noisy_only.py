"""Re-run only the noisy-neighbour test (after the burst fix) and merge it into fault_results.json."""
import asyncio
import json
from pathlib import Path

from faults import SEED, noisy_neighbor


async def main():
    p = Path(__file__).with_name("fault_results.json")
    d = json.loads(p.read_text())
    d["noisy"] = [await noisy_neighbor(False, SEED), await noisy_neighbor(True, SEED)]
    d["noisy_note"] = "re-run after burst_seconds fix (bucket = 5 s of rate, was 60 s)"
    p.write_text(json.dumps(d, indent=1))
    print(json.dumps(d["noisy"], indent=1))

asyncio.run(main())
